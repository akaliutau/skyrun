# Design: Google Cloud provider on Compute Engine VMs (`provider = "gcp"`)

Status: **proposal, not implemented**. Branch `feature/gcp-provider-design`.
Checked against Google Cloud SDK 594.0.1 and OpenSSH 9.6 (2026-12-06).

## 1. What Skyrun is, and what this provider must preserve

Skyrun is an **interactive instrument**: run a project's ordinary command on
remote compute, watch the raw terminal output live, stop it gracefully with
Ctrl-C, and come back to the results or the run later. It works alongside the
provider's own tooling, not instead of it. On Modal, users still create Secrets
and inspect apps and Volumes with the Modal CLI and UI. On GCP, users keep using
`gcloud` and the Console in the same way.

Consequences for this provider:

- **Skyrun does not provision infrastructure.** The user creates and owns the
  VM (machine type, GPU, boot image, disk, service account, network/IAP/OS Login
  access) and any Secret Manager secrets, through the UI or `gcloud`. Skyrun
  refers to them by name. It may *start* a stopped VM and *stop* it afterwards,
  since that is run lifecycle, not provisioning.
- **Every Google operation goes through `gcloud`.** We add no Google client
  libraries and reimplement no APIs. Transport to the VM is the `ssh` session
  that `gcloud compute ssh` sets up, so keys, OS Login, and IAP stay `gcloud`'s
  responsibility.
- **The user experience is identical to Modal**: `skyrun run -- python train.py`,
  frozen source manifest, live PTY output, three-level Ctrl-C, exit codes,
  `runs/<run-id>/` layout, `skyrun download`, and bidirectional sync. Only
  `provider = "gcp"` and a `[gcp]` table differ.
- **No behavior change for `provider = "modal"`** (§14).

### Why VMs

Compared with Cloud Run Jobs and Batch, a VM is the only option with a real
two-way terminal connection over SSH. It gives instant raw output, Ctrl-C that
becomes a real signal, detach and reattach, warm reruns with cached
environments and models, and every GPU type and count. The cost is lifecycle
risk (an idle VM is billed). Because the VM is user-owned, Skyrun only offers
start/stop conveniences. A Cloud Run backend could be added later under the
same `[gcp]` table, but it is out of scope here.

## 2. Concept mapping from the Modal backend

| Skyrun concept | Modal (today) | GCP VM (proposed) |
|---|---|---|
| Compute | Function with `gpu`, `cpu`, `memory` requests | **User's existing VM**; `run.gpu` is *asserted* against the VM's GPUs, not requested |
| Image | `modal.Image` chain (python, apt, requirements, pip, runtime files) | **Cached environment on the VM**: a `uv` venv keyed by a content hash, apt packages checked or installed once |
| Source cache Volume | `/source/blobs/<sha256>` | `<root>/<app>/source/blobs/<sha256>` on the VM disk |
| Artifact Volume | `/artifacts/runs/<id>/` | `<root>/<app>/artifacts/runs/<id>/` on the VM disk |
| Cache Volume | `/cache` (HF, Torch, XDG) | `<root>/<app>/cache` on the VM disk (warm across runs) |
| Secrets | `modal.Secret.from_name` | Secret Manager **names**, read on the VM with the VM's own `gcloud` and service account |
| Spawn | `function.spawn(spec, queue)` | Detached runner on the VM (`launch` over ssh) |
| Live channel | `modal.Queue` (events, commands, output) | One `ssh` pipe running `attach`: framed output and events back, commands forward |
| Cancel | `call.cancel(terminate_containers=True)` | `cancel` over ssh: SIGKILL to the runner and workload process group |
| Download | `volume.iterdir()` + `read_file()` | `export` over ssh: tar stream, validated locally, atomic writes |

`<root>` defaults to `~/.skyrun` for the SSH user. On the VM, everything runs
the **existing** `materialize_source()` and `run_workload()`. Locally, the
adapter supplies the same duck-typed `call` and `channel` objects, so
`session.wait_for_result()` and the Ctrl-C state machine are reused unchanged.

## 3. Configuration

```toml
provider = "gcp"

[run]
app_name = "my-training"
gpu = "L4"                 # asserted against the VM: "cpu", "L4", "A100:2", "H100:8", ...
timeout_seconds = 3600
shutdown_grace_seconds = 60
# cpu / memory_mib: informational for GCP; warn if the VM is smaller

[gcp]
instance = "my-gpu-box"            # required; user-created VM
zone = "europe-west4-a"            # default: `gcloud config get-value compute/zone`
# project = "llm-garden-516221"    # default: `gcloud config get-value project`
start = "if-stopped"               # "if-stopped" | "never"
stop_after = "never"               # "never" | "if-started" | "always"
tunnel_through_iap = false         # passed to gcloud compute ssh
internal_ip = false
ssh_flags = []                     # extra ssh flags, e.g. ["-o", "ServerAliveInterval=15"]
remote_root = "~/.skyrun"          # VM directory for blobs, envs, runs, cache
secrets = { HF_TOKEN = "hf-token" }   # ENV = "secret[:version]" in Secret Manager
concurrent_runs = false            # refuse a second run while one is active on the VM
provisioning = "any"               # assert the VM's model: "any" | "spot" | "standard" (§9)
preemption_grace_seconds = 25      # checkpoint budget on a Spot preemption notice (§9)
# gcloud = "gcloud"

[image]                             # same table as for Modal, applied as a VM venv
python_version = "3.11"
requirements = "requirements-gpu.txt"
pip_packages = []
apt_packages = ["git"]              # verified on the VM; installed with `sudo -n` if missing
```

Local validation, before any `gcloud` call:

- `instance` is required. `zone` and `project` fall back to the active
  `gcloud` configuration and fail with a hint if neither is set.
- `image.base_image` is a `ConfigError` for GCP: the VM's boot image is the
  base. A Deep Learning VM image with drivers preinstalled is recommended in the
  docs.
- `run.gpu` is parsed as `TYPE[:COUNT]`. Preflight compares it with the VM's
  attached accelerators. A mismatch fails before launch. The VM has whatever
  GPUs the user attached, and we never quietly run elsewhere.
- `secrets` must map valid env names to secret names. Values never pass through
  the local machine.
- The core 24-hour limit (`timeout + grace + 120 ≤ 86400`) still applies for v1.
  It is a Modal limit, not a VM limit. Making it provider-specific is open
  question 3.

## 4. Connection model: gcloud resolves, ssh carries

Every call made through `gcloud compute ssh` costs ~1.3–1.9 s of CLI startup
(measured). An interactive run makes about six remote calls, so the adapter
asks `gcloud` once and reuses the connection:

1. `gcloud compute ssh INSTANCE --zone Z --project P [--tunnel-through-iap]
   [--internal-ip] --dry-run` prints the exact `ssh` argv that gcloud would run,
   including keys, user, host-key alias, and the IAP `ProxyCommand`. `gcloud` has
   already ensured keys and OS Login at this point.
2. Skyrun appends `-T -o ControlMaster=auto -o ControlPath=<private dir>/%C
   -o ControlPersist=120 -o ServerAliveInterval=15` and runs that `ssh` for every
   remote verb. After the first connection, each call takes milliseconds.
3. If the dry-run output cannot be parsed, every call falls back to plain
   `gcloud compute ssh … --command …`: slower, but behaves the same.

Every local `ssh`/`gcloud` subprocess starts with `start_new_session=True`.
Otherwise a terminal Ctrl-C would reach the ssh client and cut the live
connection instead of going through Skyrun's `StopRequests` escalation.

All remote verbs live in one module, `skyrun.remote.vm`, called as
`<env-python> -m skyrun.remote.vm <verb>`, with JSON or binary on stdin/stdout:

| Verb | Purpose | Payload |
|---|---|---|
| `probe` | OS, python, `nvidia-smi` GPUs, free disk, active runs, runtime and env hashes present | JSON out |
| `blobs` | Existing source blobs with sizes | JSON out |
| `receive` | Store missing blobs, verifying SHA-256 | tar in |
| `launch` | Write the run dir and spec, start a detached runner, return its pid | spec JSON in |
| `attach` | Live framed stream of a run | commands in, frames out |
| `cancel` | Emergency stop: SIGKILL to the runner and workload process group | — |
| `export` | Committed artifacts of one run | tar out |
| `runs` | List runs on the VM with status | JSON out |

Bootstrap (`probe` before any env exists, runtime install, env build) uses a
small POSIX `sh` script piped over ssh, so the VM needs no particular Python
version beforehand.

## 5. Run lifecycle

```text
LOCAL                                                    VM (user-owned)
─────                                                    ───────────────
0  validate config; snapshot source (unchanged core)
1  gcloud compute instances describe  → status, GPUs, machine type
   if TERMINATED and start="if-stopped": gcloud compute instances start (wait RUNNING)
2  gcloud compute ssh --dry-run → ssh argv; open ControlMaster
3  sh bootstrap: probe ───────────────────────────────►  report python/uv/GPUs/disk/busy
   assert run.gpu matches nvidia-smi; refuse if busy (unless concurrent_runs)
4  install runtime if hash missing (tar of RUNTIME_FILES) → <root>/runtime/<hash>/
5  ensure env <hash> (streamed, quiet unless it fails) →  uv venv --python X; uv pip install -r req;
                                                          pip_packages; pathspec==pinned; atomic rename
6  blobs → receive missing (one tar stream)          ──►  verify sha256 → <root>/<app>/source/blobs/
7  launch (spec on stdin)                            ──►  setsid runner (survives ssh loss)
                                                          runner: flock, read secrets via gcloud,
                                                          write events/ready, wait for "start"
8  attach (one ssh pipe)                       ◄═══════► wait_for_result(call, channel, spec, stops)
   "start" → materialize_source → run_workload (PTY); console.log is the stream
   Ctrl-C ×1/×2 → interrupt/kill → poll_control → SIGINT / SIGKILL to the group
   R frame (result.json)                       ◄────────
9  export → validated atomic writes into runs/<id>/  ;  apply_sync() as today
10 stop_after: gcloud compute instances stop (only if configured)
```

Steps 3–6 are cache checks on warm runs: one `probe` that answers "runtime
present, env present, 0 blobs missing" and then `launch`. The edit → run loop on
a running VM is a few seconds.

### 5.1 The environment (the "image")

- `env-hash = sha256(python_version, frozen requirements bytes, pip_packages,
  pathspec version)`. It is built in `<root>/envs/.tmp-<hash>`, then renamed to
  `<root>/envs/<hash>`, under a flock, so concurrent clients never see a
  half-built env.
- `uv` installs the requested CPython (python-build-standalone), which honors
  `image.python_version` independently of the VM's system Python. If `uv` is
  missing, the bootstrap installs it under `<root>/bin` with
  `python3 -m pip install --user uv`. If the VM has no internet access, it fails
  with a clear message.
- `apt_packages` are checked with `dpkg -s`. Missing ones are installed with
  `sudo -n apt-get install -y`. If passwordless sudo is unavailable, Skyrun fails
  and lists the packages for the user to install. Recorded per hash.
- The runner and the workload use the same venv (`PATH` and `VIRTUAL_ENV`
  prefixed), as on Modal, where runtime and workload share the image's Python.
  A plain `python train.py` resolves to the venv.
- Runtime files (`RUNTIME_FILES` from `providers/modal.py` plus `remote/vm.py`)
  go to `<root>/runtime/<runtime-hash>/skyrun/`, on `PYTHONPATH`. As on Modal,
  upgrading Skyrun never rebuilds the dependency env.

### 5.2 The detached runner

`launch` starts `python -m skyrun.remote.vm runner <run_id>` with `setsid` and
`nohup`-style redirection, then returns its pid. The runner:

1. Takes `<root>/lock` (`flock`, non-blocking) unless `concurrent_runs`. A busy
   VM fails the launch with "VM busy with run X: `skyrun attach X` or
   `skyrun stop X`".
2. Reads secrets with `gcloud secrets versions access <version>
   --secret=<name>` (the VM's `gcloud` and service account) into **its own
   process environment**. They are deliberately kept out of `spec["environment"]`,
   because `run_workload` copies the spec into `result.json`. `run_workload`
   already builds the workload env from `os.environ`, so the secrets reach the
   workload without being persisted.
3. Writes `_control/ready` and waits up to 60 s (as `remote/app.py` does) for
   `start` in `_control/commands`. Otherwise it records `canceled_before_start`.
4. Runs `materialize_source()` into `<root>/work/<run_id>/source`, then
   `run_workload(spec, source, workspace, artifacts, cache, poll_control=…, emit=…)`:
   - `poll_control` reads new lines from `_control/commands` (a local file read,
     every 0.25 s).
   - `emit` returns `True` without doing anything. `run_workload` already
     appends every byte to `_runner/console.log` before sending it, so
     **`console.log` is the stream**. Nothing is ever dropped, and a reattach can
     resume from any byte offset.
5. Removes the work directory and leaves `_runner/result.json`, as on Modal.

The workload's lifetime is bounded by the runner's own timeout and grace
handling, not by the ssh connection.

### 5.3 The live channel (`attach`)

`attach <run_id> --offset N` runs on the VM. One process forwards in both
directions:

- **VM → local**: frames `type(1 byte) | length(4) | payload`:
  `E` event (`ready`), `O` raw console bytes tailed from `console.log` (from
  offset N), `R` final `result.json`, `H` heartbeat every 5 s, and `X` runner
  vanished without a result (VM reboot or preemption).
- **Local → VM**: lines `start`, `interrupt`, `kill`, appended to
  `_control/commands`.

Locally, a reader thread decodes frames into per-partition queues. The adapter
provides:

- `channel.get_many(n, block=False, partition="events"|"output")` and
  `channel.put(cmd, partition="commands")` (writes to the ssh stdin).
- `call.get(timeout)`: returns the `R` payload or raises `TimeoutError`.
- `call.cancel(terminate_containers=True)`: the `cancel` verb.
- `call.object_id`: `gcp:<project>/<zone>/<instance>/<run_id>:<pid>`, written
  to `call.json`.

Latency is network RTT, effectively the same as Modal. tqdm carriage returns,
Unicode, and cursor controls arrive as raw PTY bytes through the existing
incremental decoder.

## 6. Stop, detach, reattach, continue

| Action | Behavior |
|---|---|
| Ctrl-C ×1 | `interrupt` → SIGINT to the workload group, `shutdown_grace_seconds` for checkpoints. Same as Modal |
| Ctrl-C ×2 | `kill` → SIGKILL to the group; the runner still commits results. Same as Modal |
| Ctrl-C ×3 | `KeyboardInterrupt` → `cancel` verb (emergency), `interrupted.json` written. Same as Modal |
| Ctrl-C before start | `cancel` → `canceled_before_start`, no files. Same as Modal |
| **ssh drop / laptop sleep / terminal closed** | The run **continues** on the VM. The client retries `attach --offset <last>` with backoff (≈30 s). If that fails, it writes `detached.json` and prints `skyrun attach RUN_ID` |
| `skyrun attach RUN_ID` (new) | Reconnects, streams from where the local copy stopped (or the last N KiB with `--tail`), then downloads and syncs on completion as `run` does |
| `skyrun stop RUN_ID [--force]` (new) | Sends `interrupt`/`kill` from any terminal without attaching |
| `skyrun runs` (new, optional) | Lists runs on the VM (`runs` verb) with their status |
| Spot preemption | Treated as a first Ctrl-C with a ≤25 s grace, status `preempted`; recover with `skyrun download` and rerun (§9) |
| Continue training | Unchanged user pattern: checkpoints in `checkpoints/` (downloaded), and the next run resumes from them. The warm env and `/cache` make the rerun fast |

This is the only intentional difference from Modal: losing the client
connection does not end the run. That is the point of using a VM for an
interactive tool. `attach`, `stop`, and `runs` are additive CLI verbs backed by
optional provider methods. With `provider = "modal"` they fail with
"not supported by provider 'modal'", and nothing else changes.

## 7. Download and recovery

`GcpProvider.download(config, run_id, destination)` runs `export`, which writes
a tar of regular files under `<root>/<app>/artifacts/runs/<run_id>` (never
following symlinks). The local side reads it in streaming mode, and every
member goes through the same checks as `download_volume()`: regular file only,
`relative.parts[0] not in LOCAL_METADATA`, `inside(destination, …,
allow_hidden=True)`, `atomic_write()`. Zero files raise `FileNotFoundError`.
`skyrun download RUN_ID` works whenever the VM is reachable. It starts a
stopped VM only if `start = "if-stopped"`. Downloading needs no GPU work, but
the VM must be running to read its disk.

Durability: artifacts live on the VM's disk. They survive VM stop and start but
are lost if the user deletes the VM or uses an auto-deleting Spot VM. Users who
want an off-VM copy can sync `<root>` to their own bucket with `gcloud storage`.
An optional `[gcp].artifact_bucket` mirror is open question 4.

## 8. Bidirectional sync

Sync is **fully supported and works exactly as on Modal**. All sync logic is in
the provider-neutral core. The GCP adapter only has to deliver `_sync/` with the
other artifacts, and the design reuses every sync function unchanged:

| Phase | Where it runs | Code (unchanged) | GCP specifics |
|---|---|---|---|
| Baseline at launch | Local | `manifest.snapshot()` records `sync_baseline` for files under `sync.bidirectional`; the spec carries `bidirectional`, `sync_baseline`, `ignore_patterns` | Selected files reach the VM as ordinary source blobs (§5, step 6) |
| Harvest after the workload | VM, inside the runner | `run_workload()` → `collect_sync()` in its `finally`: new or modified selected files go to `_sync/files/`, plus `_sync/manifest.json` with deletions *reported* | Written to `<root>/<app>/artifacts/runs/<id>/_sync/` **before** the runner removes `<root>/work/<run_id>` (§5.2, step 5). Runs after normal exit, failure, Ctrl-C ×1/×2, and timeout |
| Transfer | VM → local | — | `export` includes `_sync/`. `_sync` is not in `LOCAL_METADATA`, so it passes the same per-member checks as other artifacts |
| Apply | Local | `apply_sync()` under `project_lock`, with the `error`/`local`/`remote` conflict policies | Called by `runner.run()` as today, and by the new `runner.attach()` (below) |

Rules that carry over unchanged:

- Selections are literal paths, obey `.modalignore`, and cannot overlap
  `output_dirs` (validated locally by `config.validate`).
- A local edit made during the run is a conflict. The local file stays
  intact, and the remote version stays in `runs/<id>/_sync/files/`.
- Deletions are reported, never applied.
- `--no-sync` defers application. Recovery is
  `skyrun download RUN_ID --sync --sync-conflict local|remote`.

GCP-specific requirements and consequences:

1. **`runner.attach()` must finish like `run()`.** When a detached run completes
   after `skyrun attach RUN_ID`, the client writes `result.json`, downloads, and
   calls `apply_sync(config.project, destination, conflict=…,
   selections=spec["bidirectional"])`. The selections come from the run's own
   `submitted.json`. `apply_sync` already refuses a manifest whose selections
   differ from the ones passed in, so a config edited after launch fails safely
   instead of applying the wrong paths. `attach` accepts `--no-sync` and
   `--sync-conflict` like `run`.
2. **Detached runs widen the conflict window.** The baseline is taken at launch,
   and a run reattached hours later gives more time for local edits. Detection
   is unchanged and nothing is overwritten silently. The docs should say so
   explicitly.
3. **Ctrl-C ×3, client loss, preemption.**
   - Ctrl-C ×3 (emergency `cancel`) SIGKILLs the runner, so `collect_sync()` may
     not run. That matches Modal's emergency cancellation: no `_sync/manifest.json`,
     nothing applied.
   - Client loss is different from Modal: the runner keeps going and harvests
     normally, and `skyrun attach`/`download --sync` applies the changes later.
   - A preempted or rebooted VM leaves no manifest, so nothing is applied.

## 9. Spot VMs

### 9.1 Principle: detect, check, and handle Spot; never request it

Spot is a property the user sets when creating the VM
(`--provisioning-model=SPOT --instance-termination-action=STOP|DELETE`), like its
GPU. Skyrun does not create VMs, so it has no "use Spot" switch. It **detects**
the provisioning model, optionally **asserts** it, and **handles preemption**.
The shared tables (`[run]`, `[image]`, `[sync]`, `[workload]`) stay identical for
every provider. The Spot settings live in `[gcp]`, the same way Modal-only
settings live in `[modal]`. Nothing changes for Modal.

| Key | Default | Meaning |
|---|---|---|
| `provisioning` | `"any"` | `"spot"` or `"standard"` makes preflight fail if `scheduling.provisioningModel` from `gcloud compute instances describe` differs. Example: `"standard"` keeps a 10-hour run off a Spot VM |
| `preemption_grace_seconds` | `25` | Time the workload gets to checkpoint after a preemption notice. 1–28, capped below GCP's ~30 s notice. The effective grace is `min(shutdown_grace_seconds, preemption_grace_seconds)` |

Preflight on a Spot VM prints one line, for example
`VM my-l4-spot is Spot (on preemption: STOP); a checkpoint gets ≤25 s`.
With `instanceTerminationAction = DELETE`, it also warns that artifacts on
the VM disk are lost on preemption unless they are mirrored (open question 4).

### 9.2 On the VM: preemption takes the graceful-stop path

GCP signals preemption two ways at about the same time: the guest metadata key
`instance/preempted` becomes `TRUE`, and the guest OS receives an ACPI soft-off,
so systemd starts shutting down. The runner listens for both:

- A watcher thread makes a hanging `GET` on
  `http://metadata.google.internal/computeMetadata/v1/instance/preempted?wait_for_change=true`
  with the `Metadata-Flavor: Google` header. This is the documented in-guest
  signal: local to the VM, no credentials, no Google API. `gcloud` has no
  equivalent for it.
- A SIGTERM handler in the runner.

Whichever fires first injects an internal `interrupt` command, so the same
`poll_control` → SIGINT-to-process-group path as the first Ctrl-C runs, with the
shorter preemption grace. The runner then collects sync changes (§8), writes
`_runner/result.json` with `status = "preempted"` and `"preempted": true`, and
flushes `console.log`. A workload that saves a checkpoint in `finally` (the
pattern the training example already uses) needs no changes.

**Best effort, by nature.** The notice is ~30 s, and systemd's shutdown may
also send SIGTERM directly to the workload's processes during the same
window. A Python workload's default SIGTERM action ends it without running
`finally`. The docs will therefore recommend periodic checkpoints for Spot
runs. Workloads that want the preemption save to be reliable can map SIGTERM
to `KeyboardInterrupt` (optional, one line). Whether the runner should start
the workload in its own systemd scope to keep systemd's SIGTERM off it is left
to the live validation (open question 8).

### 9.3 On the client: detection and the next step

The attach stream ends with an `X` frame or the connection drops. Before
reconnecting, the client checks the VM:

1. `gcloud compute instances describe` returns status `STOPPING`/`TERMINATED`.
2. `gcloud compute operations list --filter="operationType=compute.instances.preempted
   AND targetLink~<instance>"` confirms a preemption since launch.
3. The client stops reconnecting and writes `interrupted.json` with
   `{"status": "preempted"}`. It prints:
   `VM was preempted. Files stay on its disk: 'skyrun download RUN_ID'
   (restarts it if start = "if-stopped"); rerun to resume from checkpoints.`

Recovery depends on the VM's termination action:

- **`STOP` (recommended):** the disk survives. `skyrun download RUN_ID` restarts
  the VM and retrieves outputs, checkpoints, `_runner/`, and `_sync/`.
  `--sync` applies the selected changes as usual.
- **`DELETE`:** everything on the VM disk is gone, and only what was already
  downloaded remains.
- **Restart fails for lack of capacity** (e.g. `ZONE_RESOURCE_POOL_EXHAUSTED`):
  Skyrun shows GCP's message and suggests retrying later or switching
  `[gcp].zone`/`instance`.

### 9.4 What Skyrun deliberately does not do

- **No automatic restart-and-rerun.** That would break the no-retries rule
  (Modal adapter: `retries=0`): a training command never runs twice
  unexpectedly. Resuming means the user runs `skyrun run` again and the
  script loads its checkpoint, the same pattern already documented for Ctrl-C.
- **No Spot-specific setting in `[run]`** and no change to the Modal adapter or
  its validation.

### 9.5 Status and exit code

`preempted` joins `completed`, `failed`, `canceled`, and `timed_out` in
`result.json` and the final status line. Modal never produces it. The proposed
exit code is `1` (provider or transport failure), with the status telling the
cases apart, so no new number is reserved (open question 7).

## 10. Preflight checks and messages

All checks happen before anything is uploaded or launched. Each failure names
the `gcloud` command the user can run themselves:

- `gcloud` missing or unauthenticated. Instance not found in project and zone.
- VM status `TERMINATED` with `start = "never"`. `SUSPENDED` or `STOPPING`:
  ask the user to resume or wait.
- SSH fails: show the tail of the ssh error and suggest
  `gcloud compute ssh INSTANCE --zone Z --troubleshoot [--tunnel-through-iap]`.
- `run.gpu` does not match `nvidia-smi` (or the driver is missing): name the
  VM's actual GPUs.
- Not enough free disk under `remote_root` for blobs and env: show the numbers.
- VM busy with run X (§5.2).
- `provisioning` does not match the VM's provisioning model. A Spot VM with
  `instanceTerminationAction = DELETE` produces a warning, not a failure (§9).
- Secret not readable by the VM's service account: name the secret and suggest
  `gcloud secrets add-iam-policy-binding …`.

## 11. Platform notes

| Topic | Note |
|---|---|
| Idle cost | Skyrun never creates VMs. `stop_after` is opt-in, and docs recommend `--max-run-duration` / scheduled stop on the user's VM |
| Spot preemption | Handled as a graceful stop with a ≤25 s checkpoint budget, status `preempted` (§9). An unplanned reboot or crash without notice still ends as `failed`, `"error": "runner lost"` |
| Shared VM | Runs are per SSH user under `~/.skyrun`. GPU contention is guarded only by the per-user lock |
| Workspace size | `max_upload_mib` still bounds source. Models belong in `/cache` (`<root>/<app>/cache`), as on Modal |
| No Docker | Not needed. A container mode could be a later addition without changing the protocol |

## 12. User setup (out of Skyrun's scope, documented in `docs/gcp.md`)

```bash
gcloud services enable compute.googleapis.com          # not enabled in llm-garden-516221 today
gcloud compute instances create my-gpu-box --zone europe-west4-a \
  --machine-type g2-standard-8 --accelerator type=nvidia-l4,count=1 \
  --maintenance-policy TERMINATE --image-family common-cu124-debian-11 \
  --image-project deeplearning-platform-release --boot-disk-size 200GB \
  --metadata install-nvidia-driver=True
gcloud compute ssh my-gpu-box --zone europe-west4-a --command true   # verify access
# Optional: gcloud secrets create hf-token ...; grant the VM's SA secretAccessor
```

The image family and machine type above are an example to check at
documentation time, not something Skyrun depends on.

## 13. Code layout

New files:

| File | Purpose |
|---|---|
| `src/skyrun/providers/gcp.py` | `GcpProvider.run/download/attach/stop`; preflight; env and runtime ensure; blob upload |
| `src/skyrun/providers/gcloud.py` | `gcloud` runner (`--project`, `--quiet`, `--format=json`, `--verbosity=error`, `CLOUDSDK_CORE_DISABLE_PROMPTS=1`, new session) and ssh dry-run resolution with ControlMaster |
| `src/skyrun/providers/ssh_channel.py` | Frame reader, `SshChannel`, `SshCall`, reattach with backoff |
| `src/skyrun/remote/vm.py` | Remote verbs and the detached runner; reuses `materialize_source`, `run_workload` |
| `src/skyrun/remote/bootstrap_vm.sh` | POSIX probe, uv, and env build |
| `tests/test_gcp_*.py`, `tests/fake_gcloud/` | Offline tests (§15) |
| `docs/gcp.md` | User guide |

## 14. Changes to existing files (all additive), and the no-breakage gate

| File | Change | Why Modal users are unaffected |
|---|---|---|
| `config.py` | `"gcp": {...}` in `DEFAULTS`; validated only when `provider == "gcp"` | `[gcp]` was previously rejected, so no existing config contains it |
| `providers/__init__.py` | `if name == "gcp": return GcpProvider()` (reserved name, like `modal`) | Modal branch untouched |
| `cli.py` | `attach`, `stop`, `runs` subcommands, dispatched to optional provider methods | Existing commands and flags unchanged |
| `runner.py` | `attach()` API: finishes a detached run (result, download, `apply_sync` with the run's submitted selections, §8) the same way `run()` does | `run()` and `download()` unchanged |
| `pyproject.toml` | `gcp = []` extra; `remote/*.sh` in package data | No new dependencies |
| `providers/modal.py`, `remote/app.py`, `remote/engine.py`, `session.py` | **None** | — |

`remote/app.py`'s 60 s handshake is mirrored in `remote/vm.py`, not refactored.
Sharing it is a possible follow-up. Gate for every PR: the existing suite
passes unchanged (**162 passed, 2 skipped** at branch point), `skyrun --dry-run`
output for Modal configs is byte-identical, and Ruff is clean.

## 15. Test plan

- **Offline end to end.** A fake `gcloud` on `PATH` answers `instances
  describe/start/stop` from a JSON fixture. For `compute ssh --dry-run` it prints
  an argv for a fake `ssh` that runs the remote command locally with `sh -c` in
  a temporary "VM home". The real `remote/vm.py` then runs end to end: env
  bootstrap (with a stub `uv`), blob dedupe, launch, attach framing, PTY output,
  Ctrl-C ×1/×2/×3, pre-start cancel, timeout, **connection loss and reattach
  from offset**, `stop` from a second client, busy lock, export validation,
  and sync: round trip through `run`; round trip through `attach` after a
  simulated disconnect; a local edit during a detached run raises
  `SyncConflict` and keeps both versions; `--no-sync` followed by
  `download --sync`; no `_sync` after an emergency cancel. Spot, with a fake
  metadata server and fake `operations list`: a preemption notice triggers
  SIGINT with the shorter grace, the checkpoint and `_sync` are committed,
  status is `preempted`, the client stops reconnecting and prints recovery
  guidance, and a `provisioning` mismatch fails preflight.
- **Unit tests**: GPU assertion parsing, env- and runtime-hash stability, dry-run
  argv parsing and fallback, frame codec, secret isolation (secret values never
  appear in `submitted.json`, `result.json`, or `console.log` unless the
  workload prints them), and tar traversal or symlink rejection.
- **Live, opt-in** (`SKYRUN_TEST_GCP_INSTANCE=name`, `SKYRUN_TEST_GCP_ZONE=…`):
  CPU hello; GPU training with a real Ctrl-C and checkpoint; kill the local
  client mid-run, `skyrun attach`, and confirm completion; `skyrun download` with
  no workload. Run IDs are recorded in `docs/validation.md`.

## 16. Open questions

1. **Provider name**: `gcp` (leaves room for a Cloud Run backend later under the
   same table) or `gcp-vm` / `gce`.
2. **Disconnect semantics**: keep the run going on client loss (proposed, the
   main benefit of a VM), or offer `[gcp].on_disconnect = "stop"` to match
   Modal exactly.
3. **24 h limit**: keep the core limit for v1, or move it into the Modal
   validation.
4. **Artifact mirror**: optional user-owned `artifact_bucket` that the runner
   syncs to after each run, so `download` works when the VM is gone.
5. **apt packages**: install with `sudo -n` when missing (proposed), or only
   verify and leave installation to the user.
6. **New verbs**: ship `attach` + `stop` in v1 (proposed), `runs` later.
7. **Exit code for `preempted`**: `1` with the status telling it apart
   (proposed), or a dedicated code.
8. **Spot shutdown race**: after the live Spot test, decide whether the runner
   starts the workload in its own systemd scope (`systemd-run --user --scope`)
   so that systemd's shutdown SIGTERM does not cut short the SIGINT grace (§9.2).
