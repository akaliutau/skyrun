# Changelog

Skyrun uses semantic versions; the provider extension contract may evolve between minor releases before 1.0.

## Modal SDK compatibility

| Skyrun | Modal SDK | Status |
| --- | --- | --- |
| 0.2.1 | 1.3.1–1.3.5, 1.4.3, 1.5.5, 1.6.3 | Offline regression suite checked against each listed SDK version |
| 0.2.0 | 1.3.1–1.6.x | Declared dependency range |
| 0.1.9 | 1.3.1–1.3.5, 1.4.3, 1.5.5, 1.6.3 | Offline regression suite checked against each listed SDK version |
| 0.1.6–0.1.8 | 1.3.1–1.3.5 | Declared dependency range excludes Modal 1.4+ |
| 0.1.3–0.1.5 | 1.3.1 | Known working baseline; pin Modal when using these releases |

Starting with Skyrun 0.1.9, the Modal extra supports `modal>=1.3.1,<1.7`.
Skyrun 0.1.3–0.1.5 fails with Modal 1.3.3–1.3.5 because those SDKs removed
`enable_output(show_progress=...)`.
For those Skyrun releases, `python -m pip install 'modal==1.3.1'` is the workaround.
The compatibility checks use the installed SDK without cloud credentials or
compute; they do not establish live deployment or GPU validation for every pair.

## Fixes

### Changed

- GCP, Azure, and Brev share an abstract base, `skyrun.providers.vm`, instead of
  Azure and Brev subclassing the GCP provider. Commands and configuration are unchanged.
- The example configurations, which `skyrun init` copies, no longer name Volumes. They
  derive from `run.app_name`, so projects with different names do not share storage.
- The 24-hour run limit applies only to Modal. On VMs, `timeout_seconds` can be longer.

### Fixed

- GCP and Azure: `stop_after` no longer stops a VM while another run holds it.
- GCP: a failing `nvidia-smi` no longer passes the GPU driver check.
- Brev: a refused launch ("VM busy") no longer leaves the run's secrets on the instance.
- VMs: downloading an unknown run ID reports that it has no files, not `empty file`.
- `[modal]` is checked only when `provider = "modal"`, as documented.

## 0.2.1 (2026-12-10) — NVIDIA Brev provider

### Added

- `provider = "brev"`: run on a user-owned NVIDIA Brev instance through the `brev`
  CLI and multiplexed ssh. Commands, live output, Ctrl-C, detach/attach/stop,
  downloads, sync, and environments behave as on GCP. The instance's disk is the
  cache: environments, source blobs, and model caches survive `stop_after` restarts.
  Secrets come from `brev secrets`, read on the client and delivered for one run.
  Skyrun never creates or deletes instances.

## 0.2.0 (2026-12-08) — Azure VM provider (preview)

### Added

- `provider = "azure"`: run on a user-owned Azure VM through `az` and multiplexed
  ssh, as a preview of the Enterprise version. Commands, live output, Ctrl-C,
  detach/attach/stop, downloads, sync, and VM environments behave as on GCP.
  `stop_after` deallocates the VM. Secrets come from Key Vault through the VM's
  managed identity. Spot eviction notices (Scheduled Events) trigger a short
  graceful stop; `[azure].preemption_grace_seconds` defaults to 10 (max 12).
- `run.gpu = ""` (and `--gpu ""`) means no GPU for every provider; `cpu` and
  `none` still work.

### Unchanged

- Modal and GCP code, configuration, and behavior. The `[azure]` table is
  validated only when `provider = "azure"`.

## 0.2.0 (2026-12-08) — Google Cloud VM provider

### Added

- `provider = "gcp"`: run on a user-owned Compute Engine VM through `gcloud` and
  multiplexed ssh. Frozen source, live PTY output, three-level Ctrl-C, downloads,
  and bidirectional sync behave as on Modal. Dependencies become a cached `uv`
  environment on the VM; source blobs and model caches stay on its disk.
- Detached runs on VMs: a lost client no longer ends the run.
  `skyrun attach RUN_ID` reconnects and finishes the run locally (download and
  sync), and `skyrun stop RUN_ID [--force]` stops it from any terminal. The same
  operations are in the Python API as `attach()` and `stop()` in `skyrun.runner`.
  Other providers report them as unsupported.
- Spot VMs: preemption notices become a short graceful stop with status
  `preempted`; `[gcp].provisioning` can require Spot or standard VMs.
- `ProviderError` for provider and transport failures with recovery guidance.
- VM environments are built with a pinned uv (0.13.8, part of the environment
  hash). If `gcloud compute ssh --dry-run` output is unusable, Skyrun falls back
  to `gcloud compute ssh` for every command.

### Unchanged

- Modal configuration, behavior, and dry-run specs. The `[gcp]` table is validated
  only when `provider = "gcp"`.

## 0.1.9 (2026-11-11)

### Fixed

- Quiet SDK output on Modal 1.6.3, whose `enable_output()` context no longer yields
  an output manager. Skyrun now uses the public `modal.output.OutputManager.get()`
  accessor inside the context, keeping Modal's progress display quiet while
  preserving raw workload output and terminal progress bars.
- Expanded the Modal extra from `>=1.3.1,<1.4` to `>=1.3.1,<1.7`, allowing Modal
  1.6.3 while retaining the legacy output API path for older SDKs.

### Added

- Offline checks using real SDK image, Volume, Secret, and Function definitions
  for CPU and T4 configurations, with cloud operations replaced. Coverage retains
  raw streaming, interruption cleanup, output-manager restoration, and recovery.
- CI checks for Modal 1.6.3 and the latest 1.6 SDK, plus representative 1.4 and 1.5
  SDKs and the existing 1.3.1–1.3.5 compatibility checks.

## 0.1.6 (2026-11-11)

### Fixed

- Restored compatibility with Modal 1.3.3–1.3.5 using the public
  `OutputManager.set_quiet_mode(True)` API, while retaining
  `enable_output(show_progress=False)` for SDKs that accept it. Modal's progress
  display remains quiet; raw workload logs, terminal progress bars, Ctrl-C
  handling, and artifact downloads retain their existing behavior.
- Concurrent sync clients now hold a local project lock across conflict checks,
  file replacement, permissions, and reporting, preventing silent overwrites.
- Source snapshots use the same lock so they cannot copy a partially applied
  sync. Cloud execution and artifact downloads remain parallel.
- Windows lock metadata is excluded from source uploads and sync selections.
- Added independent-process regressions for concurrent writers, snapshot/sync
  coordination, lock release after exceptions or process termination, and
  independence between projects.

### Added

- Regression coverage using the real Modal output context and Skyrun's raw
  streaming path, including carriage returns, ANSI escapes, and split Unicode.
- CI compatibility checks for Modal 1.3.1–1.3.4 on Python 3.12, alongside the
  latest allowed Modal 1.3 SDK on Python 3.11–3.14.
- Modal compatibility tables in the README and these release notes.

## 0.1.0 (2026-11-08)

### Added

- Installable `skyrun` package, console entry point, `python -m skyrun`, and Python API.
- Provider-neutral execution/download interface and third-party entry points.
- Dedicated TOML and `[tool.skyrun]` configuration with local validation.
- Project `.modalignore`, packaged baseline rules, bounded immutable snapshots,
  executable mode preservation, and content-addressed source caching on Modal.
- Optional run-boundary bidirectional sync with hash verification, local conflict
  detection, explicit resolution policies, and retained remote versions.
- Wheel-distributed hello, training, and inference projects exposed by `skyrun init`.
- Offline regression suite, opt-in live CPU smoke, CI, distribution checks,
  contributor files, and TestPyPI/PyPI publishing workflows and documentation.

### Execution

- PTY output, unbuffered raw streaming, complete console logs, process-group cleanup,
  graceful checkpoint allowance, and escalating stop requests.
- Workload exit codes, timeout/cancel status, isolated per-run outputs, model caching,
  streamed artifact downloads, and GPU-free recovery of committed files.

### Fixed

- Hardcoded remote source location that could diverge from the selected project.
- Predictable download temporary filenames and insufficient ancestor symlink checks.
- Source snapshots now retain executable bits and report files modified during copying.
- Trusted Modal mountpoints are resolved before applying symlink checks to their contents.

### Repository cleanup

- Repository links, package metadata, badges, clone commands, and Trusted Publishing
  settings target `akaliutau/skyrun`.
- The package CLI/API is the sole execution interface; examples have one canonical
  location under `src/skyrun/examples/`.
- Removed standalone compatibility scripts, obsolete configuration aliases,
  duplicate examples/dependency files, and the separate starter archive builder.
- Releases contain the standard Python wheel and source distribution.
