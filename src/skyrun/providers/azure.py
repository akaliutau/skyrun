"""Azure VM implementation driven by the az CLI and plain multiplexed ssh.

The VM, its disk, network, managed identity, and Key Vault belong to the user. Skyrun
starts or deallocates the VM only when configured to. Everything on the VM is shared
with the GCP provider (skyrun.remote.vm, wrapped by skyrun.remote.azure_vm).
"""

import json
import os
import re
import subprocess
import tempfile
import time
from pathlib import Path

from skyrun.errors import ConfigError, ProviderError
from skyrun.paths import atomic_write, validate_run_id
from skyrun.providers import gcp
from skyrun.providers.gcp import _json_bytes, _tar, digest, environment_hash, extract_artifacts

RUNTIME_FILES = (*gcp.RUNTIME_FILES, "remote/azure_vm.py")
STOPPED = {"VM deallocated", "VM stopped"}
# Ubuntu images run unattended-upgrades, which can hold the dpkg lock for minutes after boot.
APT_WAIT = """i=0; while sudo -n fuser /var/lib/dpkg/lock-frontend >/dev/null 2>&1; do
  [ $i -ge 150 ] && { echo "apt is locked by another process (unattended-upgrades?)" >&2; exit 1; }
  [ $i -eq 0 ] && echo "Waiting for apt (unattended-upgrades)..." >&2; i=$((i+1)); sleep 2; done
"""


def runtime_files():
    package = Path(__file__).resolve().parents[1]
    return [(name, (package / name).read_bytes()) for name in RUNTIME_FILES]


def remote_root(config):
    root = config["azure"]["remote_root"]
    return '"$HOME"' + root[1:] if root.startswith("~") else root


def environment_script(config, source, root, name):
    script = gcp.environment_script(config, source, root, name)
    return APT_WAIT + script if config["image"]["apt_packages"] else script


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


class Machine(gcp.Machine):
    """One user-owned VM: az for control; the GCP machine's multiplexed ssh for the rest."""

    def __init__(self, config):
        self.settings = config["azure"]
        self.name, self.group = self.settings["instance"], self.settings["resource_group"]
        self.project = self.zone = self.info = None  # project and zone are read by Attachment
        self.started = False
        self.argv = self.mode = self.sockets = None
        self.error = ""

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
        self.project = self.info["id"].split("/")[2]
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


class Attachment(gcp.Attachment):
    def __init__(self, machine, root, app, run_id, offset=0):
        super().__init__(machine, root, app, run_id, offset)
        self.object_id = f"azure:{machine.project}/{machine.group}/{machine.name}/{run_id}"


class AzureProvider(gcp.GcpProvider):
    """The GCP flow (run, follow, reattach) with Azure control, settings, and remote module."""

    section = "azure"

    def _machine(self, config):
        if self.machine is None:
            self.machine = Machine(config)
        return self.machine

    def _run(self, config, source, spec, destination):
        settings, app, run_id = config["azure"], config["run"]["app_name"], spec["run_id"]
        machine, info = self._connected(config)
        root = remote_root(config)
        grace = min(spec["shutdown_grace_seconds"], settings["preemption_grace_seconds"])
        spot = info.get("priority") == "Spot"
        if settings["provisioning"] == ("standard" if spot else "spot"):
            raise ConfigError(
                f"VM {machine.name} is {'Spot' if spot else 'standard'}; "
                f"azure.provisioning requires {settings['provisioning']}"
            )
        if spot:
            policy = info.get("evictionPolicy") or "Deallocate"
            print(
                f"VM {machine.name} is Spot (on eviction: {policy}); a checkpoint gets ≤{grace}s",
                flush=True,
            )
            if policy == "Delete":
                print("Warning: eviction deletes the VM and its unsaved artifacts.", flush=True)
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
            "azure_secrets": settings["secrets"],
            "preemption_grace_seconds": grace,
        }
        concurrent = " --concurrent" if settings["concurrent_runs"] else ""
        machine.ssh(
            f'R={root}; PYTHONPATH="$R/runtime/{runtime_name}" exec "$R/envs/{env_name}/bin/python"'
            f' -m skyrun.remote.azure_vm launch "$R" {app} {run_id}{concurrent}',
            json.dumps(remote_spec).encode(),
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
        machine, policy = self.machine, config["azure"]["stop_after"]
        if policy == "always" or (policy == "if-started" and machine.started):
            # deallocate, never stop: a stopped Azure VM still bills compute.
            print(f"Deallocating VM {machine.name}", flush=True)
            machine.az("vm", "deallocate", "-g", machine.group, "-n", machine.name, "--no-wait")
        machine.close()
