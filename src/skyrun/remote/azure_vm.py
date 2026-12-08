"""Azure VM entry points: skyrun.remote.vm plus Key Vault secrets and Spot eviction notices.

Only launch and runner differ from GCP; attach and cancel run skyrun.remote.vm unchanged.
No workload code imports this module, and it needs nothing beyond the standard library.
"""

import json
import os
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from skyrun.paths import atomic_write, validate_run_id
from skyrun.remote import vm

IMDS = os.environ.get("SKYRUN_AZURE_IMDS", "http://169.254.169.254")  # overridden by tests
VAULT = os.environ.get("SKYRUN_AZURE_VAULT", "https://{}.vault.azure.net")
METADATA = {"Metadata": "true"}
EVICTIONS = {"Preempt", "Terminate"}


def _get(url, headers):
    # Generous timeout: the first Scheduled Events call on a VM takes ~55 s.
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=180) as r:
        return json.loads(r.read())


def read_secrets(references):
    """Key Vault through the VM's managed identity; values never leave the VM."""
    if not references:
        return {}
    token = _get(
        f"{IMDS}/metadata/identity/oauth2/token?api-version=2018-02-01"
        "&resource=https://vault.azure.net",
        METADATA,
    )["access_token"]
    values = {}
    for name, reference in references.items():
        vault, _, secret = reference.partition("/")
        url = f"{VAULT.format(vault)}/secrets/{secret}?api-version=7.4"
        try:
            values[name] = _get(url, {"Authorization": "Bearer " + token})["value"]
        except urllib.error.HTTPError as error:
            hint = "; grant the VM identity Key Vault Secrets User (roles take minutes)"
            raise RuntimeError(
                f"cannot read secret {name}: HTTP {error.code} {error.reason}"
                + (hint if error.code == 403 else "")
            ) from None
    return values


def _pending(*args):
    """SIGTERM before vm.runner installs its handler: ignore rather than die."""


def watch_evictions():
    """Scheduled Events give ~14 s notice, so act on the event at once, not at NotBefore.

    vm.runner treats SIGTERM as preemption: SIGINT to the workload, kill after the grace.
    """
    try:
        name = _get(f"{IMDS}/metadata/instance/compute?api-version=2021-02-01", METADATA)["name"]
        url = f"{IMDS}/metadata/scheduledevents?api-version=2020-07-01"
        first = True
        while True:
            events = _get(url, METADATA)["Events"]
            if first:
                print("Spot eviction notices active", flush=True)
                first = False
            if any(e["EventType"] in EVICTIONS and name in e["Resources"] for e in events):
                while signal.getsignal(signal.SIGTERM) is _pending:
                    time.sleep(0.05)
                os.kill(os.getpid(), signal.SIGTERM)
                return
            time.sleep(1)
    except (OSError, ValueError, KeyError):
        return  # not on Azure, or IMDS unavailable: like GCP's watcher, stay silent


def runner(root, app, run_id):
    _, control, artifacts = vm.locations(root, app, run_id)
    spec = json.loads((control / "spec.json").read_text())
    try:
        os.environ.update(read_secrets(spec.get("azure_secrets", {})))
    except Exception as error:
        result = {
            **spec,
            "status": "failed",
            "returncode": 1,
            "started": False,
            "forced": False,
            "elapsed_seconds": 0,
            "error": f"{type(error).__name__}: {error}",
        }
        atomic_write(artifacts / "_runner" / "result.json", vm._json_bytes(result))
        atomic_write(control / "result.json", vm._json_bytes(result))
        return
    signal.signal(signal.SIGTERM, _pending)
    threading.Thread(target=watch_evictions, daemon=True).start()
    vm.runner(root, app, run_id)


def main(argv):
    verb, root, app, run_id, *_ = argv
    if verb == "runner":
        runner(Path(root).resolve(), app, validate_run_id(run_id))
        return
    if verb == "launch":
        # A one-shot process: route the detached runner that vm.launch starts to this module.
        popen = subprocess.Popen
        subprocess.Popen = lambda args, **options: popen(
            [*args[:2], "skyrun.remote.azure_vm", *args[3:]], **options
        )
    vm.main(argv)


if __name__ == "__main__":
    main(sys.argv[1:])
