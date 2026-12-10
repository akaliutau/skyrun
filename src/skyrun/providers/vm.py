"""Shared base for user-owned VMs reached over ssh. Nothing here knows a particular cloud.

A provider module supplies a Machine (control API, address, readiness) and a VmProvider
(settings, checks, secrets, stop policy). State on the VM is described in skyrun.remote.vm.
"""

import contextlib
import hashlib
import json
import shlex
import shutil
import struct
import subprocess
import tarfile
import threading
import time
from abc import ABC, abstractmethod
from collections import deque
from importlib.metadata import version
from io import BytesIO
from pathlib import Path, PurePosixPath

from skyrun.errors import ProviderError
from skyrun.paths import atomic_write, checked_root, inside, validate_run_id
from skyrun.providers.modal import LOCAL_METADATA as MODAL_METADATA
from skyrun.providers.modal import RUNTIME_FILES as MODAL_RUNTIME
from skyrun.session import StopRequests, wait_for_result

LOCAL_METADATA = MODAL_METADATA | {"detached.json"}
RUNTIME_FILES = (*MODAL_RUNTIME, "remote/vm.py")
CHUNK_SIZE = 1024 * 1024
# Builds VM environments. Bump deliberately: the version is part of every environment hash.
UV_VERSION = "0.13.8"
# Ubuntu images run unattended-upgrades, which can hold the dpkg lock for minutes after boot.
APT_WAIT = """i=0; while sudo -n fuser /var/lib/dpkg/lock-frontend >/dev/null 2>&1; do
  [ $i -ge 150 ] && { echo "apt is locked by another process (unattended-upgrades?)" >&2; exit 1; }
  [ $i -eq 0 ] && echo "Waiting for apt (unattended-upgrades)..." >&2; i=$((i+1)); sleep 2; done
"""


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


def digest(*parts):
    fingerprint = hashlib.sha256()
    for part in parts:
        data = part if isinstance(part, bytes) else json.dumps(part, sort_keys=True).encode()
        fingerprint.update(hashlib.sha256(data).digest())
    return fingerprint.hexdigest()[:32]


def environment_hash(config, source):
    image = config["image"]
    return digest(
        image["python_version"],
        source.requirements.read_bytes() if source.requirements else b"",
        image["pip_packages"],
        image["apt_packages"],
        version("pathspec"),
        UV_VERSION,
    )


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


def ubuntu_environment_script(config, source, root, name):
    script = environment_script(config, source, root, name)
    return APT_WAIT + script if config["image"]["apt_packages"] else script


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


class Machine(ABC):
    section: str  # config table, also named in user-facing messages

    def __init__(self, config):
        self.settings = config[self.section]
        self.name = self.settings["instance"]
        self.info = None  # the last describe() result, for providers that reuse it
        self.started = False
        self.argv = self.mode = self.sockets = None
        self.error = ""

    @property
    @abstractmethod
    def identity(self):
        """Prefix of the call ID in run records, e.g. cloud:project/name."""

    @abstractmethod
    def describe(self):
        """Current VM facts from the provider, in the provider's own format."""

    @abstractmethod
    def ensure_running(self):
        """Start the VM if configured to, wait until it is usable, and return its facts."""

    @abstractmethod
    def connect(self):
        """Find a working ssh argv with _try(), or raise ProviderError; no-op when connected."""

    @abstractmethod
    def was_preempted(self):
        """Whether the provider took the VM away. Must not raise."""

    def _options(self):
        return [
            "-T",
            *("-o", "BatchMode=yes", "-o", "ControlMaster=auto"),
            *("-o", f"ControlPath={self.sockets}/%C", "-o", "ControlPersist=60"),
            *("-o", "ServerAliveInterval=15", "-o", "ConnectTimeout=20"),
            *("-o", "LogLevel=ERROR"),
            *self.settings["ssh_flags"],
        ]

    def _try(self, mode, argv):
        if argv is None:
            return False
        self.argv, self.mode = argv, mode
        try:
            result = self._run("true")
        except OSError as error:  # e.g. the program does not exist
            self.error = str(error)
            return False
        self.error = result.stderr.decode(errors="replace").strip()[-500:]
        return result.returncode == 0

    def _command(self, script):
        return [*self.argv, "sh -c " + shlex.quote(script)]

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
        self.object_id = f"{machine.identity}/{run_id}"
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


class VmProvider(ABC):
    machine_class: type[Machine]
    remote_module = "skyrun.remote.vm"
    runtime_files = RUNTIME_FILES
    noun = "VM"
    environment_label = "VM environment"
    extra_probe = ""  # shell lines printing key=value facts for _check_host
    environment_script = staticmethod(environment_script)

    def __init__(self):
        self.machine = None

    @property
    def section(self):
        return self.machine_class.section

    @staticmethod
    @abstractmethod
    def check_gpu(request, info, detected):
        """Raise unless run.gpu matches the VM; detected holds nvidia-smi names."""

    @abstractmethod
    def _stop_machine(self, config):
        """Stop the VM so that it no longer bills compute; stop_after already asked for it."""

    def _in_use(self, config):
        """Whether another run holds the VM lock. concurrent_runs takes no lock, so it is not seen."""
        # Wait briefly: the runner that just finished may still hold the lock.
        lock = self.machine._run(f"flock -w 5 {self._root(config)}/lock true || echo busy")
        if lock.stdout.strip():
            print(f"VM {self.machine.name} is in use; not stopping it", flush=True)
            return True
        return False

    def _prepare(self, settings, spec, info):
        """Check VM facts before anything is uploaded; return the spec the runner receives."""
        return spec

    def _check_host(self, spec, info, facts):
        self.check_gpu(spec["gpu_request"], info, [v for k, _, v in facts if k == "gpu"])

    def _deliver_secrets(self, config, run_id):  # noqa: B027 - optional hook
        """For providers whose VM cannot read secrets itself; runs just before launch."""

    def _root(self, config):
        root = config[self.section]["remote_root"]
        return '"$HOME"' + root[1:] if root.startswith("~") else root

    def _machine(self, config):
        if self.machine is None:
            self.machine = self.machine_class(config)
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
        settings, app, run_id = config[self.section], config["run"]["app_name"], spec["run_id"]
        machine, info = self._connected(config)
        root = self._root(config)
        remote_spec = self._prepare(settings, spec, info)
        package = Path(__file__).resolve().parents[1]
        runtime = [(name, (package / name).read_bytes()) for name in self.runtime_files]
        runtime_name = digest(*(part for item in runtime for part in item))
        env_name = environment_hash(config, source)
        # A broken nvidia-smi prints its failure on stdout: take names only on success.
        probe = machine.ssh(
            f"""R={root}; B="$R/{app}/source/blobs"; mkdir -p "$B"
[ -f "$R/runtime/{runtime_name}/.complete" ] && echo runtime=1
[ -f "$R/envs/{env_name}/.complete" ] && echo env=1
names=$(nvidia-smi --query-gpu=name --format=csv,noheader 2>/dev/null) && printf '%s\\n' "$names" | sed 's/^/gpu=/'
{self.extra_probe}find "$B" -maxdepth 1 -type f -printf 'blob=%f %s\\n'
"""
        ).decode()
        facts = [line.partition("=") for line in probe.splitlines()]
        self._check_host(spec, info, facts)
        if ("runtime", "=", "1") not in facts:
            machine.ssh(
                f"""set -e; D={root}/runtime/{runtime_name}; rm -rf "$D"; mkdir -p "$D/skyrun"
tar -x -C "$D/skyrun"; touch "$D/.complete\"""",
                _tar(runtime),
            )
        if ("env", "=", "1") not in facts:
            print(
                f"Preparing {self.environment_label} {env_name[:12]} (first run for these dependencies)"
            )
            machine.ssh(self.environment_script(config, source, root, env_name))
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
        self._deliver_secrets(config, run_id)
        concurrent = " --concurrent" if settings["concurrent_runs"] else ""
        machine.ssh(
            f'R={root}; PYTHONPATH="$R/runtime/{runtime_name}" exec "$R/envs/{env_name}/bin/python"'
            f' -m {self.remote_module} launch "$R" {app} {run_id}{concurrent}',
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
        root, app = self._root(config), config["run"]["app_name"]
        submitted = destination / "submitted.json"
        if not submitted.exists():
            spec = machine.ssh(f"cat {root}/{app}/runs/{validate_run_id(run_id)}/spec.json")
            atomic_write(submitted, [spec])
        spec = json.loads(submitted.read_text())
        print(f"Attached to {run_id}; showing the last 64 KiB of output first.", flush=True)
        return self._follow(Attachment(machine, root, app, run_id, -65536), spec, destination)

    def stop(self, config, run_id, *, force=False):
        machine, _ = self._connected(config)
        control = f"{self._root(config)}/{config['run']['app_name']}/runs/{validate_run_id(run_id)}"
        command = "kill" if force else "interrupt"
        machine.ssh(
            f'[ -d {control} ] || {{ echo "no run {run_id} on this {self.noun}" >&2; exit 3; }}\n'
            f"printf '%s\\n' {command} >> {control}/commands"
        )
        machine.close()
        print(f"{'Force' if force else 'Stop'} requested for {run_id}", flush=True)

    def download(self, config, run_id, destination):
        machine, _ = self._connected(config)
        directory = f"{self._root(config)}/{config['run']['app_name']}/artifacts/runs/{validate_run_id(run_id)}"
        process = machine.popen(
            f"[ -d {directory} ] || exit 3; tar -C {directory} -cf - .",
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            count = extract_artifacts(process.stdout, destination)
        except tarfile.ReadError:
            count = 0  # no archive: the exit status below says why
        finally:
            process.stdout.close()
            error = process.stderr.read().decode(errors="replace").strip()
            process.wait()
        if process.returncode == 3 or (not process.returncode and not count):
            raise FileNotFoundError(
                f"no committed files for {run_id} on {self.noun} {machine.name}"
            )
        if process.returncode:
            raise ProviderError(f"artifact download failed: {error[-800:]}")
        print(f"Downloaded {count} files to {destination}", flush=True)
        self._finish(config)
        return count

    def _finish(self, config):
        machine, policy = self.machine, config[self.section]["stop_after"]
        if policy == "always" or (policy == "if-started" and machine.started):
            self._stop_machine(config)
        machine.close()
