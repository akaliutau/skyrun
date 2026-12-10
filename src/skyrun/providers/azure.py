"""Azure VM implementation driven by the az CLI and plain multiplexed ssh.

The VM, its disk, network, managed identity, and Key Vault belong to the user. Skyrun
starts or deallocates the VM only when configured to. The VM side is skyrun.remote.vm,
wrapped by skyrun.remote.azure_vm.
"""

import json
import os
import re
import subprocess
import tempfile
import time

from skyrun.errors import ConfigError, ProviderError
from skyrun.providers import vm

STOPPED = {"VM deallocated", "VM stopped"}


def check_gpu(request, info, detected):
    """run.gpu is an assertion about the user's VM. Azure reports only a size: trust nvidia-smi."""
    if request is None:
        return
    name, _, count = request.partition(":")
    if not count.isdigit() and count:
        raise ConfigError(f"run.gpu must be TYPE or TYPE:COUNT, got {request!r}")
    wanted = re.compile(rf"\b{re.escape(name.lower().removeprefix('nvidia-'))}\b")
    if sum(bool(wanted.search(gpu.lower())) for gpu in detected) != int(count or 1):
        actual = (
            ", ".join(detected)
            or "no GPUs detected; if this size has GPUs, install the NVIDIA driver"
        )
        raise ConfigError(
            f"run.gpu {request} does not match VM {info['name']} "
            f"({info['hardwareProfile']['vmSize']}: {actual})"
        )


class Machine(vm.Machine):
    section = "azure"

    def __init__(self, config):
        super().__init__(config)
        self.group = self.settings["resource_group"]

    @property
    def identity(self):
        subscription = self.info["id"].split("/")[2]
        return f"azure:{subscription}/{self.group}/{self.name}"

    def az(self, *args):
        argv = [self.settings["az"], *args, "--only-show-errors", "--output", "json"]
        if self.settings["subscription"]:
            argv.append("--subscription=" + self.settings["subscription"])
        try:
            result = subprocess.run(
                argv,
                capture_output=True,
                text=True,
                start_new_session=True,
                env={**os.environ, "AZURE_CORE_NO_COLOR": "1", "AZURE_CORE_COLLECT_TELEMETRY": "0"},
            )
        except FileNotFoundError as error:
            raise ConfigError("Azure CLI not found; install az or set azure.az") from error
        if result.returncode:
            # az can fail with a traceback; the useful message is at the end.
            raise ProviderError(f"az {' '.join(args[:2])} failed: {result.stderr.strip()[-800:]}")
        return json.loads(result.stdout or "null")

    def describe(self):
        self.info = self.az("vm", "show", "-d", "-g", self.group, "-n", self.name)
        return self.info

    def ensure_running(self):
        if self.mode is not None:  # still connected from this run: skip a ~2 s az call
            return self.info
        info = self.describe()
        if info["powerState"] in STOPPED and self.settings["start"] == "if-stopped":
            print(f"Starting VM {self.name} ({self.group})", flush=True)
            self.az("vm", "start", "-g", self.group, "-n", self.name)
            self.started = True
            info = self.describe()
        if info["powerState"] != "VM running":
            raise ProviderError(
                f"VM {self.name} is {info['powerState'] or 'in an unknown state'}; start it, "
                f"e.g. az vm start -g {self.group} -n {self.name}"
            )
        return info

    def connect(self):
        if self.mode is not None:
            return
        address = self.settings["address"]
        ips = self.info[address + "Ips"]
        if not ips:
            other = "private" if address == "public" else "public"
            raise ConfigError(f'VM {self.name} has no {address} IP; try azure.address = "{other}"')
        user = self.settings["user"] or self.info["osProfile"]["adminUsername"]
        # OpenSSH rejects control paths of 108+ bytes; %C alone is 40.
        short = len(tempfile.gettempdir()) <= 50
        self.sockets = tempfile.mkdtemp(prefix="skyrun-ssh-", dir=None if short else "/tmp")
        argv = [
            "ssh",
            *("-o", f"HostKeyAlias=skyrun-azure-{self.info['vmId']}"),
            *("-o", "StrictHostKeyChecking=accept-new"),
            *self._options(),
            f"{user}@{ips.split(',')[0]}",
        ]
        for attempt in range(8):  # sshd comes up ~15 s after a start
            if self._try("ssh", argv):
                return
            if attempt < 7:
                time.sleep(5)
        self.argv = self.mode = None
        raise ProviderError(
            f"cannot reach VM {self.name} over ssh as {user}: {self.error}\n"
            f"Check your key, e.g. az vm user update -g {self.group} -n {self.name} "
            f"-u {user} --ssh-key-value ~/.ssh/id_ed25519.pub"
        )

    def was_preempted(self):
        """Power state is the only signal: the activity log does not record evictions."""
        if self.info.get("priority") != "Spot":
            return False
        try:
            return self.describe()["powerState"] != "VM running"
        except ProviderError as error:
            return "ResourceNotFound" in str(error)  # eviction policy Delete
        except Exception:
            return False


class AzureProvider(vm.VmProvider):
    machine_class = Machine
    remote_module = "skyrun.remote.azure_vm"
    runtime_files = (*vm.RUNTIME_FILES, "remote/azure_vm.py")
    environment_script = staticmethod(vm.ubuntu_environment_script)
    check_gpu = staticmethod(check_gpu)

    def _prepare(self, settings, spec, info):
        grace = min(spec["shutdown_grace_seconds"], settings["preemption_grace_seconds"])
        spot = info.get("priority") == "Spot"
        if settings["provisioning"] == ("standard" if spot else "spot"):
            raise ConfigError(
                f"VM {self.machine.name} is {'Spot' if spot else 'standard'}; "
                f"azure.provisioning requires {settings['provisioning']}"
            )
        if spot:
            policy = info.get("evictionPolicy") or "Deallocate"
            print(
                f"VM {self.machine.name} is Spot (on eviction: {policy}); a checkpoint gets ≤{grace}s",
                flush=True,
            )
            if policy == "Delete":
                print("Warning: eviction deletes the VM and its unsaved artifacts.", flush=True)
        return {**spec, "azure_secrets": settings["secrets"], "preemption_grace_seconds": grace}

    def _stop_machine(self, config):
        machine = self.machine
        if self._in_use(config):
            return
        # deallocate, never stop: a stopped Azure VM still bills compute.
        print(f"Deallocating VM {machine.name}", flush=True)
        machine.az("vm", "deallocate", "-g", machine.group, "-n", machine.name, "--no-wait")
