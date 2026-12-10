# Design: NVIDIA Brev provider (`provider = "brev"`)

Status: **implemented (v1)**. The user guide is [docs/brev.md](../brev.md). Checked against
Brev CLI v0.6.337 and OpenSSH on GCP-backed Brev instances in December 2026. The structure
follows [gcp-provider.md](gcp-provider.md); the code follows the subclassing pattern of
[azure-provider.md](azure-provider.md).

### Implementation notes (where v1 differs from this proposal)

- **`UNHEALTHY` no longer blocks.** The proposal waited for `RUNNING`. Live, ssh and the GPU
  worked while Brev still reported `UNHEALTHY`, and one restart stayed in that state for over
  14 minutes, so a ready shell with status `RUNNING` or `UNHEALTHY` now goes straight to ssh,
  and ssh decides. That one stuck state did not recur, so this path is covered offline.
- **More ssh attempts:** 24, 5 s apart, not 8, because sshd came up 40+ s after the shell
  reported `READY`.
- **`brev refresh` is lazy.** It runs after the first failed ssh attempt, rather than checking
  the alias first. This covers new instances, restarts, and stale aliases with one rule.
- **The secret reader has no failed-result path.** A missing file means no secrets, and the
  file is local to the instance, so `brev_vm.runner` is a few lines.
- **Message wording.** Messages say "instance", except those inherited from `gcp.py`, which
  still say "VM".

- **Every `brev` call retries** (4 attempts, 3 s apart). During live restarts one `brev ls` failed
  with `unauthenticated: authentication failed` and the next call worked. Before this fix that
  aborted the run and left the instance billing. The secret retry in §5.4 uses this too.

### Live validation

The real CLI and real `providers/brev.py` on a T4 single container (`python:3.11-slim`):
PyTorch computation on the GPU; waiting through boot from `brev create -d`; GPU mismatch (exit 2);
secret delivery; Ctrl-C ×1 (checkpoint, exit 130), ×2 (`forced`), ×3 (`interrupted.json`, then
`download`); `kill -9` of the client, then `attach` and `stop` from other clients; a dropped
connection (reattached; 40 of 40 lines, no duplicates); a 5-minute stream (300 of 300 lines); and
`stop_after = "always"` with a restart on the next run (92 s in total, no rebuild, cache hit, with
a real PyTorch environment). A first run on a new T4 took about 9.5 minutes, including boot and
the PyTorch environment.

**Not validated live:** other Brev clouds, a real workload longer than 5 minutes, and whether
the once-seen stuck `UNHEALTHY` instance would have accepted ssh. §16 still applies.

Evidence labels below: **[measured]** was seen on a real instance. **[docs]** is stated by Brev's docs
or `--help`, not tested. **[unverified]** is an assumption; §16 lists these.

## 0. Quick start: the recommended way to use it

Create one instance once, then keep reusing it. Its disk is your cache.

```bash
# Once: create the instance, in single-container mode with the image you want.
brev create skyrun-box --type n1-standard-2:nvidia-tesla-t4:1 \
  --mode container --container-image python:3.11-slim
```

```toml
# skyrun.toml
provider = "brev"

[run]
gpu = "T4"                 # checked against the instance; "" for CPU

[brev]
instance = "skyrun-box"
stop_after = "always"      # stop after each run; the next run restarts it
```

```bash
# Every time: the same command as on Modal.
skyrun run -- python train.py
```

| Run | What happens | Time **[measured]** |
|---|---|---|
| First on a new instance | Waits for boot; builds the env; uploads source | 5–10 min boot, then 9–14 s for a small env |
| Later, instance running | Reuses env, source, and caches | 5–6 s overhead |
| Later, instance stopped | Restarts automatically, then the same | 1–1.5 min restart, then 5–6 s |

Run overheads used a one-package environment. A real PyTorch env takes longer to build the
first time **[unverified]**, which is the reason to keep it.

While iterating, set `stop_after = "never"` for 5 s reruns, then `brev stop skyrun-box` when you
finish. Only `brev delete skyrun-box` loses the cache. §9 has the details.

## 1. What this provider must preserve

Skyrun's experience is "remote is here": run an ordinary command on remote compute, watch raw
terminal output, stop with Ctrl-C, and get results locally. Modal is the closest expression of
that, and the GCP provider's model brings it to a machine you own.

- **Same arguments on every provider** (table below).
- **You own the resources.** Instances and secrets are created through `brev`. Skyrun can start
  a stopped instance and stop it afterwards. It **never runs `brev create` or `brev delete`**,
  because deleting is irreversible **[docs]**; a test asserts this.
- **No changes to other providers.** `providers/modal.py`, `providers/gcp.py`,
  `providers/azure.py`, `remote/app.py`, `remote/engine.py`, `remote/vm.py`, `remote/azure_vm.py`,
  `session.py`, and `runner.py` stay byte-identical. Existing tests (216 passed, 2 skipped at the
  branch point) stay green unedited.
- **No Python dependency.** `brev = []`; needs `brev` and `ssh` on `PATH`.

| Argument | On Brev | Compared with Modal |
|---|---|---|
| `init`, `--version`, `--debug`, `--config`, `--project-dir`, `--timeout`, `--output-dir` | Unchanged | Same |
| `--provider brev` | Selects this backend; needs `brev.instance` | Same mechanism |
| `--dry-run` | Local only; never calls `brev` | Same |
| `-- CMD`, `workload.command`, `workload.terminal` | Same argv, PTY, tqdm **[measured]** | Same |
| `--no-sync`, `--sync`, `--sync-conflict` | Same `apply_sync` | Same |
| Ctrl-C ×1, ×2, ×3 | Same `wait_for_result`; ×1 **[measured]** | Same |
| Exit codes, `result.json` | Same engine **[measured]** | Same |
| `--gpu T4`, `--gpu H100:2`, `--gpu ""` | **Checked** against the instance | Modal allocates |
| `--download RUN_ID` | Reads the disk; starts a stopped instance if allowed | Modal needs no compute |
| `--attach`, `--stop`, `--force` | Supported, as on GCP | Superset; Modal rejects these |

As on GCP, `run.cpu` and `run.memory_mib` are ignored, and a run continues if the client
disconnects.

## 2. Concept mapping

| Modal | GCP | Brev |
|---|---|---|
| Function container | `gcp.instance` | `brev.instance`, in an org |
| Image | uv env on the VM | uv env on the instance, inside your container image |
| `image.base_image` | Rejected | Rejected; choose with `brev create --container-image` |
| Source, cache, artifact Volumes | Directories on VM disk | Directories on instance disk (§9) |
| Ephemeral channel | `attach` frames over ssh | Same |
| Secrets | Secret Manager, read on the VM | `brev secrets`, read on the **client** (§5.4) |
| n/a | `instances describe` | `brev ls --json` |
| n/a | `instances start` | `brev start NAME --detached`, then poll |
| n/a | `instances stop` | `brev stop NAME` |
| n/a | `gcloud compute ssh --dry-run` | Alias in `~/.brev/ssh_config`, via `brev refresh` |
| n/a | Spot detection | Not applicable; docs are silent on spot |

## 3. Configuration

```toml
provider = "brev"

[run]
app_name = "my-training"
gpu = "T4"                    # asserted against the instance: "", T4, A100:2, H100:8
timeout_seconds = 3600

[brev]
instance = "skyrun-box"       # required
# org = "my-org"              # default: the active org
start = "if-stopped"          # or "never"
stop_after = "never"          # or "if-started" / "always" (after download)
# ssh_flags = []
# remote_root = "~/.skyrun"
# secrets = { HF_TOKEN = "hf-token" }   # env var = Brev secret name
# concurrent_runs = false
# brev = "brev"
```

`validate_brev` runs only for `provider == "brev"`, mirroring `validate_gcp`:

- `instance` is required and matches `[A-Za-z0-9][A-Za-z0-9_.-]*`, so it cannot be read as a flag.
- `start` and `stop_after` take only the listed values; `concurrent_runs` is a bool.
- `ssh_flags`, `remote_root`, and `brev` follow the `[gcp]` rules.
- `secrets` maps valid variable names to plain Brev secret names.
- `image.base_image` is rejected, with a hint to use `brev create --container-image`.
- `run.app_name` must be a plain name.
- **New compared with GCP:** `concurrent_runs = true` with `stop_after` other than `"never"` is
  rejected, because stopping would kill the other runs.

Skyrun's default `run.gpu` is `T4`, so a CPU instance needs `gpu = ""`. The mismatch error says so.

## 4. Connection model: `brev` controls, ssh carries

`brev refresh` writes aliases to `~/.brev/ssh_config`. Skyrun runs it only if the alias is missing
or Skyrun just started the instance, then uses:

```text
ssh -F ~/.brev/ssh_config  <gcp.Machine._options()>
    -o RequestTTY=no -o ForwardAgent=no -o AddKeysToAgent=no  <instance>
```

| Brev's generated setting **[measured]** | Problem | Skyrun's override |
|---|---|---|
| `RequestTTY yes` | Corrupts framed binary streams | `-T`, `RequestTTY=no` |
| `ForwardAgent yes` | Exposes your ssh agent to the instance | `ForwardAgent=no` |
| `AddKeysToAgent yes` | Alters your agent | `AddKeysToAgent=no` |
| Shared `ControlPath` | Not private to the run | `_options()` private socket, with Azure's short-path logic |

A new connection takes 2.2–2.5 s through a relay (`global.prd.ga.run.brev.nvidia.com`), so
multiplexing matters. The `<name>-host` alias and `brev exec --host` both failed from this client
**[measured]**, so only the main alias is used. Brev's stanza also disables host-key checking
(§16).

**Why not `brev exec` and `brev copy`:**

| Property **[measured]** | `brev exec` | `ssh -F` |
|---|---|---|
| Remote `exit 7` | CLI exits 1 | Exits 7 |
| stdin | Silently dropped | Works |
| stdout | Instance name appended | Clean |
| Inherited stdin | Hung over 5 minutes once | No hang observed |
| 64 MiB binary | Not usable | Hash-identical; 12.1 s up, 9.8 s down |

**`brev` CLI discipline.** Every call uses `stdin=DEVNULL`, `start_new_session=True`, and a timeout,
and adds `--org` when set. Exit 1 can arrive with an empty message, so errors report the command
and exit code. `ls --json` returned `{"workspaces": null}` when empty and empty output once **[measured]**, so
unparsable output is retried.

## 5. Run lifecycle

`BrevProvider.run` is inherited from `GcpProvider`.

1. **Validate** configuration locally, before any `brev` call.
2. **`ensure_running`**: read the state from `brev ls --json` (skipped while already connected), and
   act on it:

   | State | Action |
   |---|---|
   | `RUNNING` or `UNHEALTHY`, `COMPLETED`, `READY` | Continue; ssh decides |
   | `STOPPED`, `start = "if-stopped"` | `brev start NAME --detached`; `started = True`; wait |
   | `STOPPED`, `start = "never"` | `ProviderError` naming `brev start NAME` |
   | `DEPLOYING`, `STARTING`, `RUNNING`, `UNHEALTHY`, shell not ready | Wait: all occur normally during boot and restart **[measured]** |
   | `STOPPING` | Wait for `STOPPED`, then apply the rows above |
   | Not listed | `ConfigError`: `no Brev instance "x"; create it: brev create x --type ...` |
   | Anything else, including `DELETING` | `ProviderError` showing the state |

   Readiness uses `status`, `build_status`, and `shell_status`, not `health_status`, which can
   read `UNAVAILABLE` on a usable instance **[measured]**. `brev create` exits 0 before the instance is
   usable **[measured]**, so waiting here lets `brev create X && skyrun run` work. A brand-new
   instance can need up to 9.7 minutes **[measured]**, above the 600 s default of
   `run.startup_timeout_seconds`, so this wait uses its own limit of 1200 s.

   `brev start` is called **only** after `ls` shows `STOPPED`, because its argument can also create
   a workspace from a URL **[docs]**.
3. **`connect`**: refresh if needed, then `ssh true`, up to 24 attempts 5 s apart.
4. **Probe** in one ssh call: runtime and env markers, GPU names, existing blobs, and whether a
   Compose project is running (§11).
5. **GPU check**, §5.1.
6. **Install runtime** when its hash is absent.
7. **Build the environment** when its hash is absent.
8. **Upload missing blobs**, verifying each SHA-256 on arrival.
9. **Write secrets**, §5.4.
10. **Launch** `skyrun.remote.brev_vm`, then write `call.json` with
    `brev:<org>/<name>/<run_id>`.
11. **Follow** with `Attachment` and `wait_for_result`, as on GCP.
12. **Download** artifacts, then apply `stop_after` (§7).

### 5.1 GPU check

`run.gpu` is an assertion about your instance, checked with `nvidia-smi` names and count using
Azure's word-boundary match, so `T4` does not match `T4g`. Brev's container mode provides `nvidia-smi` and
driver libraries in a plain image: `python:3.11-slim` reported `Tesla T4` **[measured]**.

`nvidia-smi` exists on CPU VM instances too and prints its failure text on **stdout** **[measured]**.
So the probe reports names only when the command succeeds:

```sh
names=$(nvidia-smi --query-gpu=name --format=csv,noheader 2>/dev/null) && printf '%s\n' "$names" | sed 's/^/gpu=/'
```

### 5.2 The environment

Identical to GCP: `environment_hash` and `environment_script`, with a pinned uv under
`remote_root`, plus Azure's `APT_WAIT` prefix. Brev adds `git`, `curl`, `sudo`, and `flock` to
single-container images. `fuser` is absent in `python:3.11-slim` **[measured]**, which makes the apt wait a no-op.

### 5.3 The detached runner and live channel

`remote/vm.py` is used unchanged: detached runner, `commands` file, framed `attach`, `cancel`, and
the VM lock. Its GCE preemption watcher ran harmlessly on Brev **[measured]**, and it returns
silently where the metadata URL is unavailable.

`remote/brev_vm.py` follows `remote/azure_vm.py`: only `launch` and `runner` differ. `was_preempted`
returns `False`. If the instance disappears, the existing `runner_lost` and "reattach" paths apply,
and `skyrun attach` reports the real state through `ensure_running`.

### 5.4 Secrets

GCP and Azure read secrets on the VM using its identity. A Brev instance has no such identity, and
a personal, org-scoped API key **[docs]** on the instance would give workloads control of your other
instances. Brev's own delivery goes through Launchables **[docs]**, which `brev create --type` does not
use, and nothing is injected automatically: a sentinel secret appeared in neither the environment
nor the searched filesystem **[measured]**. So the client delivers them:

```bash
brev secrets create --name hf-token     # reads the value from stdin
```

1. For each `brev.secrets` entry, capture `brev secrets get-value --name NAME` into memory. Output
   was byte-exact **[measured]**.
2. **Check the exit code and retry up to 3 times.** One call failed with
   `unavailable: unexpected EOF`, and a naive shell pipe then wrote an empty file **[measured]**. A
   persistent failure raises before launch.
3. Send values over ssh stdin to `<root>/<app>/secrets/<run_id>` under `umask 077`.
   `vm.launch` must create `runs/<run_id>/` itself, so the file lives outside it.
4. `brev_vm.runner` reads the file, **deletes it**, and updates its environment before `vm.runner`.
   A failure writes a normal failed `result.json`, as on Azure.

Values never enter `spec`, which is copied to `submitted.json`, `spec.json`, and `result.json`.
Unlike on GCP, values do pass through your machine.

## 6. Stop, detach, reattach, continue

Unchanged from GCP.

| Event | Result |
|---|---|
| Ctrl-C ×1 / ×2 / ×3 | Graceful SIGINT with grace period / forced kill / emergency cancel |
| Client killed, laptop sleeps, network drops | The run continues. Short drops reconnect; otherwise `skyrun attach RUN_ID` |
| Second run while one is active | Refused ("VM busy"), unless `concurrent_runs = true` |
| Instance stopped or deleted mid-run | `runner_lost` error, or a reattach message; `attach` reports the state |

**Billing consequence.** `stop_after` runs on the client. If the client never returns, the instance
keeps billing after the run ends, because Brev documents no TTL or idle shutdown. A guest `poweroff`
is not a substitute: it showed `UNHEALTHY`, never `STOPPED`, for at least 150 s **[measured]**. Run
`skyrun attach RUN_ID`, or `brev stop NAME`, to end it. `docs/brev.md` must say this prominently.

## 7. Download and recovery

As on GCP: `tar` over ssh into `extract_artifacts`, which rejects links, traversal, and metadata
collisions. `_finish` then applies `stop_after`, with two additions for Brev:

- **Do not stop a busy instance.** A separate `skyrun download` could otherwise stop an instance while another
  run holds it. `_finish` first runs `flock -n "$R/lock" true`; if the lock is held, it prints
  that the instance is still in use and skips the stop.
- **A failed stop warns; it does not fail the run.** Roughly one GPU type in five is not stoppable
  **[measured]**, and the run has already succeeded. The warning says the instance is still billing.

`skyrun download RUN_ID` on a stopped instance starts it (if allowed), downloads, and stops it again
under `if-started` or `always`. Artifacts already downloaded remain local whatever happens to the instance.

## 8. Bidirectional sync

Unchanged: `collect_sync` on the instance and `apply_sync` locally. Bidirectional files round-tripped
correctly **[measured]**.

## 9. The disk as a cache

This section takes the place of GCP's Spot section. Brev has no volume independent of an instance in
the CLI help or the docs read, so the instance's disk plays the role of Modal's Volumes.

### 9.1 What is cached

```text
~/.skyrun/uv/<version>/            pinned uv
~/.skyrun/runtime/<hash>/          Skyrun's remote module
~/.skyrun/envs/<hash>/             uv environments, one per dependency set
~/.skyrun/<app>/source/blobs/      source, by content hash
~/.skyrun/<app>/cache/             HF_HOME, TORCH_HOME, XDG_CACHE_HOME
~/.skyrun/<app>/artifacts/runs/    outputs, _runner/, _sync/ per run
~/.skyrun/<app>/runs/<run-id>/     control files
```

The workload needs no change: `HF_HOME`, `TORCH_HOME`, and `XDG_CACHE_HOME` already point at the cache,
so `from_pretrained` downloads once per instance.

### 9.2 What survives

A real sequence (run, run, `brev stop`, `brev start`, run) on `n2d-standard-2`, in both container
and VM mode **[measured]**:

| Check on the run after restart | Result |
|---|---|
| Environment rebuilt? | No; `Preparing VM environment` did not appear |
| Source re-uploaded? | No; `uploaded 0 new content blobs` |
| `HF_HOME` file from the first run | Found |
| Earlier runs' artifacts | Still on disk |
| Total time of the run | 5 s (container), 6 s (VM) |
| Stop, then restart to usable ssh | 57 s, then 61 s (container) or 91 s (VM) |

The T4 container restarted to usable ssh in 82 s and kept its files, but no skyrun run was repeated after
that restart.

| Event | Skyrun's cache | Files elsewhere in a single container | Running processes |
|---|---|---|---|
| Run ends | Kept | Kept | Workload stops |
| `brev stop` then start | Kept | Kept, including `/tmp` and `apt`/`pip` installs **[measured]** | Lost |
| `brev delete` | **Lost** **[docs]** | **Lost** | Lost |
| Restart fails for capacity | Inaccessible until it succeeds **[docs]** | Same | n/a |

`brev reset` returned `Not Found` on a single-container instance **[measured]**, so it is not part of this design.

### 9.3 Which mode

| | Single container (**recommended**) | VM (default mode) | Compose |
|---|---|---|---|
| Flag | `--mode container --container-image X` | none | `--mode compose --compose-file F` |
| ssh lands | In your image | Ubuntu 22.04 host | **Host, not your container** |
| User, home | `root`, `/root` | `ubuntu`, `/home/ubuntu` | `ubuntu`, `/home/ubuntu` |
| Whole filesystem kept on stop | Yes | Not `/tmp` | Container layer is **lost**; recreated on start |
| GPU | Automatic **[measured]** | Automatic **[measured]** | **[unverified]** |
| Skyrun works unchanged | Yes **[measured]** | Yes **[measured]** | Runs on the host (§11) |

Single-container mode is recommended because you choose the OS and everything persists. Brev replaces the
image's entrypoint with `sleep infinity` **[measured]**, which suits Skyrun, since it starts its own runner.
Do not rely on your image's entrypoint.

### 9.4 Stop policy

| Setting | Use it when | Trade-off |
|---|---|---|
| `stop_after = "always"` | Occasional runs; safest for cost | 1–1.5 min restart before each run |
| `stop_after = "if-started"` | You sometimes keep the instance up on purpose | Stops only what Skyrun started |
| `stop_after = "never"` | Active iteration | 5 s reruns; **bills until you run `brev stop`** |

### 9.5 Cost and capacity

| State | Cost |
|---|---|
| Running | Compute plus disk, for example about $0.53/hour for `n1-standard-2` + T4 **[measured catalog]** |
| Stopped | No compute; storage may apply **[docs]** |
| Deleted | Nothing **[docs]** |

The catalog lists $0.15/GB/month for GCP-backed disks. Which size is billed is unknown: `target_disk_gb` lists 10,
while `df` shows 125 G **[measured]**. A stopped instance may therefore cost about $1.50–$19/month **[unverified]**.
At the top of that range, keeping a stopped T4 costs more than one cold start after a few hours, but a cold start also
costs 5–10 minutes of waiting plus env and model downloads. Keep it while the work is active, and delete
it when the project goes quiet.

Practical guidance for `docs/brev.md`:

- **Pick a stoppable type**, because restart is what makes this work: `brev search gpu --gpu-name T4 --stoppable --wide`.
  Check `ARCH` (`T4g` is arm64) and allow for 1–1.5 GiB of RAM used by Brev's agents **[measured]**.
- **If a restart fails for capacity,** wait and retry. A stopped instance cannot change GPU type **[docs]**.
  The fallback is `brev delete`, then `brev create`, followed by one cold run. Anything not yet downloaded is lost.
- **Keep large files out of `output_dirs`.** They download on every run, and the relay measured about 5–6 MiB/s from
  this client, so 1 GiB takes about 3 minutes. Model downloads into `HF_HOME` stay on the instance, at 42–221 MB/s
  **[measured]**.
- **Watch the disk.** Skyrun never deletes anything. Remove old runs with `rm -rf ~/.skyrun/<app>/artifacts/runs/<run-id>`.
- **Use a different `run.app_name` per project** to separate caches on a shared instance.

## 10. Preflight checks and messages

| Condition | Message |
|---|---|
| `brev` not found | `Brev CLI not found; install it or set brev.brev` |
| Not logged in, or `ls` fails | `brev ls failed: <detail>; try: brev login` |
| Instance not listed | `no Brev instance "x" in this org; create it: brev create x --type ...` |
| Stopped, `start = "never"` | `instance x is STOPPED; start it: brev start x` |
| Boot does not finish | `instance x did not become ready in 1200 s (last state: ...)` |
| ssh fails | `cannot reach x over ssh: <detail>. Try: brev refresh; brev shell x` |
| GPU mismatch | `run.gpu T4 does not match x (<type>: <found>); use gpu = "" for no GPU` |
| Secret unreadable | `cannot read Brev secret NAME: <detail>; check: brev secrets ls` |
| `brev stop` fails | `could not stop x; IT IS STILL BILLING. Run: brev stop x` |
| Compose project found | `x runs Compose: Skyrun runs on the host, not in your services` |

## 11. Platform notes

- **Hosts.** Everything measured was GCP-backed x86-64. Other Brev clouds are **[unverified]**, and Brev's docs promise
  persistence only for `/home/ubuntu/workspace` on VM instances. If another cloud loses home on stop, the workaround
  is `remote_root = "~/workspace/.skyrun"`.
- **Compose.** It is not supported as a target for workloads. ssh lands on the host, so Skyrun would run beside your
  services and not inside them. Its volumes do work as ordinary Compose volumes: named and bind mounts survived both stop/start and `compose
  down`/`up`, and relative paths resolve under `/home/ubuntu/workspace` **[measured]**.
- **Isolation.** A single container gets the Docker socket, `CAP_SYS_ADMIN`, `CAP_NET_ADMIN`, and `/dev/net/tun`
  **[measured]**. Treat root in the container as root on the VM.
- **Platform agents.** Instances run monitoring and security agents, including `falcon-sensor` and `netbird`
  **[measured]**. Treat source and secrets as visible to the platform.
- **Container limits.** There are no CPU or memory cgroup limits, and `/dev/shm` is 8 GB in a single container **[measured]**.
- **Local side effects of Brev's CLI.** It creates `~/.ssh/config` with an `Include`, `~/.brev/brev.pem`, and a `cloudflared` binary
  **[measured]**. Skyrun's `-F` means it does not depend on that `Include`.
- **Network.** Containers and hosts measured the same. Speed varies with location, and `brev create` has no region flag:
  Hugging Face was 42–47 MB/s on instances in India and 221 MB/s on the T4 **[measured]**. Parallel streams reached 172–175 MB/s
  where a single stream gave about 45.

## 12. User setup (out of Skyrun's scope, documented in `docs/brev.md`)

```bash
brev login
brev search gpu --gpu-name T4 --stoppable --wide
brev create skyrun-box --type n1-standard-2:nvidia-tesla-t4:1 \
  --mode container --container-image python:3.11-slim
printf '%s' "$HF_TOKEN" | brev secrets create --name hf-token    # optional
pip install 'skyrun[brev]'
```

## 13. Code layout

```text
src/skyrun/providers/brev.py     Machine, Attachment, BrevProvider, check_gpu
src/skyrun/remote/brev_vm.py     launch and runner wrappers: secret intake, then vm.runner
tests/test_brev.py               offline tests
docs/brev.md                     user guide
```

- `Machine(gcp.Machine)` replaces `__init__`, `describe`, `ensure_running`, `connect`, and `was_preempted`, and
  adds `brev()`. It inherits the ssh plumbing.
- `Attachment(gcp.Attachment)` only rewrites `object_id`.
- `BrevProvider(gcp.GcpProvider)` sets `section = "brev"` and overrides `_machine`, `_run`, `attach`, `stop`, `download`,
  and `_finish`, because the GCP versions read `config["gcp"]`. It inherits `run`, `_connected`, and `_follow`.
- This repeats Azure's trade-off: a further copy of about 110 lines of orchestration in exchange for not touching `gcp.py`.
  Merging the three VM providers is a separate follow-up.

## 14. Changes to existing files (all additive), and the no-breakage gate

| File | Change |
|---|---|
| `providers/__init__.py` | One `brev` branch in `get_provider` |
| `config.py` | `DEFAULTS["brev"]`, `validate_brev`, one dispatch line |
| `cli.py` | Add `brev` to the `--attach` and `--stop` help text |
| `pyproject.toml` | `brev = []`, keyword |
| `tools/check_dist.py` | Require `providers/brev.py` and `remote/brev_vm.py` |
| `README`, `docs/architecture.md`, `docs/configuration.md`, `CHANGELOG` | Mention the provider |

**Gate:** `git diff main --stat` shows no change to the files listed in §1, and the existing tests pass unedited.

## 15. Test plan

**Offline, `tests/test_brev.py`**, in the style of `tests/test_azure.py`: a fake `brev`, plus `UV` and `CHECKPOINT_ON_STOP`
from `tests/test_gcp.py`. The `SSH` stub there does not parse `-F`, so `test_brev.py` adapts its own copy with
`SSH.replace('{"-o", "-i"}', '{"-o", "-i", "-F"}')`. The fake reproduces the measured quirks: `null` workspaces, empty `ls` output,
`Ready` before the build ends, transitional `UNHEALTHY`, and silent failures.

- Run, cached rerun (no env build, 0 blobs), sync, Ctrl-C, attach, stop, lost connection.
- Stopped instance started and stopped under each `stop_after`; `start = "never"`.
- Waiting through boot states; timeout on a stuck `UNHEALTHY`.
- `brev stop` failure warns; a held lock skips the stop.
- `concurrent_runs` with `stop_after` is rejected.
- `create`, `delete`, and `exec` are never called.
- `get-value` failure retries; a sentinel secret is in no run file on either side.
- CPU `nvidia-smi` failure text is not treated as a GPU name.

**Live smoke,** gated by `SKYRUN_TEST_BREV=1` because it incurs charges. On one disposable container instance using the real provider:
cold run, stop, restart, warm run, Ctrl-C ×1/×2/×3, attach after killing the client, `skyrun stop`, a dropped connection, a run of
at least 30 minutes through the relay, a real secret, and a PyTorch tensor on the GPU.

## 16. Open questions

| # | Question | How to settle | Blocks |
|---|---|---|---|
| 1 | Is billing per second or hourly, and what disk size is billed when stopped? | Console billing, or Brev support | Cost guidance in §9.5 |
| 2 | Do other Brev clouds behave the same on user, home, relay, and persistence? | One probe each on AWS and a Shadeform type | Claiming support beyond GCP-backed types |
| 3 | Can host keys be pinned through the shared relay name, using `accept-new` and a per-instance known-hosts file? | Spike | ssh hardening |
| 4 | How large and slow is a real PyTorch environment, and does a real skyrun run work after a GPU restart? | Live smoke | Docs |
| 5 | Is there an API for volumes? The CLI binary contains `volumes` and `mount_path`, but no flag exposes them. | Ask Brev | A future cache that outlives an instance |

The implementation notes at the top list what was and was not validated live.

## Appendix: measurements

Brev CLI v0.6.337, a few samples each, all GCP-backed: indicative, not benchmarks.

| Operation | Result |
|---|---|
| `create` to usable ssh: CPU, single container | 328–582 s |
| `create` to usable ssh: CPU, Compose | 294–316 s |
| `create` to usable ssh: CPU, VM | 357 s |
| `create` to usable ssh: T4, VM / single container | 470 s / 553 s |
| `create --detached` returns | 6–7 s |
| `stop` to `STOPPED` | 51–164 s |
| `start` to usable ssh: CPU / T4 single container | 51–91 s / 82 s |
| `delete` to gone from `ls` | 40–119 s |
| skyrun overhead: first run / warm / warm after restart | 9–14 s / 5–6 s / 5–6 s |
| New ssh connection through the relay | 2.2–2.5 s |
| 64 MiB through the relay | 12.1 s up, 9.8 s down |
| Hugging Face, single stream / 4 streams | 42–221 MB/s / 172–175 MB/s |
| PyTorch CDN | 16–17 MB/s in India, 210 MB/s on the T4 |
| Upload (Cloudflare) | 63–66 MB/s; 19–96 MB/s on the T4 |
| Disk write, 1 GiB with fsync | 164–185 MB/s |
| Disk | 125 G on all types tested |
| Idle memory used by Brev agents | 0.8–1.5 GiB |

Sources: [GPU instances](https://docs.nvidia.com/brev/concepts/gpu-instances.md),
[Instance management](https://docs.nvidia.com/brev/cli/instance-management.md),
[Secrets](https://docs.nvidia.com/brev/guides/secrets.md),
[Launchables](https://docs.nvidia.com/brev/concepts/launchables.md),
[Custom containers](https://docs.nvidia.com/brev/guides/development-tools/custom-containers.md),
[Connectivity](https://docs.nvidia.com/brev/cli/connectivity).
