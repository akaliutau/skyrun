"""Brev entry points: skyrun.remote.vm plus one-shot secret intake.

Only launch and runner differ from GCP; attach and cancel run skyrun.remote.vm unchanged.
No workload code imports this module, and it needs nothing beyond the standard library.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

from skyrun.paths import validate_run_id
from skyrun.remote import vm


def read_secrets(path):
    """Values arrive from the client in a private file that does not outlive this read."""
    try:
        values = json.loads(path.read_bytes())
    except FileNotFoundError:
        return {}
    path.unlink()
    return values


def runner(root, app, run_id):
    base, _, _ = vm.locations(root, app, run_id)
    os.environ.update(read_secrets(base / "secrets" / run_id))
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
            [*args[:2], "skyrun.remote.brev_vm", *args[3:]], **options
        )
    vm.main(argv)


if __name__ == "__main__":
    main(sys.argv[1:])
