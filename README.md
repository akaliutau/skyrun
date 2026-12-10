<div align="center">

<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 800 260" width="100%" role="img" aria-label="SKYRUN">
  <defs>
    <linearGradient id="bg" x1="0" y1="0" x2="1" y2="1">
      <stop offset="0%" stop-color="#070D1D"/>
      <stop offset="100%" stop-color="#13254C"/>
    </linearGradient>
    <linearGradient id="arc" x1="0" y1="1" x2="1" y2="0">
      <stop offset="0%" stop-color="#38BDF8" stop-opacity=".15"/>
      <stop offset="100%" stop-color="#E0F2FE"/>
    </linearGradient>
    <clipPath id="clip">
      <rect width="800" height="260" rx="14"/>
    </clipPath>
  </defs>

  <g clip-path="url(#clip)">
    <rect width="800" height="260" fill="url(#bg)"/>

    <g fill="#E0F2FE" opacity=".6">
      <circle cx="115" cy="54" r="1.5"/>
      <circle cx="385" cy="42" r="1.8"/>
      <circle cx="715" cy="112" r="1.5"/>
    </g>

    <path d="M0 225c28-36 80-38 115-12 32-34 90-32 120 4 36-20 82-8 105 25v18H0Z" fill="#1E3A6E" opacity=".75"/>
    <path d="M515 260c22-24 56-28 84-12 28-28 78-28 106-2 30-18 70-12 95 14Z" fill="#2B5294" opacity=".85"/>

    <path d="M88 228Q185 88 730 62 245 106 122 234Z" fill="url(#arc)"/>

    <g transform="translate(215 105) rotate(42)">
      <polygon points="-9,42 0,88 9,42" fill="#38BDF8"/>
      <polygon points="-11,14 -26,40 -10,36" fill="#38BDF8"/>
      <polygon points="11,14 26,40 10,36" fill="#0284C7"/>
      <path d="M0-48c11 20 12 54 10 88h-20c-2-34-1-68 10-88Z" fill="#FFF"/>
      <path d="M0-48c6 10 8 20 9 28H-9c1-8 3-18 9-28Z" fill="#38BDF8"/>
      <circle cy="-4" r="4.5" fill="#0B132B"/>
    </g>

    <g transform="translate(335 148)" fill="#FFF">
      <path d="M0-32h44v10H11v11h33v27H0V6h33v-9H0Z"/>
      <path d="M58-32h11v21l24-21h14L79-7l29 23H94L69-4v20H58Z"/>
      <path d="M116-32h13l17 22 17-22h13l-24 31v17h-12V-1Z"/>
      <path d="M188-32h44v28h-33v20h-11Zm11 10v8h22v-8Z"/>
      <path d="M206-4l34 20h-16l-25-15Z"/>
      <polygon points="178,-9 248,-9 240,-4 178,-4" fill="#38BDF8"/>
      <path d="M254-32h11v38h26v-38h11v48h-48Z"/>
      <path d="M318-32h11l30 34v-34h11v48h-11l-30-34v34h-11Z"/>
    </g>
  </g>
</svg>

#Skyrun
**Run your projects on cloud compute.**
</div>

[![CI](https://github.com/akaliutau/skyrun/actions/workflows/ci.yml/badge.svg)](https://github.com/akaliutau/skyrun/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/python-3.11%2B-blue)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](https://github.com/akaliutau/skyrun/blob/main/LICENSE)

Skyrun allows to smoothly execute your project on Modal, Google Cloud, Azure, or NVIDIA Brev CPU
and GPU compute, streams live terminal output, and downloads saved files. Optional
bidirectional sync brings selected changes back into your working project. 
Your scripts need no cloud SDK imports or runner decorators.

The package exposes a CLI and Python API, with a provider interface for future
backends. 

NOTE: this is the community version. It supports Modal (since 0.1.0), Google
Cloud Compute Engine VMs (`provider = "gcp"`, see the
[GCP guide](https://github.com/akaliutau/skyrun/blob/main/docs/gcp.md)), and, as a
preview of the Enterprise version, Azure VMs (`provider = "azure"`, see the
[Azure guide](https://github.com/akaliutau/skyrun/blob/main/docs/azure.md)),
and NVIDIA Brev instances (`provider = "brev"`, see the
[Brev guide](https://github.com/akaliutau/skyrun/blob/main/docs/brev.md)).
The Enterprise version supports all neoclouds, AWS, full Azure, further Google
Cloud services, and custom infrastructure.

[Quick start](https://github.com/akaliutau/skyrun/blob/main/docs/quickstart.md) · [Examples](https://github.com/akaliutau/skyrun/blob/main/docs/examples.md) ·
[Configuration](https://github.com/akaliutau/skyrun/blob/main/docs/configuration.md) · [File sync](https://github.com/akaliutau/skyrun/blob/main/docs/synchronization.md) ·
[Python API & architecture](https://github.com/akaliutau/skyrun/blob/main/docs/architecture.md) · [Publishing](https://github.com/akaliutau/skyrun/blob/main/docs/publishing.md)

## Why Skyrun

- **Run anywhere philosophy.** Run the same scripts locally or remotely using ordinary
  argv commands, sibling imports, and filesystem paths.
- **Flexible sourcing.** Only the chosen project folder is scanned; 
  `.modalignore` controls eligible files, just like `.gitignore`
- **Lazy and efficient file transfers.** Immutable source files are reused by content hash.
  Artifact downloads stream to disk with atomic file replacement.
- **Remote [machine] is here experience.** Live PTY output supports normal tqdm progress bars,
  carriage returns, Unicode, and cursor movement. Full logs remain available.
- **Graceful stops.** Ctrl-C signals the workload process group, allows checkpoint
  cleanup, then commits and retrieves saved files. Repeated requests escalate.
- **Selective round trips.** Explicitly chosen files or directories return to the
  working project with integrity checks and conflict detection.
- **Extensible infrastructure - run anywhere.** Provider SDKs stay behind adapters. Core config,
  snapshots, examples, and dry runs work without cloud authentication.

## Installation I

```bash
pip install 'skyrun[modal]'
```

## Installation II (from source code)

Use Python 3.11+ and an authenticated Modal account. From this repository:

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[modal]'
python -m modal setup  # only if this environment is not already authenticated
```

```bash
conda create -n skyrun python=3.12 -y
conda activate skyrun
pip install -e '.[modal]'
python -m modal setup  # only if this environment is not already authenticated
```

Generating a sample config, so one can update it for your case:

```bash
skyrun init /tmp/skyrun-hello --example hello
cd /tmp/skyrun-hello
skyrun --dry-run
skyrun run
```

## Modal compatibility

| Skyrun | Modal SDK | Status |
| --- | --- | --- |
| 0.2.1 | 1.3.1–1.3.5, 1.4.3, 1.5.5, 1.6.3 | Offline regression suite checked against each listed SDK version |
| 0.1.9 | 1.3.1–1.3.5, 1.4.3, 1.5.5, 1.6.3 | Offline regression suite checked against each listed SDK version |
| 0.1.6–0.1.8 | 1.3.1–1.3.5 | Declared dependency range excludes Modal 1.4+ |
| 0.1.3–0.1.5 | 1.3.1 | Known working baseline; pin Modal when using these releases |

Starting with Skyrun 0.1.9, the Modal extra supports `modal>=1.3.1,<1.7`.
We recommend Modal 1.6.3 and the latest Skyrun.
The adapter handles both the legacy `show_progress` argument and newer SDKs where
`enable_output()` no longer yields an output manager. Modal's progress display
stays quiet while Skyrun preserves live raw workload output, terminal progress
bars, Ctrl-C handling, and artifact downloads. The checks above use real SDK
image/function definitions and output management with cloud operations replaced;
live deployment and GPU behavior require separate validation. See the
[release notes](CHANGELOG.md) for details.

For Skyrun 0.1.3–0.1.5, pin the SDK in the same Python environment:

```bash
python -m pip install 'modal==1.3.1'
```

## Google Cloud VMs

`provider = "gcp"` runs the same commands on a Compute Engine VM you own, driven
by the `gcloud` CLI and ssh. On a VM, runs survive client disconnects:
`skyrun attach RUN_ID` reconnects, and `skyrun stop RUN_ID` stops a run from any
terminal. Environments, source blobs, and caches stay warm on the VM disk. GPU
type, Spot, and secrets are configured on the VM by you. See the
[GCP guide](https://github.com/akaliutau/skyrun/blob/main/docs/gcp.md).

```bash
pip install 'skyrun[gcp]'   # no extra Python dependencies; needs gcloud on PATH
```

## Azure VMs (preview)

`provider = "azure"` runs the same commands on an Azure VM you own, driven by the
`az` CLI and plain ssh, with the same detach, attach, and stop behavior as GCP.
Secrets come from Key Vault through the VM's managed identity, and Spot evictions
become a short graceful stop. See the
[Azure guide](https://github.com/akaliutau/skyrun/blob/main/docs/azure.md).

```bash
pip install 'skyrun[azure]'   # no extra Python dependencies; needs az on PATH
```

## NVIDIA Brev

`provider = "brev"` runs the same commands on a Brev instance you create with the
`brev` CLI, driven by plain ssh, with the same detach, attach, and stop behavior as
GCP. Keep reusing one instance: its disk caches environments, source, and models,
so a stopped instance restarts in about a minute and needs no rebuild. See the
[Brev guide](https://github.com/akaliutau/skyrun/blob/main/docs/brev.md).

```bash
pip install 'skyrun[brev]'   # no extra Python dependencies; needs brev on PATH
```

## Quick start

The hello example uses CPU and the Python standard library. Expect
`Hello from skyrun`, exit `0`, and `runs/<run-id>/outputs/hello.json`. Actual runs
allocate resources in your Modal account; initialization and dry runs are offline.

For an existing project, run `skyrun init` in its folder, configure its remote
requirements, inspect uploads, and invoke its normal command:

```bash
skyrun run --gpu T4 --timeout 1800 -- python train.py --epochs 5
# Select a folder explicitly using configuration stored elsewhere:
skyrun run --config /path/to/skyrun.toml --project-dir /path/to/project -- python train.py
```

Arguments after `--` go directly to the subprocess. The command's working directory
is the uploaded project root. The [complete quick start](https://github.com/akaliutau/skyrun/blob/main/docs/quickstart.md)
explains installation, dependencies, saved files, and recovery.

## Examples included with every installation

| Example | Create a runnable project | Default compute | What it shows |
| --- | --- | --- | --- |
| Hello | `skyrun init hello --example hello` | CPU | Minimal command, live logs, saved JSON |
| Training | `skyrun init training --example training` | T4 | PyTorch, tqdm, Ctrl-C checkpoint save |
| Inference | `skyrun init inference --example inference` | T4 | Hardware report, pinned Qwen model, model cache |

Then enter the created directory and run `skyrun --dry-run` followed by
`skyrun run`. Examples include their configuration, ignore file, and any required
remote dependencies. They are package resources, so users of a wheel get the same
samples as repository users. See [commands and expected outputs](https://github.com/akaliutau/skyrun/blob/main/docs/examples.md).

## Configuration

Use `skyrun.toml` or `[tool.skyrun]` in `pyproject.toml`. Runtime resources belong
under `[run]`; provider settings belong under `[modal]`. A typical configuration is:

```toml
provider = "modal"

[run]
app_name = "my-project"
gpu = "T4"
timeout_seconds = 1800
shutdown_grace_seconds = 60

[image]
python_version = "3.11"
requirements = "requirements-gpu.txt"
apt_packages = ["git"]

[sync]
project_dir = "src"
output_dirs = ["outputs", "checkpoints"]
local_dir = "runs"

[workload]
command = ["python", "train.py"]
terminal = true
```

Relative paths are based on the configuration directory; output paths and ignore
rules are based on the project folder. Unspecified Volume names derive from the
application name. Local environments and credentials are not copied. Configure
workload variables in `[environment]` and private values through named Modal
Secrets. See the [configuration reference](https://github.com/akaliutau/skyrun/blob/main/docs/configuration.md).

## Optional bidirectional sync

Output directories always download into the run directory. To bring selected
files back into your original working project, add an explicit selection:

```toml
[sync]
project_dir = "src"
output_dirs = ["outputs", "checkpoints"]
bidirectional = ["settings.json", "data/processed"]
```

Selected files upload at launch. New and modified selected files return after
execution, including handled failures and stops. Local changes made during the
run cause a conflict: local files stay intact and remote versions remain under
`runs/<run-id>/_sync/files/`. Use `--no-sync` to defer application or recover with
an explicit conflict policy:

```bash
skyrun download RUN_ID --sync --sync-conflict local
skyrun download RUN_ID --sync --sync-conflict remote
```

Sync runs at launch/completion boundaries. Deletions are reported, never propagated
automatically. Selections are literal paths, obey `.modalignore`, and must not
overlap output directories. See [sync rules and resumable checkpoints](https://github.com/akaliutau/skyrun/blob/main/docs/synchronization.md).

## Logs, interruption, and recovery

Each invocation creates `runs/<run-id>/` with the submitted manifest, execution
status, complete `_runner/console.log`, and configured output files. Model caches
persist on a separate Volume. Source blobs use their own content-addressed Volume.

Press Ctrl-C once to request SIGINT and allow workload cleanup. A second press
forces the workload to stop while the wrapper retrieves saved files. A third is
an emergency cancellation. Your code must save its own checkpoint, for example
from `finally`; the runner cannot serialize an arbitrary model automatically.

Normal exits preserve the command's exit code. Cancellation returns `130` and
timeout returns `124`. A timeout includes the configured cleanup allowance.
Recover committed files without allocating a GPU:

```bash
skyrun download RUN_ID
skyrun download RUN_ID --output-dir /tmp/recovered
```

The client is synchronous. Losing its connection is not a graceful stop request;
a hard kill or preemption may leave only previously committed files. The output
stream supports terminal output and progress bars; it does not forward interactive
stdin. See [operations and exit codes](https://github.com/akaliutau/skyrun/blob/main/docs/configuration.md).

## Architecture

```
                              LOCAL MACHINE                                              MODAL CONTAINER
 ┌──────────────────────────────────────────────────────────────────┐        ┌────────────────────────────────────────┐
 │  CLI / SDK Entrypoint ($ skyrun --gpu A100 -- python train.py)   │        │   Remote Runner Engine                 │
 │  ─────────────────────────────────────────────────────────────   │        │   ───────────────────────────────────  │
 │  1. Parse Config (`pyproject.toml` or `skyrun.toml`)             │        │   1. Mount Artifact Volume             │
 │  2. Scan & Hash Source                                           │        │   2. Extract Source Bundle             │
 │  3. Pack In-Memory Zip/Tar Archive                               │        │   3. Set Up Process Group + PTY        │
 │  4. Invoke Remote Modal App                                      │ ────>  │   4. Execute Subprocess (eg.`train.py`)│
 │                                                                  │        │   5. Catch Signals / Harvest Artifacts │
 │  5. Stream Live Logs / Terminal Output (PTY)                     │ <────  │   6. Save to `/artifacts/<run_id>/`    │
 │  6. Download Artifacts to `runs/<run_id>/`                       │        │                                        │
 └──────────────────────────────────────────────────────────────────┘        └────────────────────────────────────────┘

```


## Python API

```python
from skyrun import download, run

result = run("skyrun.toml", gpu="L4", command=["python", "train.py"])
print(result.run_id, result.status, result.returncode, result.directory)
download(result.run_id, "skyrun.toml", output_dir="/tmp/recovered")
```

The provider contract supports third-party adapters through the `skyrun.providers`
entry-point group. See [architecture and extension points](https://github.com/akaliutau/skyrun/blob/main/docs/architecture.md).

## Development and releases

```bash
python -m pip install -e '.[modal,dev]'
python -m pytest
python -m ruff check .
python -m ruff format --check .
python -m build
python -m twine check --strict dist/*
python tools/check_dist.py
```


Offline tests exercise real subprocess lifecycle behavior, source policy,
transport interruption, recovery, and sync conflicts. Live Modal tests require
explicit opt-in. Read [validation](https://github.com/akaliutau/skyrun/blob/main/docs/validation.md) for the test boundaries and
GPU release checks.

The [publishing guide](https://github.com/akaliutau/skyrun/blob/main/docs/publishing.md) covers namespace ownership, building
and checking distributions, clean-wheel example validation, TestPyPI rehearsal,
Trusted Publishing, manual uploads, release tags, and post-release verification.
The repository includes CI and separate TestPyPI/PyPI publish jobs.

Contributions follow [CONTRIBUTING.md](https://github.com/akaliutau/skyrun/blob/main/CONTRIBUTING.md) and the
[code of conduct](https://github.com/akaliutau/skyrun/blob/main/CODE_OF_CONDUCT.md). See [AUTHORS.md](https://github.com/akaliutau/skyrun/blob/main/AUTHORS.md),
[security reporting](https://github.com/akaliutau/skyrun/blob/main/SECURITY.md), and the [changelog](https://github.com/akaliutau/skyrun/blob/main/CHANGELOG.md).
Skyrun is licensed under [MIT](https://github.com/akaliutau/skyrun/blob/main/LICENSE).
