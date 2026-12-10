"""Offline Brev tests: fake brev and ssh run the real remote modules in a local 'instance'."""

import fcntl
import json
import os
import sys
import threading
import time
from pathlib import Path

import pytest
from test_gcp import CHECKPOINT_ON_STOP, SSH, UV

from skyrun.config import _normalize
from skyrun.errors import ConfigError, ProviderError
from skyrun.providers import brev as backend
from skyrun.providers.brev import Machine, check_gpu
from skyrun.providers.vm import UV_VERSION
from skyrun.runner import attach, download, run, stop

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="the instance side targets Linux")

BREV = """
import json, os, sys
path = os.environ["FAKE_BREV_STATE"]
state = json.load(open(path))
args = sys.argv[1:]
state["calls"].append(args)
box, code = state["box"], 0
if args[0] == "ls":
    if state["ls_failures"]:
        state["ls_failures"] -= 1
        print("unauthenticated: authentication failed", file=sys.stderr)
        code = 1
    elif state["empty_ls"]:
        state["empty_ls"] -= 1
    else:
        print(json.dumps({"workspaces": [box] if box else None}))
        if state["next"]:
            box.update(state["next"].pop(0))
elif args[0] == "start":
    box.update(status="STARTING", shell_status="NOT READY")
    state["next"] = [
        {"status": "UNHEALTHY", "shell_status": "READY"},
        {"status": "RUNNING"},
    ]
elif args[0] == "stop":
    if state["stop_fails"]:
        code = 1
    else:
        box.update(status="STOPPED", shell_status="NOT READY")
elif args[:2] == ["secrets", "get-value"]:
    if state["secret_failures"]:
        state["secret_failures"] -= 1
        print("unavailable: unexpected EOF", file=sys.stderr)
        code = 1
    else:
        sys.stdout.write(state["secret"])
json.dump(state, open(path, "w"))
sys.exit(code)
"""

READY = {
    "name": "box",
    "id": "abc123",
    "status": "RUNNING",
    "build_status": "COMPLETED",
    "shell_status": "READY",
    "health_status": "HEALTHY",
    "instance_type": "n1-standard-2:nvidia-tesla-t4:1",
}


@pytest.fixture
def box(tmp_path, monkeypatch):
    bin_dir, home = tmp_path / "bin", tmp_path / "box-home"
    bin_dir.mkdir()
    home.mkdir()
    # Brev's ssh goes through -F, which the shared stub does not know takes a value.
    ssh = SSH.replace('{"-o", "-i"}', '{"-o", "-i", "-F"}')
    for name, script in (("brev", BREV), ("ssh", ssh)):
        (bin_dir / name).write_text(f"#!{sys.executable}\n{script}")
        (bin_dir / name).chmod(0o755)
    uv = home / ".skyrun" / "uv" / UV_VERSION / "uv"
    uv.parent.mkdir(parents=True)
    uv.write_text(UV)
    uv.chmod(0o755)
    state = tmp_path / "brev.json"
    state.write_text(
        json.dumps(
            {
                "box": READY,
                "calls": [],
                "next": [],
                "empty_ls": 0,
                "ls_failures": 0,
                "stop_fails": False,
                "secret": "s3cret-value",
                "secret_failures": 0,
            }
        )
    )
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_BREV_STATE", str(state))
    monkeypatch.setenv("FAKE_VM_HOME", str(home))
    monkeypatch.setattr(backend, "POLL_SECONDS", 0)
    monkeypatch.setattr(backend, "BREV_RETRY_SECONDS", 0)

    class Box:
        bin = bin_dir
        home_dir = home
        root = home / ".skyrun" / "brev-test"

        @staticmethod
        def state():
            return json.loads(state.read_text())

        @staticmethod
        def update(**values):
            data = json.loads(state.read_text())
            data.update(values)
            state.write_text(json.dumps(data))

        @staticmethod
        def tool(name, script):
            (bin_dir / name).write_text("#!/bin/sh\n" + script)
            (bin_dir / name).chmod(0o755)

        def verbs(self):
            return [call[0] for call in self.state()["calls"]]

        def wait_for_output(self, text):
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                for log in self.root.glob("artifacts/runs/*/_runner/console.log"):
                    if text in log.read_bytes():
                        return log.parents[1].name
                time.sleep(0.05)
            raise AssertionError(f"timed out waiting for {text!r}")

    fake = Box()
    yield fake
    # The instance belongs to the user, and brev exec corrupts streams.
    assert not {"create", "delete", "exec", "copy"} & set(fake.verbs())


@pytest.fixture
def brev_config(config_factory):
    def make(**sections):
        raw = {
            "provider": "brev",
            "brev": {"instance": "box"},
            "run": {"app_name": "brev-test", "gpu": "", "timeout_seconds": 60},
            "image": {"apt_packages": []},
            "workload": {"terminal": True},
        }
        for name, values in sections.items():
            raw.setdefault(name, {}).update(values)
        return config_factory(raw)

    return make


def test_run_streams_downloads_syncs_and_reuses_the_disk_as_cache(
    box, brev_config, project, capsys
):
    (project / "state.json").write_text("start")
    (project / "main.py").write_text(
        "import os\nfrom pathlib import Path\nprint('hello from brev', flush=True)\n"
        "cache = Path(os.environ['HF_HOME']); cache.mkdir(parents=True, exist_ok=True)\n"
        "print('cache_hit', (cache / 'model').exists(), flush=True)\n"
        "(cache / 'model').write_text('weights')\n"
        "Path('state.json').write_text('finished')\nPath('outputs/result').write_text('saved')\n"
    )
    config = brev_config(sync={"bidirectional": ["state.json"]})
    result = run(config)
    output = capsys.readouterr().out
    assert result.status == "completed" and result.returncode == 0
    assert "hello from brev" in output and "cache_hit False" in output
    assert "Preparing environment" in output
    assert (result.directory / "outputs/result").read_text() == "saved"
    assert (project / "state.json").read_text() == "finished"
    call = json.loads((result.directory / "call.json").read_text())["call_id"]
    assert call.startswith("brev:active-org/box/")
    second = run(config)
    output = capsys.readouterr().out
    assert second.status == "completed" and "cache_hit True" in output
    assert "Preparing environment" not in output
    assert "uploaded 1 new content blobs" in output  # only the synced state.json changed
    assert box.state()["calls"] == [["ls", "--json"]] * 2


def test_workload_failure_keeps_its_exit_code(box, brev_config, project):
    (project / "main.py").write_text("import sys\nsys.exit(5)\n")
    result = run(brev_config())
    assert result.status == "failed" and result.returncode == 5


@pytest.mark.parametrize(
    ("policy", "started", "stops"),
    [
        ("never", True, False),
        ("if-started", True, True),
        ("if-started", False, False),
        ("always", False, True),
    ],
)
def test_stop_policy(box, brev_config, policy, started, stops):
    if started:
        box.update(box={**READY, "status": "STOPPED", "shell_status": "NOT READY"})
    result = run(brev_config(brev={"stop_after": policy}))
    assert result.status == "completed"
    verbs = box.verbs()
    assert ("start" in verbs) == started
    assert ("stop" in verbs) == stops
    assert (box.state()["box"]["status"] == "STOPPED") == stops


def test_start_never_refuses_a_stopped_instance(box, brev_config):
    box.update(box={**READY, "status": "STOPPED", "shell_status": "NOT READY"})
    with pytest.raises(ProviderError, match="brev start box"):
        run(brev_config(brev={"start": "never"}))
    assert "start" not in box.verbs()


def test_waits_for_a_new_instance_and_tolerates_empty_listing(box, brev_config, capsys):
    box.update(
        box={
            **READY,
            "status": "DEPLOYING",
            "build_status": "BUILDING",
            "shell_status": "NOT READY",
        },
        next=[{"status": "RUNNING"}, {"build_status": "COMPLETED", "shell_status": "READY"}],
        empty_ls=1,
    )
    assert run(brev_config()).status == "completed"
    assert "Waiting for instance box (DEPLOYING)" in capsys.readouterr().out


def test_unhealthy_with_a_ready_shell_lets_ssh_decide(box, brev_config):
    box.update(box={**READY, "status": "UNHEALTHY", "health_status": "UNHEALTHY"})
    assert run(brev_config()).status == "completed"


def test_unreachable_instance_is_explained(box, brev_config, monkeypatch):
    box.tool("ssh", "echo 'connection refused' >&2\nexit 255\n")
    monkeypatch.setattr(backend, "SSH_ATTEMPTS", 2)
    with pytest.raises(ProviderError, match="brev shell box"):
        run(brev_config())
    assert ["refresh"] in box.state()["calls"]


def test_brief_brev_failure_does_not_abort_the_run(box, brev_config):
    box.update(ls_failures=backend.BREV_ATTEMPTS - 1)
    assert run(brev_config()).status == "completed"


def test_lasting_brev_failure_suggests_login(box, brev_config):
    box.update(ls_failures=backend.BREV_ATTEMPTS)
    with pytest.raises(ProviderError, match="authentication failed; try: brev login"):
        run(brev_config())


def test_stuck_instance_times_out(box, brev_config, monkeypatch):
    box.update(box={**READY, "status": "UNHEALTHY", "shell_status": "NOT READY"})
    monkeypatch.setattr(backend, "READY_TIMEOUT_SECONDS", 0)
    with pytest.raises(ProviderError, match="last state: UNHEALTHY"):
        run(brev_config())


@pytest.mark.parametrize(
    ("instance", "error", "message"),
    [
        (None, ConfigError, "brev create box"),
        ({**READY, "status": "DELETING"}, ProviderError, "is DELETING"),
    ],
)
def test_unusable_instance_is_explained(box, brev_config, instance, error, message):
    box.update(box=instance)
    with pytest.raises(error, match=message):
        run(brev_config())


def test_missing_cli_is_explained(brev_config):
    with pytest.raises(ConfigError, match="Brev CLI not found"):
        Machine(brev_config(brev={"brev": "/no/such/brev"})).describe()


def test_stop_from_another_client_saves_checkpoint(box, brev_config, project):
    (project / "main.py").write_text(CHECKPOINT_ON_STOP)
    config = brev_config()
    threading.Thread(
        target=lambda: stop(box.wait_for_output(b"working"), config), daemon=True
    ).start()
    result = run(config)
    assert result.status == "canceled" and result.returncode == 130
    assert (result.directory / "outputs/checkpoint").read_text() == "saved"


def test_attach_to_a_finished_run_recovers_record_and_files(
    box, brev_config, project, tmp_path, capsys
):
    (project / "main.py").write_text(
        "from pathlib import Path\nprint('finished', flush=True)\n"
        "Path('outputs/result').write_text('saved')\n"
    )
    config = brev_config()
    first = run(config)
    capsys.readouterr()
    recovered = attach(first.run_id, config, output_dir=tmp_path / "elsewhere")
    assert recovered.status == "completed"
    assert "finished" in capsys.readouterr().out
    assert (recovered.directory / "submitted.json").is_file()
    assert (recovered.directory / "outputs/result").read_text() == "saved"


def test_lost_connection_reattaches(box, brev_config, project, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("FAKE_SSH_DROP", str(tmp_path / "dropped"))
    (project / "main.py").write_text(
        "import time\nprint('one', flush=True)\ntime.sleep(3)\nprint('two', flush=True)\n"
    )
    result = run(brev_config())
    output = capsys.readouterr().out
    assert result.status == "completed"
    assert "reattaching" in output and output.count("one") == 1 and output.count("two") == 1


def test_failed_stop_warns_but_keeps_the_result(box, brev_config, capsys):
    box.update(stop_fails=True)
    result = run(brev_config(brev={"stop_after": "always"}))
    assert result.status == "completed"
    assert "IT IS STILL BILLING" in capsys.readouterr().out


def test_instance_in_use_is_not_stopped(box, brev_config, capsys):
    config = brev_config()
    result = run(config)
    descriptor = os.open(box.home_dir / ".skyrun" / "lock", os.O_CREAT | os.O_RDWR)
    fcntl.flock(descriptor, fcntl.LOCK_EX)
    try:
        download(result.run_id, brev_config(brev={"stop_after": "always"}))
    finally:
        os.close(descriptor)
    assert "is in use; not stopping" in capsys.readouterr().out
    assert "stop" not in box.verbs()


def test_secret_retries_and_reaches_only_the_workload(box, brev_config, project):
    box.update(secret_failures=2)
    (project / "main.py").write_text(
        "import os\nopen('outputs/ok', 'w').write(str(os.environ['HF_TOKEN'][1:] == '3cret-value'))\n"
    )
    result = run(brev_config(brev={"secrets": {"HF_TOKEN": "hf-token"}}))
    assert result.status == "completed"
    assert (result.directory / "outputs/ok").read_text() == "True"
    for folder in (result.directory, box.root):
        for path in folder.rglob("*"):
            assert not path.is_file() or b"s3cret" not in path.read_bytes()


def test_refused_launch_leaves_no_secret_behind(box, brev_config):
    run(brev_config())
    with (box.home_dir / ".skyrun" / "lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with pytest.raises(ProviderError, match="VM busy"):
            run(brev_config(brev={"secrets": {"HF_TOKEN": "hf-token"}}))
    assert (box.root / "secrets").is_dir() and not list((box.root / "secrets").iterdir())


def test_unreadable_secret_fails_before_launch(box, brev_config):
    box.update(secret_failures=backend.BREV_ATTEMPTS)
    with pytest.raises(ProviderError, match="cannot read Brev secret hf-token"):
        run(brev_config(brev={"secrets": {"HF_TOKEN": "hf-token"}}))
    assert not list(box.root.glob("runs/*"))


def test_gpu_request_is_checked_with_nvidia_smi():
    info = {"name": "box", "instance_type": "g4dn.xlarge"}
    check_gpu("T4", info, ["Tesla T4"])
    check_gpu("A100:2", info, ["NVIDIA A100 80GB PCIe"] * 2)
    check_gpu(None, info, [])
    with pytest.raises(ConfigError, match="g4dn.xlarge: Tesla T4"):
        check_gpu("T4:2", info, ["Tesla T4"])
    with pytest.raises(ConfigError, match='use gpu = ""'):
        check_gpu("T4", info, [])
    with pytest.raises(ConfigError, match="does not match"):
        check_gpu("T4", info, ["NVIDIA T4g"])


def test_nvidia_smi_failure_text_is_not_a_gpu_name(box, brev_config):
    box.tool("nvidia-smi", "echo 'NVIDIA-SMI has failed T4'\nexit 9\n")
    with pytest.raises(ConfigError, match="no GPUs"):
        run(brev_config(run={"gpu": "T4"}))
    box.tool("nvidia-smi", "echo 'Tesla T4'\n")
    assert run(brev_config(run={"gpu": "T4"})).status == "completed"


def test_compose_instance_warns_that_skyrun_runs_on_the_host(box, brev_config, capsys):
    box.tool("docker", "echo 0123abcd\n")
    assert run(brev_config()).status == "completed"
    assert "runs Compose" in capsys.readouterr().out


def test_ssh_overrides_brevs_generated_settings(brev_config, monkeypatch):
    machine = Machine(brev_config())
    tried = []
    monkeypatch.setattr(machine, "_try", lambda mode, argv: tried.append(argv) or True)
    machine.connect()
    machine.close()
    argv = tried[0]
    assert argv[1] == "-F" and argv[2].endswith(".brev/ssh_config") and argv[-1] == "box"
    for option in ("RequestTTY=no", "ForwardAgent=no", "AddKeysToAgent=no"):
        assert option in argv


@pytest.mark.parametrize(
    "brev",
    [
        {},
        {"instance": "bad name"},
        {"instance": "-flag"},
        {"instance": "box", "org": "bad org"},
        {"instance": "box", "start": "always"},
        {"instance": "box", "stop_after": "sometimes"},
        {"instance": "box", "concurrent_runs": "yes"},
        {"instance": "box", "concurrent_runs": True, "stop_after": "always"},
        {"instance": "box", "secrets": {"BAD-NAME": "hf-token"}},
        {"instance": "box", "secrets": {"TOKEN": "bad name"}},
        {"instance": "box", "remote_root": "~/../x"},
        {"instance": "box", "brev": ""},
    ],
)
def test_invalid_brev_configuration(brev):
    with pytest.raises(ConfigError):
        _normalize({"provider": "brev", "brev": brev})


def test_base_image_is_chosen_with_brev_create():
    with pytest.raises(ConfigError, match="--container-image"):
        _normalize(
            {
                "provider": "brev",
                "brev": {"instance": "box"},
                "image": {"base_image": "python:3.11-slim"},
            }
        )


def test_brev_table_is_ignored_for_other_providers():
    _normalize({"brev": {"instance": "Not Validated For Modal"}})


def test_remote_module_imports_without_cloud_sdks():
    source = (Path(__file__).parents[1] / "src/skyrun/remote/brev_vm.py").read_text()
    assert "import modal" not in source
