"""Offline GCP VM tests: fake gcloud and ssh run the real remote module in a local 'VM'."""

import fcntl
import io
import json
import os
import signal
import sys
import tarfile
import threading
import time
from pathlib import Path

import pytest

from skyrun.config import _normalize
from skyrun.errors import ConfigError, ProviderError
from skyrun.manifest import snapshot
from skyrun.providers.gcp import GcpProvider, check_gpu
from skyrun.providers.vm import (
    UV_VERSION,
    environment_hash,
    environment_script,
    extract_artifacts,
)
from skyrun.runner import attach, download, make_spec, run, stop

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="the VM side targets Linux")

GCLOUD = """
import json, os, sys
path = os.environ["FAKE_GCLOUD_STATE"]
state = json.load(open(path))
args = [a for a in sys.argv[1:] if not a.startswith(("--quiet", "--verbosity", "--project", "--format"))]
state["calls"].append(args)
if args[:2] == ["config", "get-value"]:
    print({"project": "test-project", "compute/zone": "test-zone"}[args[2]])
elif args[:3] == ["compute", "instances", "describe"]:
    print(json.dumps(state["instance"]))
elif args[:3] == ["compute", "instances", "start"]:
    state["instance"]["status"] = "RUNNING"
elif args[:3] == ["compute", "instances", "stop"]:
    state["instance"]["status"] = "TERMINATED"
elif args[:2] == ["compute", "ssh"] and "--dry-run" in args:
    if os.environ.get("FAKE_DRY_RUN") == "unusable":
        print("Would run: (output format changed)")
    else:
        print(sys.executable, os.environ["FAKE_SSH"], "-t", "user@vm")
elif args[:2] == ["compute", "ssh"]:
    import subprocess
    command = args[args.index("--command") + 1]
    ssh_args = args[args.index("--") + 1:] if "--" in args else []
    sys.exit(subprocess.run([sys.executable, os.environ["FAKE_SSH"], *ssh_args, "user@vm", command]).returncode)
elif args[:3] == ["compute", "operations", "list"]:
    print(json.dumps(state.get("operations", [])))
json.dump(state, open(path, "w"))
"""

SSH = """
import os, signal, subprocess, sys, time
args, index = sys.argv[1:], 0
while args[index].startswith("-"):
    if args[index] == "-O":
        sys.exit(0)
    index += 2 if args[index] in {"-o", "-i"} else 1
command = " ".join(args[index + 1:])
env = {**os.environ, "HOME": os.environ["FAKE_VM_HOME"]}
marker = os.environ.get("FAKE_SSH_DROP")
if marker and " attach " in command and not os.path.exists(marker):
    open(marker, "w").close()
    process = subprocess.Popen(["sh", "-c", command], env=env, start_new_session=True)
    time.sleep(1.5)
    os.killpg(process.pid, signal.SIGKILL)
    sys.exit(255)
sys.exit(subprocess.run(["sh", "-c", command], env=env).returncode)
"""

UV = f"""#!/bin/sh
if [ "$1" = venv ]; then
  for last; do :; done
  mkdir -p "$last/bin"
  printf '#!/bin/sh\\nexec {sys.executable} "$@"\\n' > "$last/bin/python"
  chmod +x "$last/bin/python"
fi
"""


@pytest.fixture
def vm(tmp_path, monkeypatch):
    bin_dir, home = tmp_path / "bin", tmp_path / "vm-home"
    bin_dir.mkdir()
    home.mkdir()
    (bin_dir / "gcloud").write_text(f"#!{sys.executable}\n{GCLOUD}")
    (bin_dir / "fake_ssh.py").write_text(SSH)
    uv = home / ".skyrun" / "uv" / UV_VERSION / "uv"  # where Skyrun installs its pinned uv
    uv.parent.mkdir(parents=True)
    uv.write_text(UV)
    uv.chmod(0o755)
    (bin_dir / "gcloud").chmod(0o755)
    state = tmp_path / "gcloud.json"
    instance = {"name": "box", "status": "RUNNING", "scheduling": {}, "guestAccelerators": []}
    state.write_text(json.dumps({"instance": instance, "calls": []}))
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_GCLOUD_STATE", str(state))
    monkeypatch.setenv("FAKE_SSH", str(bin_dir / "fake_ssh.py"))
    monkeypatch.setenv("FAKE_VM_HOME", str(home))

    class VM:
        root = home / ".skyrun" / "gcp-test"

        @staticmethod
        def state():
            return json.loads(state.read_text())

        @staticmethod
        def update(**values):
            data = json.loads(state.read_text())
            data["instance"].update(values)
            state.write_text(json.dumps(data))

        def wait_for(self, pattern):
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                matches = list(self.root.glob(pattern))
                if matches:
                    return matches[0]
                time.sleep(0.05)
            raise AssertionError(f"timed out waiting for {pattern}")

    return VM()


@pytest.fixture
def gcp_config(config_factory):
    def make(**sections):
        raw = {
            "provider": "gcp",
            "gcp": {"instance": "box"},
            "run": {"app_name": "gcp-test", "gpu": "cpu", "timeout_seconds": 60},
            "image": {"apt_packages": []},
            "workload": {"terminal": True},
        }
        for name, values in sections.items():
            raw.setdefault(name, {}).update(values)
        return config_factory(raw)

    return make


CHECKPOINT_ON_STOP = """
import pathlib, time
print("working", flush=True)
try:
    while True:
        time.sleep(0.05)
except KeyboardInterrupt:
    pathlib.Path("outputs/checkpoint").write_text("saved")
"""


def test_run_streams_downloads_syncs_and_reuses_cache(vm, gcp_config, project, capsys):
    (project / "state.json").write_text("start")
    (project / "main.py").write_text(
        "from pathlib import Path\nprint('hello from the vm', flush=True)\n"
        "Path('state.json').write_text('finished')\nPath('outputs/result').write_text('saved')\n"
    )
    config = gcp_config(sync={"bidirectional": ["state.json"]})
    result = run(config)
    output = capsys.readouterr().out
    assert result.status == "completed" and result.returncode == 0
    assert "hello from the vm" in output
    assert "Preparing VM environment" in output
    assert (result.directory / "outputs/result").read_text() == "saved"
    assert (result.directory / "_runner/console.log").exists()
    assert (project / "state.json").read_text() == "finished"
    assert json.loads((result.directory / "call.json").read_text())["call_id"].startswith(
        "gcp:test-project/test-zone/box/"
    )
    assert not list((vm.root.parent / "work").iterdir())

    second = run(config)
    output = capsys.readouterr().out
    assert second.status == "completed"
    assert "uploaded 1 new content blobs" in output  # only the synced state.json changed
    assert "Preparing VM environment" not in output


def test_unusable_dry_run_falls_back_to_gcloud_ssh(vm, gcp_config, project, monkeypatch, capsys):
    monkeypatch.setenv("FAKE_DRY_RUN", "unusable")
    (project / "main.py").write_text("print('via gcloud', flush=True)\nopen('outputs/x', 'w')\n")
    result = run(gcp_config())
    output = capsys.readouterr().out
    assert result.status == "completed"
    assert "using gcloud compute ssh for each VM command" in output
    assert "via gcloud" in output
    assert (result.directory / "outputs/x").exists()


def test_environment_uses_the_pinned_uv(gcp_config, monkeypatch, tmp_path):
    config = gcp_config()
    source = snapshot(config, tmp_path / "snapshot")
    script = environment_script(config, source, '"$HOME"/.skyrun', "name")
    assert f"https://astral.sh/uv/{UV_VERSION}/install.sh" in script
    assert f'U="$R/uv/{UV_VERSION}"' in script
    assert "command -v uv" not in script
    before = environment_hash(config, source)
    monkeypatch.setattr("skyrun.providers.vm.UV_VERSION", "0.0.1")
    assert environment_hash(config, source) != before


def test_stopped_vm_is_started_and_stopped_by_policy(vm, gcp_config):
    vm.update(status="TERMINATED")
    result = run(gcp_config(gcp={"instance": "box", "stop_after": "if-started"}))
    assert result.status == "completed"
    calls = vm.state()["calls"]
    assert ["compute", "instances", "start", "box", "--zone", "test-zone"] in calls
    assert vm.state()["instance"]["status"] == "TERMINATED"


def test_stop_from_another_client_saves_checkpoint(vm, gcp_config, project):
    (project / "main.py").write_text(CHECKPOINT_ON_STOP)
    config = gcp_config()

    def request_stop():
        log = vm.wait_for("artifacts/runs/*/_runner/console.log")
        while b"working" not in log.read_bytes():
            time.sleep(0.05)
        stop(log.parents[1].name, config)

    threading.Thread(target=request_stop, daemon=True).start()
    result = run(config)
    assert result.status == "canceled" and result.returncode == 130
    assert (result.directory / "outputs/checkpoint").read_text() == "saved"


def test_preemption_notice_is_a_short_graceful_stop(vm, gcp_config, project):
    (project / "main.py").write_text(CHECKPOINT_ON_STOP)

    def preempt():
        log = vm.wait_for("artifacts/runs/*/_runner/console.log")
        while b"working" not in log.read_bytes():
            time.sleep(0.05)
        os.kill(int((vm.root / "runs" / log.parents[1].name / "pid").read_text()), signal.SIGTERM)

    threading.Thread(target=preempt, daemon=True).start()
    result = run(gcp_config())
    assert result.status == "preempted" and result.returncode == 1
    assert result.data["preempted"] is True
    assert (result.directory / "outputs/checkpoint").read_text() == "saved"


def test_lost_connection_reattaches_without_duplicate_output(
    vm, gcp_config, project, tmp_path, monkeypatch, capsys
):
    monkeypatch.setenv("FAKE_SSH_DROP", str(tmp_path / "dropped"))
    (project / "main.py").write_text(
        "import time\nprint('first', flush=True)\ntime.sleep(3)\nprint('second', flush=True)\n"
    )
    result = run(gcp_config())
    output = capsys.readouterr().out
    assert result.status == "completed"
    assert "connection lost; reattaching" in output
    lines = output.splitlines()
    assert lines.count("first") == 1 and lines.count("second") == 1


def test_attach_to_a_finished_run_recovers_record_and_files(vm, gcp_config, project, capsys):
    (project / "main.py").write_text(
        "print('done', flush=True)\nopen('outputs/x', 'w').write('1')\n"
    )
    config = gcp_config()
    first = run(config)
    for path in sorted(first.directory.rglob("*"), reverse=True):
        path.unlink() if path.is_file() else path.rmdir()
    first.directory.rmdir()
    capsys.readouterr()
    result = attach(first.run_id, config)
    assert result.status == "completed"
    assert "done" in capsys.readouterr().out
    assert (result.directory / "outputs/x").read_text() == "1"
    assert json.loads((result.directory / "submitted.json").read_text())["run_id"] == first.run_id


def test_busy_vm_refuses_a_second_run(vm, gcp_config, project, tmp_path):
    (project / "main.py").write_text(CHECKPOINT_ON_STOP)
    config = gcp_config()
    outcome = {}

    def second_run():
        log = vm.wait_for("artifacts/runs/*/_runner/console.log")
        while b"working" not in log.read_bytes():
            time.sleep(0.05)
        source = snapshot(config, tmp_path / "second")
        try:
            GcpProvider().run(config, source, make_spec(config, source, "second"), tmp_path)
        except ProviderError as error:
            outcome["error"] = str(error)
        stop(log.parents[1].name, config)

    threading.Thread(target=second_run, daemon=True).start()
    assert run(config).status == "canceled"
    assert "VM busy with run" in outcome["error"]


def test_gpu_request_is_checked_against_the_vm():
    info = {
        "name": "box",
        "guestAccelerators": [{"acceleratorType": "zones/z/acceleratorTypes/nvidia-l4"}],
    }
    check_gpu("L4", info, ["NVIDIA L4"])
    check_gpu(None, {"name": "box"}, [])
    with pytest.raises(ConfigError, match="nvidia-l4|l4:1"):
        check_gpu("A100", info, ["NVIDIA L4"])
    with pytest.raises(ConfigError, match="does not match"):
        check_gpu("L4:2", info, ["NVIDIA L4"])
    with pytest.raises(ProviderError, match="driver"):
        check_gpu("L4", info, [])


def test_failing_nvidia_smi_is_not_a_working_driver(vm, gcp_config, tmp_path):
    tool = tmp_path / "bin" / "nvidia-smi"
    tool.write_text("#!/bin/sh\necho 'NVIDIA-SMI has failed'\nexit 9\n")
    tool.chmod(0o755)
    vm.update(guestAccelerators=[{"acceleratorType": "zones/z/acceleratorTypes/nvidia-l4"}])
    with pytest.raises(ProviderError, match="install the NVIDIA driver"):
        run(gcp_config(run={"gpu": "L4"}))


def test_download_does_not_stop_a_vm_in_use(vm, gcp_config, capsys):
    result = run(gcp_config())
    with (vm.root.parent / "lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        download(result.run_id, gcp_config(gcp={"stop_after": "always"}))
    assert "is in use; not stopping" in capsys.readouterr().out
    assert vm.state()["instance"]["status"] == "RUNNING"


def test_download_of_an_unknown_run_is_explained(vm, gcp_config):
    with pytest.raises(FileNotFoundError, match="no committed files for missing on VM box"):
        download("missing", gcp_config())


@pytest.mark.parametrize(
    "name", ["submitted.json", "detached.json", "../escape", "/etc/passwd", "a/../../b"]
)
def test_download_rejects_metadata_collisions_and_traversal(tmp_path, name):
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w") as archive:
        info = tarfile.TarInfo(name)
        info.size = 1
        archive.addfile(info, io.BytesIO(b"x"))
    stream.seek(0)
    with pytest.raises(ValueError):
        extract_artifacts(stream, tmp_path / "run")
    assert not (tmp_path / "escape").exists()


def test_download_skips_links_and_keeps_regular_files(tmp_path):
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w") as archive:
        link = tarfile.TarInfo("./outputs/link")
        link.type, link.linkname = tarfile.SYMTYPE, "/etc/passwd"
        archive.addfile(link)
        info = tarfile.TarInfo("./outputs/real")
        info.size = 2
        archive.addfile(info, io.BytesIO(b"ok"))
    stream.seek(0)
    assert extract_artifacts(stream, tmp_path) == 1
    assert (tmp_path / "outputs/real").read_text() == "ok"
    assert not (tmp_path / "outputs/link").exists()


@pytest.mark.parametrize(
    "raw",
    [
        {"provider": "gcp"},
        {"provider": "gcp", "gcp": {"instance": "Bad_Name"}},
        {"provider": "gcp", "gcp": {"instance": "box", "start": "always"}},
        {"provider": "gcp", "gcp": {"instance": "box", "preemption_grace_seconds": 29}},
        {"provider": "gcp", "gcp": {"instance": "box", "remote_root": "~/../x"}},
        {"provider": "gcp", "gcp": {"instance": "box", "remote_root": "relative"}},
        {"provider": "gcp", "gcp": {"instance": "box", "secrets": {"BAD-NAME": "s"}}},
        {"provider": "gcp", "gcp": {"instance": "box", "secrets": {"TOKEN": "a b"}}},
        {"provider": "gcp", "gcp": {"instance": "box", "provisioning": "preemptible"}},
        {"provider": "gcp", "gcp": {"instance": "box"}, "image": {"base_image": "x"}},
        {"provider": "gcp", "gcp": {"instance": "box"}, "run": {"app_name": "has space"}},
    ],
)
def test_invalid_gcp_configuration(raw):
    with pytest.raises(ConfigError):
        _normalize(raw)


def test_gcp_table_is_ignored_for_modal_and_valid_for_gcp():
    assert _normalize({})["gcp"]["remote_root"] == "~/.skyrun"
    _normalize({"gcp": {"instance": "Not Validated For Modal"}})
    config = _normalize(
        {
            "provider": "gcp",
            "gcp": {"instance": "box", "secrets": {"HF_TOKEN": "hf-token:3"}},
            "run": {"gpu": "L4"},
        }
    )
    assert config["gcp"]["secrets"] == {"HF_TOKEN": "hf-token:3"}


def test_attach_and_stop_require_provider_support(config_factory):
    config = config_factory({"run": {"gpu": "cpu"}})
    with pytest.raises(ConfigError, match="not supported by provider 'modal'"):
        stop("20260101T000000Z-abc", config)


def test_remote_module_imports_without_cloud_sdks():
    source = (Path(__file__).parents[1] / "src/skyrun/remote/vm.py").read_text()
    assert "import modal" not in source and "import google" not in source
