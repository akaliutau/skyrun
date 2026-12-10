"""VM entry points, invoked over ssh; Azure and Brev wrap launch and runner.

Layout under the remote root (default ~/.skyrun):
    <app>/source/blobs/<sha256>     content-addressed source cache
    <app>/artifacts/runs/<run_id>/  committed outputs, _runner/, _sync/
    <app>/cache/                    persistent HF/Torch/XDG cache
    <app>/runs/<run_id>/            control: spec.json, pid, ready, commands, result.json
    <app>/secrets/<run_id>          Brev only: deleted once the runner has read it
    runtime/, envs/, uv/            Skyrun's remote code, uv environments, pinned uv
    lock, active                    held by the running job; its run ID
    work/<run_id>/                  temporary source and workspace
"""

import contextlib
import fcntl
import json
import os
import shlex
import shutil
import signal
import struct
import subprocess
import sys
import threading
import time
import traceback
import urllib.request
from pathlib import Path

from skyrun.paths import atomic_write, validate_run_id

PREEMPTED_URL = (
    "http://metadata.google.internal/computeMetadata/v1/instance/preempted"
    "?wait_for_change=true&timeout_sec=300"
)
COMMANDS = {"start", "interrupt", "kill"}


def locations(root, app, run_id):
    base = Path(root) / app
    return base, base / "runs" / run_id, base / "artifacts" / "runs" / run_id


def _json_bytes(value):
    return [json.dumps(value, indent=2).encode() + b"\n"]


def launch(root, app, run_id, concurrent=False, module="skyrun.remote.vm"):
    """Start module's detached runner, which survives the ssh session; hold the VM lock for it."""
    _, control, _ = locations(root, app, run_id)
    spec = json.loads(sys.stdin.buffer.read())
    if spec["run_id"] != run_id:
        raise ValueError("spec does not match the run ID")
    control.mkdir(parents=True)
    atomic_write(control / "spec.json", _json_bytes(spec))
    runtime = Path(__file__).resolve().parents[2]
    (control / "vm").write_text(
        f"PYTHONPATH={shlex.quote(str(runtime))} exec {shlex.quote(sys.executable)}"
        ' -m skyrun.remote.vm "$@"\n'
    )
    descriptors = ()
    if not concurrent:
        descriptor = os.open(Path(root) / "lock", os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            active = (Path(root) / "active").read_text().strip() or "unknown"
            raise SystemExit(
                f"VM busy with run {active}: 'skyrun attach {active}' or 'skyrun stop {active}'"
            ) from None
        (Path(root) / "active").write_text(run_id + "\n")
        descriptors = (descriptor,)
    bin_dir = str(Path(sys.executable).parent)
    env = {
        **os.environ,
        "PATH": bin_dir + os.pathsep + os.environ.get("PATH", ""),
        "VIRTUAL_ENV": str(Path(bin_dir).parent),
        "PYTHONPATH": str(runtime),
    }
    with (control / "runner.log").open("ab") as log:
        process = subprocess.Popen(
            [sys.executable, "-m", module, "runner", str(root), app, run_id],
            cwd=root,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            pass_fds=descriptors,
        )
    (control / "pid").write_text(f"{process.pid}\n")


def _watch_preemption(event):
    """GCE's in-guest preemption signal; silently unavailable elsewhere."""
    request = urllib.request.Request(PREEMPTED_URL, headers={"Metadata-Flavor": "Google"})
    while not event.is_set():
        try:
            with urllib.request.urlopen(request, timeout=330) as response:
                if response.read().strip() == b"TRUE":
                    event.set()
        except OSError:
            return


def runner(root, app, run_id):
    """Handshake, then the shared engine; a preemption notice is a short graceful stop."""
    from skyrun.remote.app import materialize_source
    from skyrun.remote.engine import run_workload

    base, control, artifacts = locations(root, app, run_id)
    spec = json.loads((control / "spec.json").read_text())
    work = Path(root) / "work" / run_id
    preempted = threading.Event()
    signal.signal(signal.SIGTERM, lambda *args: preempted.set())
    threading.Thread(target=_watch_preemption, args=(preempted,), daemon=True).start()
    offset = 0
    preempted_at = None

    def read_commands():
        nonlocal offset
        try:
            with (control / "commands").open("rb") as stream:
                stream.seek(offset)
                data = stream.read()
        except FileNotFoundError:
            return []
        data = data[: data.rfind(b"\n") + 1]
        offset += len(data)
        return [c for c in data.decode(errors="replace").split() if c in COMMANDS]

    started = time.monotonic()
    try:
        for name, reference in spec.get("gcp_secrets", {}).items():
            secret, _, version = reference.partition(":")
            os.environ[name] = subprocess.run(
                ["gcloud", "secrets", "versions", "access", version or "latest"]
                + ["--secret", secret, "--quiet"],
                capture_output=True,
                text=True,
                check=True,
            ).stdout
        (control / "ready").touch()
        initial_command = None
        deadline = time.monotonic() + 60
        while initial_command is None and time.monotonic() < deadline:
            commands = read_commands()
            initial_command = "interrupt" if preempted.is_set() else next(iter(commands), None)
            if initial_command is None:
                time.sleep(0.1)

        def poll_control():
            nonlocal preempted_at
            if initial_command != "start":
                return "interrupt"
            commands = read_commands()
            if preempted.is_set():
                preempted_at = preempted_at or time.monotonic()
                grace = spec.get("preemption_grace_seconds", 25)
                return "kill" if time.monotonic() - preempted_at >= grace else "interrupt"
            return (
                "kill" if "kill" in commands else "interrupt" if "interrupt" in commands else None
            )

        source = work / "source"
        source.mkdir(parents=True)
        if initial_command == "start":
            materialize_source(spec["source"], base / "source" / "blobs", source)
        result = run_workload(
            spec,
            source,
            work / "workspace",
            artifacts,
            base / "cache",
            poll_control=poll_control,
            emit=lambda data: True,  # console.log is the stream; attach tails it
        )
    except Exception as error:
        metadata = artifacts / "_runner"
        metadata.mkdir(parents=True, exist_ok=True)
        if isinstance(error, subprocess.CalledProcessError):
            error = RuntimeError(f"cannot read secret: {error.stderr.strip()[-500:]}")
        result = {
            **spec,
            "status": "failed",
            "returncode": 1,
            "started": False,
            "forced": False,
            "elapsed_seconds": round(time.monotonic() - started, 3),
            "error": f"{type(error).__name__}: {error}",
        }
        with (metadata / "console.log").open("ab") as log:
            log.write(traceback.format_exc().encode())
    finally:
        shutil.rmtree(work, ignore_errors=True)
    if preempted.is_set() and result.get("started"):
        result.update(status="preempted", returncode=1, preempted=True)
    atomic_write(artifacts / "_runner" / "result.json", _json_bytes(result))
    atomic_write(control / "result.json", _json_bytes(result))


def _alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return True


def attach(root, app, run_id, offset):
    """Frames on stdout: S start offset, E event, O output, R result, X runner lost, H heartbeat."""
    _, control, artifacts = locations(root, app, run_id)
    log = artifacts / "_runner" / "console.log"
    out = sys.stdout.buffer
    pid = int((control / "pid").read_text())
    offset = int(offset)
    if offset < 0:
        offset = max(0, (log.stat().st_size if log.exists() else 0) + offset)
    ready = False
    heartbeat = time.monotonic()

    def frame(kind, payload=b""):
        out.write(kind + struct.pack(">I", len(payload)) + payload)
        out.flush()

    try:
        frame(b"S", str(offset).encode())
        while True:
            finished = (control / "result.json").exists()
            alive = finished or _alive(pid)
            if not ready and (control / "ready").exists():
                frame(b"E", b"ready")
                ready = True
            if log.exists():
                with log.open("rb") as stream:
                    stream.seek(offset)
                    while data := stream.read(65536):
                        offset += len(data)
                        frame(b"O", data)
            if finished:
                frame(b"R", (control / "result.json").read_bytes())
                return
            if not alive and not (control / "result.json").exists():
                frame(b"X", b"runner exited without a result (VM preempted or rebooted?)")
                return
            if time.monotonic() - heartbeat >= 5:
                frame(b"H")
                heartbeat = time.monotonic()
            time.sleep(0.05)
    except BrokenPipeError:
        return


def cancel(root, app, run_id):
    """Emergency stop: SIGKILL the runner and every workload process group it started."""
    _, control, _ = locations(root, app, run_id)
    pid = int((control / "pid").read_text())
    for stat in Path("/proc").glob("[0-9]*/stat"):
        try:
            if int(stat.read_text().rsplit(")", 1)[1].split()[1]) == pid:
                os.killpg(int(stat.parent.name), signal.SIGKILL)
        except (OSError, ValueError, IndexError):
            continue
    with contextlib.suppress(ProcessLookupError):
        os.killpg(pid, signal.SIGKILL)


def main(argv, module="skyrun.remote.vm"):
    verb, root, app, run_id, *rest = argv
    validate_run_id(run_id)
    if verb not in {"launch", "runner", "attach", "cancel"} or "/" in app or app.startswith("."):
        raise SystemExit("usage: vm launch|runner|attach|cancel ROOT APP RUN_ID")
    root = Path(root).resolve()
    if verb == "launch":
        launch(root, app, run_id, concurrent="--concurrent" in rest, module=module)
    elif verb == "runner":
        runner(root, app, run_id)
    elif verb == "attach":
        attach(root, app, run_id, rest[0] if rest else 0)
    else:
        cancel(root, app, run_id)


if __name__ == "__main__":
    main(sys.argv[1:])
