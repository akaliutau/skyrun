"""NVIDIA Brev implementation driven by the brev CLI and plain multiplexed ssh.

The instance, its disk, and its secrets belong to the user: Skyrun never creates or
deletes them. It starts or stops the instance only when configured to. Everything on
the instance is shared with the GCP provider (skyrun.remote.vm, wrapped by
skyrun.remote.brev_vm), and its disk is the cache that Modal keeps in Volumes.
"""

import json
import re
import subprocess
import tempfile
import time
from pathlib import Path

from skyrun.errors import ConfigError, ProviderError
from skyrun.paths import atomic_write, validate_run_id
from skyrun.providers import azure, gcp
from skyrun.providers.gcp import _json_bytes, _tar, digest, environment_hash, extract_artifacts

RUNTIME_FILES = (*gcp.RUNTIME_FILES, "remote/brev_vm.py")
# All normal during boot and restart; RUNNING can precede the end of the build.
BOOTING = {"DEPLOYING", "RUNNING", "STARTING", "STOPPING", "UNHEALTHY"}
READY_TIMEOUT_SECONDS = 1200  # a new T4 took up to 553 s; above run.startup_timeout_seconds
POLL_SECONDS = 5
SSH_ATTEMPTS = 24  # sshd came up 40+ s after the shell reported READY
BREV_ATTEMPTS = 4
BREV_RETRY_SECONDS = 3


def runtime_files():
    package = Path(__file__).resolve().parents[1]
    return [(name, (package / name).read_bytes()) for name in RUNTIME_FILES]


def remote_root(config):
    root = config["brev"]["remote_root"]
    return '"$HOME"' + root[1:] if root.startswith("~") else root


def check_gpu(request, info, detected):
    """run.gpu is an assertion about the user's instance, checked with nvidia-smi."""
    if request is None:
        return
    name, _, count = request.partition(":")
    if not count.isdigit() and count:
        raise ConfigError(f"run.gpu must be TYPE or TYPE:COUNT, got {request!r}")
    wanted = re.compile(rf"\b{re.escape(name.lower().removeprefix('nvidia-'))}\b")
    if sum(bool(wanted.search(gpu.lower())) for gpu in detected) != int(count or 1):
        raise ConfigError(
            f"run.gpu {request} does not match instance {info['name']} "
            f"({info.get('instance_type', 'unknown type')}: {', '.join(detected) or 'no GPUs'}); "
            'use gpu = "" for no GPU'
        )


def _ready(info):
    """UNHEALTHY lags reality: ssh worked under it, and it once lasted 14+ minutes. ssh decides."""
    return (
        info["status"] in {"RUNNING", "UNHEALTHY"}
        and info["build_status"] == "COMPLETED"
        and info["shell_status"] == "READY"
    )


class Machine(gcp.Machine):
    """One user-owned instance: brev for control; the GCP machine's multiplexed ssh for the rest."""

    def __init__(self, config):
        self.settings = config["brev"]
        self.name = self.settings["instance"]
        self.project = self.settings["org"] or "active-org"  # read by Attachment
        self.zone = self.info = None
        self.started = False
        self.argv = self.mode = self.sockets = None
        self.error = ""

    def brev(self, *args, timeout=120):
        """brev can fail briefly (auth, EOF) and hung on an open stdin: bound and retry every call.

        A lost ls or stop must not abort a run and leave the instance billing.
        """
        argv = [self.settings["brev"], *args]
        if self.settings["org"]:
            argv += ["--org", self.settings["org"]]
        for attempt in range(BREV_ATTEMPTS):
            try:
                result = subprocess.run(
                    argv,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    start_new_session=True,
                    timeout=timeout,
                )
            except FileNotFoundError as error:
                raise ConfigError("Brev CLI not found; install it or set brev.brev") from error
            except subprocess.TimeoutExpired as error:
                if attempt == BREV_ATTEMPTS - 1:
                    raise ProviderError(f"brev {args[0]} timed out after {timeout} s") from error
                continue
            if not result.returncode:
                return result.stdout
            if attempt < BREV_ATTEMPTS - 1:
                time.sleep(BREV_RETRY_SECONDS)
        detail = result.stderr.decode(errors="replace").strip()[-800:]
        hint = "; try: brev login" if args[0] == "ls" else ""
        raise ProviderError(f"brev {args[0]} failed (exit {result.returncode}): {detail}{hint}")

    def describe(self):
        for attempt in range(3):  # ls has returned empty output once
            output = self.brev("ls", "--json")
            try:
                listing = json.loads(output)["workspaces"] or []
                break
            except (ValueError, KeyError) as error:
                if attempt == 2:
                    raise ProviderError(f"unreadable brev ls output: {error}") from error
                time.sleep(2)
        for info in listing:
            if info["name"] == self.name:
                self.info = info
                return info
        raise ConfigError(
            f'no Brev instance "{self.name}" in this org; '
            f"create it: brev create {self.name} --type ..."
        )

    def ensure_running(self):
        if self.mode is not None:  # still connected from this run: skip a brev call
            return self.info
        info = self.describe()
        deadline = time.monotonic() + READY_TIMEOUT_SECONDS
        shown = None
        while not _ready(info):
            status = info["status"]
            if status == "STOPPED" and not self.started:
                if self.settings["start"] == "never":
                    raise ProviderError(
                        f"instance {self.name} is STOPPED; start it: brev start {self.name}"
                    )
                print(f"Starting instance {self.name}", flush=True)
                # Only after ls shows STOPPED: brev start can also create from a URL.
                self.brev("start", self.name, "--detached")
                self.started = True
            elif status != "STOPPED" and status not in BOOTING:
                raise ProviderError(f"instance {self.name} is {status}; check: brev ls")
            if time.monotonic() >= deadline:
                raise ProviderError(
                    f"instance {self.name} did not become ready in "
                    f"{READY_TIMEOUT_SECONDS} s (last state: {status})"
                )
            if status != shown:
                print(f"Waiting for instance {self.name} ({status})", flush=True)
                shown = status
            time.sleep(POLL_SECONDS)
            info = self.describe()
        return info

    def connect(self):
        if self.mode is not None:
            return
        # OpenSSH rejects control paths of 108+ bytes; %C alone is 40.
        short = len(tempfile.gettempdir()) <= 50
        self.sockets = tempfile.mkdtemp(prefix="skyrun-ssh-", dir=None if short else "/tmp")
        argv = [
            "ssh",
            *("-F", str(Path.home() / ".brev" / "ssh_config")),
            *self._options(),
            # Brev's generated config would otherwise break framing and expose the ssh agent.
            *("-o", "RequestTTY=no", "-o", "ForwardAgent=no", "-o", "AddKeysToAgent=no"),
            self.name,
        ]
        for attempt in range(SSH_ATTEMPTS):
            if self._try("ssh", argv):
                return
            if attempt == 0:  # a new or restarted instance needs its alias written
                self.brev("refresh")
            if attempt < SSH_ATTEMPTS - 1:
                time.sleep(POLL_SECONDS)
        self.argv = self.mode = None
        raise ProviderError(
            f"cannot reach instance {self.name} over ssh: {self.error}\n"
            f"Try: brev refresh; brev shell {self.name}"
        )

    def was_preempted(self):
        return False

    def read_secrets(self):
        """A Brev instance has no identity to read secrets with, so values come from the client."""
        values = {}
        for variable, name in self.settings["secrets"].items():
            try:
                value = self.brev("secrets", "get-value", "--name", name)
            except ProviderError as error:
                raise ProviderError(
                    f"cannot read Brev secret {name}: {error}; check: brev secrets ls"
                ) from error
            if not value:
                raise ProviderError(f"Brev secret {name} is empty; check: brev secrets ls")
            values[variable] = value.decode()
        return values


class Attachment(gcp.Attachment):
    def __init__(self, machine, root, app, run_id, offset=0):
        super().__init__(machine, root, app, run_id, offset)
        self.object_id = f"brev:{machine.project}/{machine.name}/{run_id}"


class BrevProvider(gcp.GcpProvider):
    """The GCP flow (run, follow, reattach) with Brev control, settings, and remote module."""

    section = "brev"

    def _machine(self, config):
        if self.machine is None:
            self.machine = Machine(config)
        return self.machine

    def _run(self, config, source, spec, destination):
        settings, app, run_id = config["brev"], config["run"]["app_name"], spec["run_id"]
        machine, info = self._connected(config)
        root = remote_root(config)
        runtime = runtime_files()
        runtime_name = digest(*(part for item in runtime for part in item))
        env_name = environment_hash(config, source)
        # nvidia-smi exists on CPU instances and prints its failure on stdout: names only on success.
        probe = machine.ssh(
            f"""R={root}; B="$R/{app}/source/blobs"; mkdir -p "$B"
[ -f "$R/runtime/{runtime_name}/.complete" ] && echo runtime=1
[ -f "$R/envs/{env_name}/.complete" ] && echo env=1
names=$(nvidia-smi --query-gpu=name --format=csv,noheader 2>/dev/null) && printf '%s\\n' "$names" | sed 's/^/gpu=/'
docker ps -q --filter label=com.docker.compose.project 2>/dev/null | head -1 | sed 's/^/compose=/'
find "$B" -maxdepth 1 -type f -printf 'blob=%f %s\\n'
"""
        ).decode()
        facts = [line.partition("=") for line in probe.splitlines()]
        check_gpu(spec["gpu_request"], info, [v for k, _, v in facts if k == "gpu"])
        if any(k == "compose" for k, _, _ in facts):
            print(
                f"Warning: {machine.name} runs Compose: Skyrun runs on the host, "
                "not in your services.",
                flush=True,
            )
        if ("runtime", "=", "1") not in facts:
            machine.ssh(
                f"""set -e; D={root}/runtime/{runtime_name}; rm -rf "$D"; mkdir -p "$D/skyrun"
tar -x -C "$D/skyrun"; touch "$D/.complete\"""",
                _tar(runtime),
            )
        if ("env", "=", "1") not in facts:
            print(f"Preparing environment {env_name[:12]} (first run for these dependencies)")
            machine.ssh(azure.environment_script(config, source, root, env_name))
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
        if settings["secrets"]:
            # Never in spec, which is copied to run records. The runner reads and deletes this.
            machine.ssh(
                f'set -e; umask 077; D={root}/{app}/secrets; mkdir -p "$D"; cat > "$D/{run_id}"',
                json.dumps(machine.read_secrets()).encode(),
            )
        concurrent = " --concurrent" if settings["concurrent_runs"] else ""
        machine.ssh(
            f'R={root}; PYTHONPATH="$R/runtime/{runtime_name}" exec "$R/envs/{env_name}/bin/python"'
            f' -m skyrun.remote.brev_vm launch "$R" {app} {run_id}{concurrent}',
            json.dumps(spec).encode(),
        )
        attachment = Attachment(machine, root, app, run_id)
        atomic_write(destination / "call.json", _json_bytes({"call_id": attachment.object_id}))
        return self._follow(attachment, spec, destination)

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
            f'[ -d {control} ] || {{ echo "no run {run_id} on this instance" >&2; exit 3; }}\n'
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
            raise FileNotFoundError(f"no committed files for {run_id} on instance {machine.name}")
        if process.returncode:
            raise ProviderError(f"artifact download failed: {error[-800:]}")
        print(f"Downloaded {count} files to {destination}", flush=True)
        self._finish(config)
        return count

    def _finish(self, config):
        machine, policy = self.machine, config["brev"]["stop_after"]
        if policy == "always" or (policy == "if-started" and machine.started):
            try:
                # Wait briefly: the runner that just finished may still hold the lock.
                busy = machine.ssh(f"flock -w 5 {remote_root(config)}/lock true || echo busy")
                if busy.strip():
                    print(f"Instance {machine.name} is in use; not stopping it", flush=True)
                else:
                    print(f"Stopping instance {machine.name}", flush=True)
                    machine.brev("stop", machine.name)
            except ProviderError as error:
                # About one GPU type in five cannot be stopped, and the run already succeeded.
                print(
                    f"Warning: could not stop {machine.name}; IT IS STILL BILLING. "
                    f"Run: brev stop {machine.name}\n{error}",
                    flush=True,
                )
        machine.close()
