"""Offline Azure VM tests: fake az, ssh, and IMDS run the real remote modules in a local 'VM'."""

import fcntl
import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from test_gcp import CHECKPOINT_ON_STOP, SSH, UV

from skyrun.config import _normalize
from skyrun.errors import ConfigError
from skyrun.manifest import snapshot
from skyrun.providers.azure import Machine, check_gpu
from skyrun.providers.vm import APT_WAIT, UV_VERSION
from skyrun.providers.vm import ubuntu_environment_script as environment_script
from skyrun.runner import download, run, stop

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="the VM side targets Linux")

AZ = """
import json, os, sys
path = os.environ["FAKE_AZ_STATE"]
state = json.load(open(path))
args = [a for a in sys.argv[1:] if a not in {"--only-show-errors", "--output", "json"}]
state["calls"].append(args)
vm = state["vm"]
if args[:2] == ["vm", "show"]:
    print(json.dumps(vm))
elif args[:2] == ["vm", "start"]:
    vm["powerState"] = "VM running"
elif args[:2] == ["vm", "deallocate"]:
    vm["powerState"] = "VM deallocated"
json.dump(state, open(path, "w"))
"""

VM_INFO = {
    "name": "box",
    "id": "/subscriptions/sub-1/resourceGroups/rg/providers/Microsoft.Compute/virtualMachines/box",
    "vmId": "vm-1",
    "powerState": "VM running",
    "publicIps": "10.1.1.1",
    "privateIps": "10.0.0.4",
    "priority": None,
    "evictionPolicy": None,
    "osProfile": {"adminUsername": "azureuser"},
    "hardwareProfile": {"vmSize": "Standard_B2s_v2"},
}


@pytest.fixture
def vm(tmp_path, monkeypatch):
    bin_dir, home = tmp_path / "bin", tmp_path / "vm-home"
    bin_dir.mkdir()
    home.mkdir()
    for name, script in (("az", AZ), ("ssh", SSH)):
        (bin_dir / name).write_text(f"#!{sys.executable}\n{script}")
        (bin_dir / name).chmod(0o755)
    uv = home / ".skyrun" / "uv" / UV_VERSION / "uv"
    uv.parent.mkdir(parents=True)
    uv.write_text(UV)
    uv.chmod(0o755)
    state = tmp_path / "az.json"
    state.write_text(json.dumps({"vm": VM_INFO, "calls": []}))
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_AZ_STATE", str(state))
    monkeypatch.setenv("FAKE_VM_HOME", str(home))
    monkeypatch.setenv("SKYRUN_AZURE_IMDS", "http://127.0.0.1:9")  # refused: no IMDS

    class VM:
        root = home / ".skyrun" / "azure-test"

        @staticmethod
        def state():
            return json.loads(state.read_text())

        @staticmethod
        def update(**values):
            data = json.loads(state.read_text())
            data["vm"].update(values)
            state.write_text(json.dumps(data))

        def wait_for_output(self, text):
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                for log in self.root.glob("artifacts/runs/*/_runner/console.log"):
                    if text in log.read_bytes():
                        return log.parents[1].name
                time.sleep(0.05)
            raise AssertionError(f"timed out waiting for {text!r}")

    return VM()


@pytest.fixture
def imds(monkeypatch):
    """IMDS (compute, Scheduled Events, identity token) and Key Vault on one local server."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            path = self.path.split("?")[0]
            if path.startswith("/vault/"):
                _, _, vault, _, name = path.split("/")
                value = server.secrets.get(f"{vault}/{name}")
                if self.headers["Authorization"] != "Bearer token" or value is None:
                    return self.send_error(403, "Forbidden")
                body = {"value": value}
            else:
                body = {
                    "/metadata/instance/compute": {"name": "box"},
                    "/metadata/scheduledevents": {"Events": server.events},
                    "/metadata/identity/oauth2/token": {"access_token": "token"},
                }[path]
            data = json.dumps(body).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.events, server.secrets = [], {}
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_port}"
    monkeypatch.setenv("SKYRUN_AZURE_IMDS", url)
    monkeypatch.setenv("SKYRUN_AZURE_VAULT", url + "/vault/{}")
    yield server
    server.shutdown()


@pytest.fixture
def azure_config(config_factory):
    def make(**sections):
        raw = {
            "provider": "azure",
            "azure": {"instance": "box", "resource_group": "rg"},
            "run": {"app_name": "azure-test", "gpu": "", "timeout_seconds": 60},
            "image": {"apt_packages": []},
            "workload": {"terminal": True},
        }
        for name, values in sections.items():
            raw.setdefault(name, {}).update(values)
        return config_factory(raw)

    return make


def test_run_streams_downloads_syncs_and_reuses_cache(vm, azure_config, project, capsys):
    (project / "state.json").write_text("start")
    (project / "main.py").write_text(
        "from pathlib import Path\nprint('hello from azure', flush=True)\n"
        "Path('state.json').write_text('finished')\nPath('outputs/result').write_text('saved')\n"
    )
    config = azure_config(sync={"bidirectional": ["state.json"]})
    result = run(config)
    output = capsys.readouterr().out
    assert result.status == "completed" and result.returncode == 0
    assert "hello from azure" in output and "Preparing VM environment" in output
    assert (result.directory / "outputs/result").read_text() == "saved"
    assert (project / "state.json").read_text() == "finished"
    assert json.loads((result.directory / "call.json").read_text())["call_id"].startswith(
        "azure:sub-1/rg/box/"
    )
    second = run(config)
    assert second.status == "completed"
    assert "Preparing VM environment" not in capsys.readouterr().out
    assert vm.state()["calls"] == [["vm", "show", "-d", "-g", "rg", "-n", "box"]] * 2


def test_deallocated_vm_is_started_and_deallocated_by_policy(vm, azure_config):
    vm.update(powerState="VM deallocated")
    result = run(azure_config(azure={"stop_after": "if-started"}))
    assert result.status == "completed"
    calls = vm.state()["calls"]
    assert ["vm", "start", "-g", "rg", "-n", "box"] in calls
    assert ["vm", "deallocate", "-g", "rg", "-n", "box", "--no-wait"] in calls
    assert vm.state()["vm"]["powerState"] == "VM deallocated"


def test_download_does_not_deallocate_a_vm_in_use(vm, azure_config, capsys):
    result = run(azure_config())
    with (vm.root.parent / "lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        download(result.run_id, azure_config(azure={"stop_after": "always"}))
    assert "is in use; not stopping" in capsys.readouterr().out
    assert vm.state()["vm"]["powerState"] == "VM running"


def test_stop_from_another_client_saves_checkpoint(vm, azure_config, project):
    (project / "main.py").write_text(CHECKPOINT_ON_STOP)
    config = azure_config()
    threading.Thread(
        target=lambda: stop(vm.wait_for_output(b"working"), config), daemon=True
    ).start()
    result = run(config)
    assert result.status == "canceled" and result.returncode == 130
    assert (result.directory / "outputs/checkpoint").read_text() == "saved"


def test_eviction_notice_is_a_short_graceful_stop(vm, imds, azure_config, project, capsys):
    vm.update(priority="Spot", evictionPolicy="Deallocate")
    (project / "main.py").write_text(CHECKPOINT_ON_STOP)

    def evict():
        vm.wait_for_output(b"working")
        event = {"EventType": "Preempt", "Resources": ["box"], "NotBefore": "soon"}
        imds.events = [{**event, "Resources": ["other"]}, event]

    threading.Thread(target=evict, daemon=True).start()
    result = run(azure_config())
    assert "is Spot (on eviction: Deallocate); a checkpoint gets ≤10s" in capsys.readouterr().out
    assert result.status == "preempted" and result.returncode == 1
    assert (result.directory / "outputs/checkpoint").read_text() == "saved"


def test_key_vault_secret_reaches_only_the_workload(vm, imds, azure_config, project):
    imds.secrets["my-vault/hf-token"] = "s3cret-value"
    (project / "main.py").write_text(
        "import os\nopen('outputs/ok', 'w').write(str(os.environ['HF_TOKEN'] == 's3cret-value'))\n"
    )
    result = run(azure_config(azure={"secrets": {"HF_TOKEN": "my-vault/hf-token"}}))
    assert result.status == "completed"
    assert (result.directory / "outputs/ok").read_text() == "True"
    for path in result.directory.rglob("*"):
        assert not path.is_file() or b"s3cret" not in path.read_bytes()

    failed = run(azure_config(azure={"secrets": {"HF_TOKEN": "my-vault/missing"}}))
    assert failed.status == "failed"
    assert "cannot read secret HF_TOKEN: HTTP 403" in failed.data["error"]
    assert "Key Vault Secrets User" in failed.data["error"]


def test_gpu_request_is_checked_with_nvidia_smi():
    info = {"name": "box", "hardwareProfile": {"vmSize": "Standard_NC4as_T4_v3"}}
    check_gpu("T4", info, ["Tesla T4"])
    check_gpu("A100:2", info, ["NVIDIA A100 80GB PCIe"] * 2)
    check_gpu(None, info, [])
    with pytest.raises(ConfigError, match="Tesla T4"):
        check_gpu("A10", info, ["Tesla T4"])
    with pytest.raises(ConfigError, match="does not match"):
        check_gpu("A10", info, ["NVIDIA A100 80GB PCIe"])
    with pytest.raises(ConfigError, match="install the NVIDIA driver"):
        check_gpu("T4", info, [])


def test_ssh_target_uses_vm_identity_user_and_address(azure_config, monkeypatch):
    def connect(**azure):
        machine = Machine(azure_config(azure=azure))
        machine.info, tried = VM_INFO, []
        monkeypatch.setattr(machine, "_try", lambda mode, argv: tried.append(argv) or True)
        machine.connect()
        machine.close()
        return tried[0]

    argv = connect()
    assert "HostKeyAlias=skyrun-azure-vm-1" in argv and argv[-1] == "azureuser@10.1.1.1"
    assert connect(address="private", user="me")[-1] == "me@10.0.0.4"
    monkeypatch.setitem(VM_INFO, "publicIps", "")
    with pytest.raises(ConfigError, match='azure.address = "private"'):
        connect()


def test_environment_waits_for_apt_only_with_apt_packages(azure_config, tmp_path):
    config = azure_config()
    source = snapshot(config, tmp_path / "snapshot")
    assert not environment_script(config, source, "R", "env").startswith(APT_WAIT)
    config = azure_config(image={"apt_packages": ["git"]})
    assert environment_script(config, source, "R", "env").startswith(APT_WAIT)


@pytest.mark.parametrize(
    "azure",
    [
        {},
        {"instance": "box"},
        {"instance": "bad name", "resource_group": "rg"},
        {"instance": "box", "resource_group": "rg."},
        {"instance": "box", "resource_group": "rg", "start": "always"},
        {"instance": "box", "resource_group": "rg", "address": "ipv6"},
        {"instance": "box", "resource_group": "rg", "user": "Root User"},
        {"instance": "box", "resource_group": "rg", "preemption_grace_seconds": 13},
        {"instance": "box", "resource_group": "rg", "secrets": {"TOKEN": "no-vault"}},
        {"instance": "box", "resource_group": "rg", "secrets": {"BAD-NAME": "vault/name"}},
        {"instance": "box", "resource_group": "rg", "remote_root": "~/../x"},
    ],
)
def test_invalid_azure_configuration(azure):
    with pytest.raises(ConfigError):
        _normalize({"provider": "azure", "azure": azure})


def test_azure_table_is_ignored_for_other_providers_and_valid_for_azure():
    _normalize({"azure": {"instance": "Not Validated For Modal"}})
    config = _normalize(
        {
            "provider": "azure",
            "azure": {
                "instance": "skyrun-box",
                "resource_group": "skyrun-rg",
                "secrets": {"HF_TOKEN": "my-vault/hf-token/0123abc"},
            },
            "run": {"gpu": ""},
        }
    )
    assert config["azure"]["preemption_grace_seconds"] == 10


def test_remote_module_imports_without_cloud_sdks():
    source = (Path(__file__).parents[1] / "src/skyrun/remote/azure_vm.py").read_text()
    assert "import azure" not in source and "import modal" not in source
