"""Compute Engine VM implementation driven by the gcloud CLI and the ssh it resolves.

The VM, its GPUs, disk, network access, and Secret Manager secrets belong to the user.
Skyrun starts or stops the VM only when configured to, and otherwise keeps all of its
state under the remote root on the VM disk (see skyrun.remote.vm).
"""

import contextlib
import hashlib
import json
import os
import shlex
import shutil
import struct
import subprocess
import tarfile
import tempfile
import threading
import time
from collections import deque
from importlib.metadata import version
from io import BytesIO
from pathlib import Path, PurePosixPath

from skyrun.errors import ConfigError, ProviderError
from skyrun.paths import atomic_write, checked_root, inside, validate_run_id
from skyrun.providers.modal import LOCAL_METADATA as MODAL_METADATA
from skyrun.providers.modal import RUNTIME_FILES as MODAL_RUNTIME
from skyrun.session import StopRequests, wait_for_result

LOCAL_METADATA = MODAL_METADATA | {"detached.json"}
RUNTIME_FILES = (*MODAL_RUNTIME, "remote/vm.py")
CHUNK_SIZE = 1024 * 1024
# Builds VM environments. Bump deliberately: the version is part of every environment hash.
UV_VERSION = "0.13.8"


def _json_bytes(value):
    return [json.dumps(value, indent=2).encode() + b"\n"]


def _tar(entries):
    stream = BytesIO()
    with tarfile.open(fileobj=stream, mode="w") as archive:
        for name, data in entries:
            info = tarfile.TarInfo(name)
            info.size, info.mode = len(data), 0o644
            archive.addfile(info, BytesIO(data))
    return stream.getvalue()


def runtime_files():
    package = Path(__file__).resolve().parents[1]
    return [(name, (package / name).read_bytes()) for name in RUNTIME_FILES]


def digest(*parts):
    fingerprint = hashlib.sha256()
    for part in parts:
        data = part if isinstance(part, bytes) else json.dumps(part, sort_keys=True).encode()
        fingerprint.update(hashlib.sha256(data).digest())
    return fingerprint.hexdigest()[:32]


def environment_hash(config, source):
    """The VM counterpart of a Modal image: one uv venv per dependency set."""
    image = config["image"]
    return digest(
        image["python_version"],
        source.requirements.read_bytes() if source.requirements else b"",
        image["pip_packages"],
        image["apt_packages"],
        version("pathspec"),
        UV_VERSION,
    )


def remote_root(config):
    root = config["gcp"]["remote_root"]
    return '"$HOME"' + root[1:] if root.startswith("~") else root


def environment_script(config, source, root, name):
    image = config["image"]
    requirements = source.requirements.read_text(encoding="utf-8") if source.requirements else ""
    if "SKYRUN_EOF" in requirements:
        raise ValueError("image.requirements cannot contain the line SKYRUN_EOF")
    packages = " ".join(shlex.quote(p) for p in image["apt_packages"])
    pip = " ".join(
        shlex.quote(p) for p in [*image["pip_packages"], "pathspec==" + version("pathspec")]
    )
    apt = (
        f"""missing=""
for package in {packages}; do dpkg -s "$package" >/dev/null 2>&1 || missing="$missing $package"; done
if [ -n "$missing" ]; then
  {{ sudo -n apt-get update -qq && sudo -n env DEBIAN_FRONTEND=noninteractive apt-get install -y -qq $missing; }} \\
    || {{ echo "cannot install apt packages:$missing (needs passwordless sudo); install them on the VM" >&2; exit 1; }}
fi
"""
        if packages
        else ""
    )
    install = '"$UV" pip install --quiet --python "$E/bin/python"'
    installer = f"https://astral.sh/uv/{UV_VERSION}/install.sh"
    return f"""set -eu
R={root}
E="$R/envs/{name}"
U="$R/uv/{UV_VERSION}"
mkdir -p "$R/envs" "$U"
exec 9>"$R/envs/.lock"
flock 9
[ -f "$E/.complete" ] && exit 0
{apt}UV="$U/uv"
if [ ! -x "$UV" ]; then
  {{ curl -LsSf {installer} || wget -qO- {installer}; }} \\
    | env UV_INSTALL_DIR="$U" UV_NO_MODIFY_PATH=1 INSTALLER_NO_MODIFY_PATH=1 sh >/dev/null
fi
rm -rf "$E"
"$UV" venv --quiet --python {shlex.quote(image["python_version"])} "$E"
cat > "$E/requirements.txt" <<'SKYRUN_EOF'
{requirements}
SKYRUN_EOF
{install + ' -r "$E/requirements.txt"' if requirements else ":"}
{install} {pip}
touch "$E/.complete"
"""


def check_gpu(request, info, detected):
    """run.gpu is an assertion about the user's VM, never a resource request."""
    if request is None:
        return
    name, _, count = request.partition(":")
    if not count.isdigit() and count:
        raise ConfigError(f"run.gpu must be TYPE or TYPE:COUNT, got {request!r}")
    wanted = name.lower().removeprefix("nvidia-")
    attached = [
        (
            item["acceleratorType"]
            .rsplit("/", 1)[-1]
            .removeprefix("nvidia-")
            .removeprefix("tesla-"),
            item.get("acceleratorCount", 1),
        )
        for item in info.get("guestAccelerators", [])
    ]
    found = sum(n for kind, n in attached if kind == wanted or kind.startswith(wanted + "-"))
    if found != int(count or 1):
        actual = ", ".join(f"{kind}:{n}" for kind, n in attached) or "no GPUs"
        raise ConfigError(f"run.gpu {request} does not match VM {info['name']} ({actual})")
    if not detected:
        raise ProviderError(
            f"VM {info['name']} has GPUs but nvidia-smi found none; install the NVIDIA driver"
        )


def extract_artifacts(stream, destination):
    """Validate every tar member like a Volume download; never follow or create links."""
    destination = checked_root(destination)
    count = 0
    with tarfile.open(fileobj=stream, mode="r|") as archive:
        for member in archive:
            name = member.name.removeprefix("./")
            if not member.isfile() or not name:
                continue
            if PurePosixPath(name).parts[0] in LOCAL_METADATA:
                raise ValueError(f"remote artifact collides with local run metadata: {name}")
            target = inside(destination, name, allow_hidden=True)
            data = archive.extractfile(member)
            atomic_write(target, iter(lambda data=data: data.read(CHUNK_SIZE), b""))
            count += 1
    return count


class Machine:
    """One user-owned VM: gcloud for control, multiplexed ssh for everything on the VM."""

    def __init__(self, config):
        self.settings = config["gcp"]
        self.name = self.settings["instance"]
        self.project = self.settings["project"]
        if not self.project:
            self.project = self._config_value("project")
        self.zone = self.settings["zone"] or self._config_value("compute/zone")
        self.started = False
        self.argv = self.mode = self.sockets = None
        self.error = ""

    def _config_value(self, name):
        value = self.gcloud("config", "get-value", name, json_output=False).strip()
        if not value:
            key = "zone" if name == "compute/zone" else name
            raise ConfigError(f"set gcp.{key} or run: gcloud config set {name} VALUE")
        return value

    def gcloud(self, *args, json_output=True):
        argv = [self.settings["gcloud"], *args, "--quiet", "--verbosity=error"]
        if self.project:
            argv.append("--project=" + self.project)
        if json_output:
            argv.append("--format=json")
        try:
            result = subprocess.run(
                argv,
                capture_output=True,
                text=True,
                start_new_session=True,
                env={**os.environ, "CLOUDSDK_CORE_DISABLE_PROMPTS": "1"},
            )
        except FileNotFoundError as error:
            raise ConfigError(
                "Google Cloud CLI not found; install gcloud or set gcp.gcloud"
            ) from error
        if result.returncode:
            raise ProviderError(
                f"gcloud {' '.join(args[:3])} failed: {result.stderr.strip()[-800:]}"
            )
        return json.loads(result.stdout or "null") if json_output else result.stdout

    def describe(self):
        return self.gcloud("compute", "instances", "describe", self.name, "--zone", self.zone)

    def ensure_running(self):
        info = self.describe()
        if info["status"] == "TERMINATED" and self.settings["start"] == "if-stopped":
            print(f"Starting VM {self.name} ({self.zone})", flush=True)
            self.gcloud("compute", "instances", "start", self.name, "--zone", self.zone)
            self.started = True
            info = self.describe()
        if info["status"] != "RUNNING":
            raise ProviderError(
                f"VM {self.name} is {info['status']}; start or resume it, "
                f"e.g. gcloud compute instances start {self.name} --zone {self.zone}"
            )
        return info

    def _ssh_options(self):
        options = ["--zone", self.zone]
        if self.settings["tunnel_through_iap"]:
            options.append("--tunnel-through-iap")
        if self.settings["internal_ip"]:
            options.append("--internal-ip")
        return options

    def _options(self):
        return [
            "-T",
            *("-o", "BatchMode=yes", "-o", "ControlMaster=auto"),
            *("-o", f"ControlPath={self.sockets}/%C", "-o", "ControlPersist=60"),
            *("-o", "ServerAliveInterval=15", "-o", "ConnectTimeout=20"),
            *("-o", "LogLevel=ERROR"),
            *self.settings["ssh_flags"],
        ]

    def _direct(self):
        """The exact ssh argv gcloud would run, or None if its output cannot be used."""
        output = self.gcloud(
            "compute", "ssh", self.name, *self._ssh_options(), "--dry-run", json_output=False
        )
        try:
            argv = shlex.split(output.strip().splitlines()[-1])
        except (ValueError, IndexError):
            return None
        argv = [a for a in argv if a not in {"-t", "-T"}]
        if len(argv) < 2 or argv[-1].startswith("-"):
            return None
        return [*argv[:-1], *self._options(), argv[-1]]

    def _fallback(self):
        return [
            self.settings["gcloud"],
            "compute",
            "ssh",
            self.name,
            *self._ssh_options(),
            "--quiet",
            "--verbosity=error",
            "--project=" + self.project,
        ]

    def connect(self):
        """Prefer plain multiplexed ssh resolved by gcloud; else run every call through gcloud."""
        if self.mode is not None:
            return
        self.sockets = tempfile.mkdtemp(prefix="skyrun-ssh-")
        for _ in range(8):
            if self._try("ssh", self._direct()):
                return
            # gcloud publishes keys and records host keys; then the fast path usually works.
            if self._try("gcloud", self._fallback()):
                if self._try("ssh", self._direct()):
                    return
                self.argv, self.mode = self._fallback(), "gcloud"
                print("Note: using gcloud compute ssh for each VM command (slower).", flush=True)
                return
            time.sleep(5)
        self.argv = self.mode = None
        raise ProviderError(
            f"cannot reach VM {self.name} over ssh: {self.error}\n"
            f"Try: gcloud compute ssh {self.name} {' '.join(self._ssh_options())} --troubleshoot"
        )

    def _try(self, mode, argv):
        if argv is None:
            return False
        self.argv, self.mode = argv, mode
        try:
            result = self._run("true")
        except OSError as error:  # e.g. an unusable program in gcloud's dry-run output
            self.error = str(error)
            return False
        self.error = result.stderr.decode(errors="replace").strip()[-500:]
        return result.returncode == 0

    def _command(self, script):
        command = "sh -c " + shlex.quote(script)
        if self.mode == "gcloud":
            return [*self.argv, "--command", command, "--", *self._options()]
        return [*self.argv, command]

    def _run(self, script, data=None):
        return subprocess.run(
            self._command(script),
            input=data,
            stdin=None if data is not None else subprocess.DEVNULL,
            capture_output=True,
            start_new_session=True,
        )

    def ssh(self, script, data=None):
        result = self._run(script, data)
        if result.returncode:
            raise ProviderError(
                f"VM command failed (exit {result.returncode}): "
                + result.stderr.decode(errors="replace").strip()[-1500:]
            )
        return result.stdout

    def popen(self, script, **options):
        return subprocess.Popen(
            self._command(script),
            stdin=subprocess.DEVNULL,
            start_new_session=True,
            **options,
        )

    def was_preempted(self):
        try:
            if self.describe()["status"] == "RUNNING":
                return False
            return bool(
                self.gcloud(
                    "compute",
                    "operations",
                    "list",
                    "--zones",
                    self.zone,
                    "--filter",
                    f"operationType=compute.instances.preempted AND targetLink~/{self.name}$",
                )
            )
        except Exception:
            return False

    def close(self):
        if self.mode == "ssh":
            with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                subprocess.run(
                    [*self.argv[:-1], "-O", "exit", self.argv[-1]],
                    capture_output=True,
                    start_new_session=True,
                    timeout=10,
                )
        self.argv = self.mode = None
        if self.sockets:
            shutil.rmtree(self.sockets, ignore_errors=True)
            self.sockets = None


def frames(stream):
    while len(header := stream.read(5)) == 5:
        size = struct.unpack(">I", header[1:])[0]
        payload = stream.read(size)
        if len(payload) != size:
            return
        yield header[:1], payload


class Attachment:
    """The live link to a detached runner, shaped like a Modal FunctionCall and Queue."""

    def __init__(self, machine, root, app, run_id, offset=0):
        self.machine = machine
        self.control = f"{root}/{app}/runs/{run_id}"
        self.verb = f"sh {self.control}/vm {{}} {root} {app} {run_id}"
        self.object_id = f"gcp:{machine.project}/{machine.zone}/{machine.name}/{run_id}"
        self.offset = offset
        self.queues = {"events": deque(), "output": deque()}
        self.done = threading.Event()
        self.result = self.error = self.process = None
        self.closed = self.runner_lost = False
        threading.Thread(target=self._follow, daemon=True).start()

    def _follow(self):
        failures, ready = 0, False
        while not self.closed:
            self.process = self.machine.popen(
                self.verb.format("attach") + f" {self.offset}",
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
            try:
                for kind, payload in frames(self.process.stdout):
                    failures = 0
                    if kind == b"S":
                        self.offset = int(payload)
                    elif kind == b"O":
                        self.offset += len(payload)
                        self.queues["output"].append(payload)
                    elif kind == b"E" and not ready:
                        ready = True
                        self.queues["events"].append(payload.decode())
                    elif kind in {b"R", b"X"}:
                        if kind == b"R":
                            self.result = json.loads(payload)
                        else:
                            self.runner_lost = True
                            self.error = ProviderError(payload.decode(errors="replace"))
                        self.done.set()
                        return
            finally:
                self.process.kill()
                self.process.wait()
            if self.closed:
                return
            failures += 1
            if failures > 5:
                self.error = ProviderError("lost the ssh connection to the VM")
                self.done.set()
                return
            print("\n[launcher] connection lost; reattaching", flush=True)
            time.sleep(2 * failures)

    def get_many(self, count, *, block=False, partition):
        queue, items = self.queues[partition], []
        while queue and len(items) < count:
            items.append(queue.popleft())
        return items

    def put(self, value, *, partition):
        if partition != "commands" or value not in {"start", "interrupt", "kill"}:
            raise ValueError(f"unsupported command: {value!r}")
        self.machine.ssh(f"printf '%s\\n' {value} >> {self.control}/commands")

    def get(self, timeout=None):
        if not self.done.wait(timeout):
            raise TimeoutError
        if self.error is not None:
            raise self.error
        return self.result

    def cancel(self, **kwargs):
        self.machine.ssh(self.verb.format("cancel"))

    def close(self):
        self.closed = True
        if self.process is not None:
            with contextlib.suppress(OSError):
                self.process.kill()


class GcpProvider:
    section = "gcp"  # config table named in user-facing messages

    def __init__(self):
        self.machine = None

    def _machine(self, config):
        if self.machine is None:
            self.machine = Machine(config)
        return self.machine

    def _connected(self, config):
        machine = self._machine(config)
        info = machine.ensure_running()
        machine.connect()
        return machine, info

    def run(self, config, source, spec, destination):
        try:
            result = self._run(config, source, spec, destination)
        except BaseException:
            if self.machine is not None:
                self.machine.close()
            raise
        if result.get("canceled_before_start"):
            self._finish(config)
        return result

    def _run(self, config, source, spec, destination):
        settings, app, run_id = config["gcp"], config["run"]["app_name"], spec["run_id"]
        machine, info = self._connected(config)
        root = remote_root(config)
        grace = min(spec["shutdown_grace_seconds"], settings["preemption_grace_seconds"])
        scheduling = info.get("scheduling", {})
        spot = scheduling.get("provisioningModel") == "SPOT" or scheduling.get("preemptible")
        if settings["provisioning"] == ("standard" if spot else "spot"):
            raise ConfigError(
                f"VM {machine.name} is {'Spot' if spot else 'standard'}; "
                f"gcp.provisioning requires {settings['provisioning']}"
            )
        if spot:
            action = scheduling.get("instanceTerminationAction", "STOP")
            print(
                f"VM {machine.name} is Spot (on preemption: {action}); a checkpoint gets ≤{grace}s",
                flush=True,
            )
            if action == "DELETE":
                print("Warning: preemption deletes the VM and its unsaved artifacts.", flush=True)
        runtime = runtime_files()
        runtime_name = digest(*(part for item in runtime for part in item))
        env_name = environment_hash(config, source)
        probe = machine.ssh(
            f"""R={root}; B="$R/{app}/source/blobs"; mkdir -p "$B"
[ -f "$R/runtime/{runtime_name}/.complete" ] && echo runtime=1
[ -f "$R/envs/{env_name}/.complete" ] && echo env=1
nvidia-smi --query-gpu=name --format=csv,noheader 2>/dev/null | sed 's/^/gpu=/'
find "$B" -maxdepth 1 -type f -printf 'blob=%f %s\\n'
"""
        ).decode()
        facts = [line.partition("=") for line in probe.splitlines()]
        check_gpu(spec["gpu_request"], info, [v for k, _, v in facts if k == "gpu"])
        if ("runtime", "=", "1") not in facts:
            machine.ssh(
                f"""set -e; D={root}/runtime/{runtime_name}; rm -rf "$D"; mkdir -p "$D/skyrun"
tar -x -C "$D/skyrun"; touch "$D/.complete\"""",
                _tar(runtime),
            )
        if ("env", "=", "1") not in facts:
            print(f"Preparing VM environment {env_name[:12]} (first run for these dependencies)")
            machine.ssh(environment_script(config, source, root, env_name))
        existing = dict(v.split() for k, _, v in facts if k == "blob")
        missing = {
            entry["sha256"]: source.project / entry["path"]
            for entry in source.manifest["files"]
            if existing.get(entry["sha256"]) != str(entry["bytes"])
        }
        if missing:
            machine.ssh(
                f"""set -e; B={root}/{app}/source/blobs; T=$(mktemp -d "$B/.incoming-XXXXXX")
tar -x -C "$T"
for f in "$T"/*; do n=${{f##*/}}
  [ "$(sha256sum "$f" | cut -c1-64)" = "$n" ] || {{ echo "corrupt upload $n" >&2; rm -rf "$T"; exit 1; }}
  mv -f "$f" "$B/$n"; done
rmdir "$T\"""",
                _tar((name, path.read_bytes()) for name, path in sorted(missing.items())),
            )
        print(f"Source cache: uploaded {len(missing)} new content blobs", flush=True)
        remote_spec = {
            **spec,
            "gcp_secrets": settings["secrets"],
            "preemption_grace_seconds": grace,
        }
        concurrent = " --concurrent" if settings["concurrent_runs"] else ""
        machine.ssh(
            f'R={root}; PYTHONPATH="$R/runtime/{runtime_name}" exec "$R/envs/{env_name}/bin/python"'
            f' -m skyrun.remote.vm launch "$R" {app} {run_id}{concurrent}',
            json.dumps(remote_spec).encode(),
        )
        attachment = Attachment(machine, root, app, run_id)
        atomic_write(destination / "call.json", _json_bytes({"call_id": attachment.object_id}))
        return self._follow(attachment, spec, destination)

    def _follow(self, attachment, spec, destination):
        run_id = spec["run_id"]
        try:
            with StopRequests() as stops:
                return wait_for_result(attachment, attachment, spec, stops)
        except KeyboardInterrupt:
            with contextlib.suppress(Exception):
                attachment.cancel()
            atomic_write(
                destination / "interrupted.json",
                _json_bytes({"status": "interrupted", "call_id": attachment.object_id}),
            )
            print(f"Emergency stop. Recover saved files with: skyrun download {run_id}", flush=True)
            raise
        except Exception as error:
            if attachment.machine.was_preempted():
                atomic_write(destination / "interrupted.json", _json_bytes({"status": "preempted"}))
                raise ProviderError(
                    f"VM was preempted. Files stay on its disk: 'skyrun download {run_id}' "
                    f"(starts it if {self.section}.start = if-stopped); rerun to resume from checkpoints."
                ) from error
            if attachment.runner_lost:
                raise ProviderError(
                    f"{error}. Recover committed files: skyrun download {run_id}"
                ) from error
            atomic_write(
                destination / "detached.json",
                _json_bytes({"status": "detached", "error": str(error)}),
            )
            raise ProviderError(
                f"{error}\nThe run continues on the VM. Reattach: skyrun attach {run_id}; "
                f"stop: skyrun stop {run_id}"
            ) from error
        finally:
            attachment.close()

    def attach(self, config, run_id, destination):
        machine, _ = self._connected(config)
        root, app = remote_root(config), config["run"]["app_name"]
        submitted = destination / "submitted.json"
        if not submitted.exists():
            spec = machine.ssh(f"cat {root}/{app}/runs/{validate_run_id(run_id)}/spec.json")
            atomic_write(submitted, [spec])
        spec = json.loads(submitted.read_text())
        print(f"Attached to {run_id}; showing the last 64 KiB of output first.", flush=True)
        return self._follow(Attachment(machine, root, app, run_id, -65536), spec, destination)

    def stop(self, config, run_id, *, force=False):
        machine, _ = self._connected(config)
        control = (
            f"{remote_root(config)}/{config['run']['app_name']}/runs/{validate_run_id(run_id)}"
        )
        command = "kill" if force else "interrupt"
        machine.ssh(
            f'[ -d {control} ] || {{ echo "no run {run_id} on this VM" >&2; exit 3; }}\n'
            f"printf '%s\\n' {command} >> {control}/commands"
        )
        machine.close()
        print(f"{'Force' if force else 'Stop'} requested for {run_id}", flush=True)

    def download(self, config, run_id, destination):
        machine, _ = self._connected(config)
        directory = f"{remote_root(config)}/{config['run']['app_name']}/artifacts/runs/{validate_run_id(run_id)}"
        process = machine.popen(
            f"[ -d {directory} ] || exit 3; tar -C {directory} -cf - .",
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            count = extract_artifacts(process.stdout, destination)
        finally:
            process.stdout.close()
            error = process.stderr.read().decode(errors="replace").strip()
            process.wait()
        if process.returncode == 3 or (not process.returncode and not count):
            raise FileNotFoundError(f"no committed files for {run_id} on VM {machine.name}")
        if process.returncode:
            raise ProviderError(f"artifact download failed: {error[-800:]}")
        print(f"Downloaded {count} files to {destination}", flush=True)
        self._finish(config)
        return count

    def _finish(self, config):
        machine, policy = self.machine, config["gcp"]["stop_after"]
        if policy == "always" or (policy == "if-started" and machine.started):
            print(f"Stopping VM {machine.name}", flush=True)
            machine.gcloud(
                "compute",
                "instances",
                "stop",
                machine.name,
                "--zone",
                machine.zone,
                "--async",
                json_output=False,
            )
        machine.close()
