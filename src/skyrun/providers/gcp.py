"""Compute Engine VM implementation driven by the gcloud CLI and the ssh it resolves.

The VM, its GPUs, disk, network access, and Secret Manager secrets belong to the user.
Skyrun starts or stops the VM only when configured to, and otherwise keeps all of its
state under the remote root on the VM disk (see skyrun.remote.vm).
"""

import json
import os
import shlex
import subprocess
import tempfile
import time

from skyrun.errors import ConfigError, ProviderError
from skyrun.providers import vm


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


class Machine(vm.Machine):
    section = "gcp"

    def __init__(self, config):
        super().__init__(config)
        self.project = self.settings["project"]
        if not self.project:
            self.project = self._config_value("project")
        self.zone = self.settings["zone"] or self._config_value("compute/zone")

    @property
    def identity(self):
        return f"gcp:{self.project}/{self.zone}/{self.name}"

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

    def _command(self, script):
        if self.mode == "gcloud":
            command = "sh -c " + shlex.quote(script)
            return [*self.argv, "--command", command, "--", *self._options()]
        return super()._command(script)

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


class GcpProvider(vm.VmProvider):
    machine_class = Machine
    check_gpu = staticmethod(check_gpu)

    def _prepare(self, settings, spec, info):
        grace = min(spec["shutdown_grace_seconds"], settings["preemption_grace_seconds"])
        scheduling = info.get("scheduling", {})
        spot = scheduling.get("provisioningModel") == "SPOT" or scheduling.get("preemptible")
        if settings["provisioning"] == ("standard" if spot else "spot"):
            raise ConfigError(
                f"VM {self.machine.name} is {'Spot' if spot else 'standard'}; "
                f"gcp.provisioning requires {settings['provisioning']}"
            )
        if spot:
            action = scheduling.get("instanceTerminationAction", "STOP")
            print(
                f"VM {self.machine.name} is Spot (on preemption: {action}); a checkpoint gets ≤{grace}s",
                flush=True,
            )
            if action == "DELETE":
                print("Warning: preemption deletes the VM and its unsaved artifacts.", flush=True)
        return {**spec, "gcp_secrets": settings["secrets"], "preemption_grace_seconds": grace}

    def _stop_machine(self, config):
        machine = self.machine
        if self._in_use(config):
            return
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
