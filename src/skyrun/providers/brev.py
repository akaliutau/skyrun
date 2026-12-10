"""NVIDIA Brev implementation driven by the brev CLI and plain multiplexed ssh.

The instance, its disk, and its secrets belong to the user: Skyrun never creates or
deletes them. It starts or stops the instance only when configured to. The instance side
is skyrun.remote.vm, wrapped by skyrun.remote.brev_vm, and the instance's disk is the
cache that Modal keeps in Volumes.
"""

import json
import re
import subprocess
import tempfile
import time
from pathlib import Path

from skyrun.errors import ConfigError, ProviderError
from skyrun.providers import vm

# All normal during boot and restart; RUNNING can precede the end of the build.
BOOTING = {"DEPLOYING", "RUNNING", "STARTING", "STOPPING", "UNHEALTHY"}
READY_TIMEOUT_SECONDS = 1200  # a new T4 took up to 553 s; above run.startup_timeout_seconds
POLL_SECONDS = 5
SSH_ATTEMPTS = 24  # sshd came up 40+ s after the shell reported READY
BREV_ATTEMPTS = 4
BREV_RETRY_SECONDS = 3


def check_gpu(request, info, detected):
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


class Machine(vm.Machine):
    section = "brev"

    @property
    def identity(self):
        return f"brev:{self.settings['org'] or 'active-org'}/{self.name}"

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


class BrevProvider(vm.VmProvider):
    machine_class = Machine
    remote_module = "skyrun.remote.brev_vm"
    runtime_files = (*vm.RUNTIME_FILES, "remote/brev_vm.py")
    noun = "instance"
    environment_label = "environment"
    extra_probe = (
        "docker ps -q --filter label=com.docker.compose.project 2>/dev/null"
        " | head -1 | sed 's/^/compose=/'\n"
    )
    environment_script = staticmethod(vm.ubuntu_environment_script)
    check_gpu = staticmethod(check_gpu)

    def _check_host(self, spec, info, facts):
        super()._check_host(spec, info, facts)
        if any(k == "compose" for k, _, _ in facts):
            print(
                f"Warning: {self.machine.name} runs Compose: Skyrun runs on the host, "
                "not in your services.",
                flush=True,
            )

    def _deliver_secrets(self, config, run_id):
        if config["brev"]["secrets"]:
            # Never in spec, which is copied to run records. The runner reads and deletes this.
            directory = f"{self._root(config)}/{config['run']['app_name']}/secrets"
            self.machine.ssh(
                f'set -e; umask 077; D={directory}; mkdir -p "$D"; cat > "$D/{run_id}"',
                json.dumps(self.machine.read_secrets()).encode(),
            )

    def _stop_machine(self, config):
        machine = self.machine
        try:
            # Wait briefly: the runner that just finished may still hold the lock.
            busy = machine.ssh(f"flock -w 5 {self._root(config)}/lock true || echo busy")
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
