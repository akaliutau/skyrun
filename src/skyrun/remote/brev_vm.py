"""Brev entry points: skyrun.remote.vm plus one-shot secret intake.

attach and cancel run skyrun.remote.vm unchanged.
"""

import json
import os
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
    try:
        vm.main(argv, module="skyrun.remote.brev_vm")
    except BaseException:
        if verb == "launch":  # e.g. VM busy: no runner will read and delete the secrets
            (Path(root) / app / "secrets" / validate_run_id(run_id)).unlink(missing_ok=True)
        raise


if __name__ == "__main__":
    main(sys.argv[1:])
