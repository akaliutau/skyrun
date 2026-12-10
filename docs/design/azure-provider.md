# Design: Azure provider on Azure VMs (`provider = "azure"`)

How the provider works and why. The user guide is [docs/azure.md](../azure.md), and the
module layout is in [architecture.md](../architecture.md). Checked against Azure CLI
2.94.1, OpenSSH 9.6, and Ubuntu 24.04 on `Standard_B2s_v2` (regular and Spot).

Azure support ships in the community version as a preview of the Enterprise
version. It follows the GCP provider ([gcp-provider.md](gcp-provider.md)) as
closely as possible: a VM the user already owns, driven by the provider's CLI
(`az`) for control and plain multiplexed ssh for everything on the VM.

## 1. Concept mapping from GCP

| GCP | Azure | Notes |
|---|---|---|
| `gcp.instance`, `zone`, `project` | `azure.instance`, `resource_group`, `subscription` | A VM is addressed by resource group and name |
| `gcloud compute instances describe` | `az vm show -d` | One call returns the power state, IPs, admin user, priority, and eviction policy |
| `instances start` | `az vm start` | |
| `instances stop` | `az vm deallocate --no-wait` | `az vm stop` keeps billing compute, so Skyrun never uses it |
| Status `TERMINATED` | Power state `VM deallocated` or `VM stopped` | Both count as "stopped" for `start = "if-stopped"` |
| `gcloud compute ssh --dry-run` resolves the ssh argv | Built from `az vm show -d`: `adminUsername@publicIps` (or `privateIps`) | §3 |
| `tunnel_through_iap`, `internal_ip` | `address = "public"` or `"private"` | |
| Spot: `scheduling.provisioningModel`, `instanceTerminationAction` | `priority == "Spot"`, `evictionPolicy` (`Deallocate` or `Delete`) | A regular VM reports `priority: null` (az) or `""` (IMDS), never `"Regular"` |
| Preemption notice: GCE metadata `preempted` long-poll | IMDS Scheduled Events, `Preempt` event, polled | Measured notice: **14 s**, not 30 s (§5) |
| `was_preempted`: `operations list` | Spot VM no longer running, or gone | The activity log has no usable eviction record (§5.4) |
| Secrets: Secret Manager via `gcloud` on the VM | Key Vault via the VM's managed identity (IMDS token and REST, standard library only) | §6 |
| GPU check: `guestAccelerators` | `nvidia-smi` names and count | §7 |
| `gcp.gcloud` | `azure.az` | |

Shared without changes: the remote layout under `remote_root`, the uv
environment (`environment_hash` and `environment_script` from `providers/vm.py`), the
content-addressed blob cache, `materialize_source` and `run_workload`, the
`attach` frame protocol and its `Attachment` reader, `cancel`, artifact export
and `extract_artifacts`, and `apply_sync`.

## 2. Configuration

```toml
provider = "azure"

[run]
gpu = ""                      # no GPU; or T4, A100:2, H100:8 (checked against the VM)
timeout_seconds = 3600

[azure]
instance = "skyrun-box"       # required: an existing VM
resource_group = "skyrun-rg"  # required
# subscription = "..."        # default: the az CLI's current subscription
start = "if-stopped"          # or "never"
stop_after = "never"          # or "if-started" / "always" (deallocates, after download)
# address = "public"          # or "private" (VPN or peered network)
# user = "azureuser"          # default: the VM's adminUsername
# ssh_flags = ["-i", "~/.ssh/skyrun"]
# remote_root = "~/.skyrun"
# secrets = { HF_TOKEN = "my-vault/hf-token" }   # vault/name[/version]
# concurrent_runs = false
# provisioning = "any"        # or "spot" / "standard"
# preemption_grace_seconds = 10   # max 12; Azure gives only ~14 s notice (§5)
# az = "az"
```

Validation, only when `provider = "azure"`:

- `instance` matches Azure VM naming: 1–64 characters, letters, digits, `-`,
  `_`, `.`.
- `resource_group` is 1–90 characters of letters, digits, `-`, `_`, `.`, `(`,
  `)`, and does not end in `.`.
- `subscription`, if set, is a GUID or a name.
- `start`, `stop_after`, `address`, and `provisioning` take only the listed
  values. `concurrent_runs` is a bool.
- `ssh_flags`, `remote_root`, and `az` follow the same rules as `[gcp]`.
- `preemption_grace_seconds` is a positive integer of at most **12**, not 28
  as for GCP, because of the measured eviction timing (§5.2). The default is
  10.
- Each `secrets` value is `vault/name` or `vault/name/version`.
- `image.base_image` is rejected, and `run.app_name` must be a plain name, as
  for GCP.

### 2.1 `run.gpu = ""` means no GPU (all providers)

The empty string is the documented way to say "no GPU":

```toml
[run]
gpu = ""
```

```bash
skyrun run --gpu "" -- python main.py
```

`make_spec` sets `gpu_request` to `None` for `""`, `cpu`, or `none`, and every provider
treats that as no GPU.

## 3. Connection model: `az` controls, ssh carries

`azure.Machine` implements the abstract `Machine` in `providers/vm.py`: it describes,
starts, and connects to the VM, and inherits the ssh methods. While the connection from a
run is still open, it skips `az vm show`, so the download after a run costs no extra call.

### 3.1 `az` calls

```
az vm show -d -g RG -n NAME --only-show-errors --output json [--subscription=S]
```

Every call runs with `AZURE_CORE_NO_COLOR=1`, `AZURE_CORE_COLLECT_TELEMETRY=0`,
`start_new_session=True`, and captured output. If `az` is missing, the error is `ConfigError("Azure CLI not found;
install az or set azure.az")`. Other failures become `ProviderError` with the
last 800 characters of stderr.

`az vm show -d` measured 1.6–2.3 s per call, so a warm run (VM already
running) makes **one** `az` call. A cold run makes three: show, start (12 s),
show. The rest of the work runs over the multiplexed ssh connection.

Only the last 800 characters of `az` stderr are ever shown. az 2.94.1 crashed
with a Python traceback (`RuntimeError: The content for this response was
already consumed`) while reporting a failed deployment, and the useful line
was elsewhere in its output. The errors Skyrun can actually hit (`vm show`,
`start`, `deallocate`) report normally.

### 3.2 ssh argv

From `az vm show -d`:

```
ssh -o HostKeyAlias=skyrun-azure-<vmId> -o StrictHostKeyChecking=accept-new
    -T -o BatchMode=yes -o ControlMaster=auto -o ControlPath=<tmp>/%C
    -o ControlPersist=60 -o ServerAliveInterval=15 -o ConnectTimeout=20
    -o LogLevel=ERROR <ssh_flags...> <user>@<publicIps | privateIps>
```

- **`HostKeyAlias` uses the VM's `vmId`**, so `known_hosts` is keyed by the VM
  and not by its IP. A dynamic public IP changes after every deallocate. With
  the alias, a new IP does not trigger a host-key warning, and a different VM
  that later gets the old IP is not trusted by mistake.
- **`accept-new`** trusts a VM on first contact, which is the same trust model
  as `gcloud`'s first `compute ssh`.
- **Keys** are the user's own: the ssh agent, `~/.ssh/id_*`, or `-i` in
  `ssh_flags`. Azure has no key-publishing step like `gcloud`'s, so there is
  no fallback mode. `connect()` retries `true` up to eight times, 5 s apart,
  while a freshly started VM boots. sshd answered 14.5 s after `az vm start`
  returned. Then it fails with the last ssh error and a hint:
  `az vm user update -g RG -n NAME -u USER --ssh-key-value ~/.ssh/id_ed25519.pub`.
- **No IP:** if `address = "public"` and the VM has no public IP, the error
  says so and suggests `address = "private"`. `publicIps` is a
  comma-separated string, and Skyrun uses the first entry.
- **IP stability:** a Standard SKU public IP, the `az vm create` default, is
  static and survived deallocate and start unchanged, as did the host key.
  `HostKeyAlias` still matters for Basic or dynamic IPs.
- **Control socket path:** like GCP, the socket directory comes from
  `tempfile.mkdtemp(prefix="skyrun-ssh-")`. OpenSSH refuses a `ControlPath`
  of 108 bytes or more, and `%C` alone is 40 characters, so a `TMPDIR` longer
  than about 50 characters breaks multiplexing. `connect()` falls back to
  `/tmp` when `TMPDIR` is that long.
- **Measured:** the first connection takes 3.25 s, and each multiplexed
  command 0.15–0.21 s round trip from the client used in the test.

## 4. Live output

Nothing in the output path is cloud-specific, so Azure reuses all of it:

1. On the VM, `remote/engine.py` runs the workload in a pseudo-terminal sized
   to the local terminal (`terminal_columns` and `terminal_rows` from the
   spec), with `TERM=xterm-256color`. tqdm draws its usual single updating
   line. Raw bytes go to `artifacts/runs/<id>/_runner/console.log`.
2. `remote/vm.py attach` tails that file every 50 ms and sends `S`, `E`, `O`,
   `R`, `X`, and `H` frames over ssh. The `S` frame carries the byte offset,
   so reconnects resume exactly where they stopped.
3. `Attachment` (in `providers/vm.py`) turns frames into the output and events
   queues. `session.wait_for_result` writes raw bytes to the terminal with an
   incremental UTF-8 decoder, so carriage returns, ANSI codes, and cursor
   moves are kept.

Ctrl-C, disconnect and reattach, and `skyrun stop` from another terminal
work exactly as on GCP, because they go through the same `commands` file and
the same `attach` and `cancel` verbs.

Checked on the live VM: a tqdm-style loop of `\r` updates with UTF-8 text
arrived over ssh byte for byte.

### 4.1 Environment build: wait for the apt lock

Ubuntu images on Azure run `unattended-upgrades`, which can hold the dpkg lock
for minutes after boot, so the apt step of the environment script would fail. Azure
prepends a bounded wait (`APT_WAIT` in `providers/vm.py`) to that script, only when `image.apt_packages` is
nonempty:

```sh
i=0; while sudo -n fuser /var/lib/dpkg/lock-frontend >/dev/null 2>&1; do
  [ $i -ge 150 ] && { echo "apt is locked by another process (unattended-upgrades?)" >&2; exit 1; }
  [ $i -eq 0 ] && echo "Waiting for apt (unattended-upgrades)..." >&2; i=$((i+1)); sleep 2; done
```

The environment script runs only when an environment is first built, so warm
runs never pay for this. Measured on a fresh VM: `apt-get update` took 10 s
and `apt-get install ffmpeg` 42 s, limited by the disk rather than the
network.

## 5. Spot VMs

### 5.1 Detect and check, never request

As with GCP, Skyrun never creates or changes the VM. Preflight reads
`priority` and `evictionPolicy`:

- `provisioning = "spot"` on a regular VM, or `"standard"` on a Spot VM,
  fails with `ConfigError`.
- On a Spot VM Skyrun prints
  `VM NAME is Spot (on eviction: Deallocate); a checkpoint gets ≤Ns`.
  With `evictionPolicy = Delete` it adds the GCP warning that eviction deletes
  the VM and its unsaved artifacts.

### 5.2 Measured eviction timeline

From `az vm simulate-eviction` on a `Standard_B2s_v2` Spot VM (policy
`Deallocate`), with a watcher polling Scheduled Events every second:

| t (s) | Event |
|---|---|
| 0 | `simulate-eviction` returns |
| +21 | The `Preempt` event first appears: `EventStatus: Scheduled`, `NotBefore` = t+35, `DurationInSeconds: -1`, `Resources: ["<vm name>"]` |
| +35 | `NotBefore` passes; the VM is still running |
| +41 | systemd shutdown sends **SIGTERM** to guest processes |
| +42 | `systemd-shutdown` sends SIGTERM to the remaining processes, then kills them; power off |
| +58 | `az` reports `VM deallocated` |

What this means for the design:

1. **The usable window is about 20 s from the event**: 14 s until `NotBefore`,
   then about 6 s more before the shutdown. That is shorter than the 30 s that
   Microsoft documents for Spot, and shorter than GCP's 30 s. The design
   assumes the measured window. Real evictions may give more.
2. **The shutdown SIGTERM is useless as a trigger.** The guest is powered off
   about 1 s later. Everything (checkpoint, artifact commit, `result.json`)
   has to finish on the Scheduled Event alone.
3. **The first Scheduled Events call took 55 s,** on both VMs tested (later
   calls take about 5 ms). Azure enables the feature on first use. An eviction
   in the first minute of a VM's first run therefore cannot be seen in time.

### 5.3 On the VM: act on the event at once

`remote/azure_vm.py runner` starts a watcher thread, then calls `vm.runner()`.

- **Watcher:** it polls
  `http://169.254.169.254/metadata/scheduledevents?api-version=2020-07-01`
  with `Metadata: true` **once per second**. It acts on the first event with
  `EventType == "Preempt"` whose `Resources` contains this VM's name (from
  IMDS `instance/compute`, read once at startup). It sends `SIGTERM` to its
  own process at once, without waiting for `NotBefore`. `vm.runner()` already
  treats `SIGTERM` as preemption: it sets the `preempted` event, sends SIGINT
  to the workload, and escalates to a kill after `preemption_grace_seconds`.
  So Azure uses the same code path as GCP. The watcher also handles `Terminate` the same way, in case a `Delete`-policy eviction
  reports that type.
- **Grace budget:** `vm.runner()` reads the grace once, from the spec, so it
  cannot follow each event's `NotBefore`. Azure sends
  `preemption_grace_seconds = min(azure.preemption_grace_seconds,
  run.shutdown_grace_seconds)`, with a default of 10 and a cap of 12. Within
  the 20 s window that leaves about 1 s for detection (the poll interval),
  10–12 s for the workload's checkpoint, and 7–9 s for `run_workload` to
  commit artifacts and write `result.json` on local disk.
- **Workload guidance** (in `docs/azure.md`): on Spot, save checkpoints
  periodically. The preemption save is best effort and gets at most
  `preemption_grace_seconds`.
- **First-call delay:** the watcher's first request starts before the
  handshake, so the 55 s delay never holds up the run. Later runs on the same
  VM boot don't pay it. The runner writes `Spot eviction notices active` to
  `runner.log` once the first call returns.
- **Startup race:** Skyrun installs its own temporary `SIGTERM` handler before
  starting the watcher. The watcher sends `SIGTERM` only after
  `signal.getsignal(SIGTERM)` shows that `vm.runner()` has installed its
  handler, so an early notice can never kill the runner with the default
  action.
- **No acknowledgement:** Skyrun never acknowledges the event
  (`StartRequests`), because that would start the eviction sooner.
- **Errors:** if IMDS cannot be reached (for example on a non-Azure host), the
  watcher returns quietly, as GCP's does. The runner itself must also be
  detached from the ssh session (`vm.launch` already uses
  `start_new_session=True` and `stdin=DEVNULL`). A test process started with
  only `nohup … &` lost its stdin and died when the session closed.

### 5.4 On the client: detection and the next step

`Machine.was_preempted()` returns `True` when the VM is Spot and
`az vm show -d` reports anything other than `VM running` (seen in order:
`VM deallocating`, then `VM deallocated`), or when the VM no longer exists
(`ResourceNotFound`, eviction policy `Delete`). Otherwise it returns `False`,
and any exception also gives `False`, as on GCP.

The power state is the only signal. The activity log recorded **no eviction
entry** within 15 minutes of the simulated eviction, so Skyrun does not query
it.

The client then writes `interrupted.json` with status `preempted` and
fails with: `VM was preempted. Files stay on its disk: 'skyrun download ID'
(starts it if azure.start = if-stopped); rerun to resume from checkpoints.`
With the `Delete` policy the files are gone. Data written before
the eviction survived it: the watcher's log was intact after a restart.

`az vm simulate-eviction -g RG -n NAME` triggers a real eviction for testing (§8).

## 6. Secrets: Key Vault through the managed identity

`[azure].secrets = { HF_TOKEN = "my-vault/hf-token" }` is sent in the spec
under `azure_secrets`, so `vm.runner()` never sees a `gcp_secrets` key. Before
it calls `vm.runner()`, `azure_vm.runner`:

1. Gets a token from IMDS:
   `GET http://169.254.169.254/metadata/identity/oauth2/token?api-version=2018-02-01&resource=https://vault.azure.net`
   with `Metadata: true`.
2. Reads each secret with
   `GET https://<vault>.vault.azure.net/secrets/<name>[/<version>]?api-version=7.4`
   and the token as a bearer header.
3. Sets `os.environ[NAME] = value`. `run_workload` copies `os.environ` into
   the workload, as on GCP.

This uses only the standard library, so the VM does not need the az CLI, and
secret values never reach the client or any run record. The user's setup
steps are: enable the VM's system-assigned identity and grant it
`Key Vault Secrets User` on the vault.

Checked live with an RBAC vault: the token took 0.35 s (valid 24 h) and the
secret read 0.23 s. Both worked on the first attempt, about 2 s after the role
assignment. A failure caused by role propagation delay returns HTTP 403, so
the error message suggests waiting a few minutes after granting the role.

If a read fails, `azure_vm.runner` writes the same failed `result.json` and
`_runner/result.json` that `vm.runner()` writes for a secret error. The
message is `cannot read secret NAME: <HTTP status and reason>`, and the value
is never logged. The client sees an ordinary failed run.

## 7. GPU assertion

As on GCP, `run.gpu` is an assertion about the VM, never a request.

- `gpu_request = None` (`""`, `cpu`, or `none`): no check.
- `TYPE[:COUNT]`: the existing probe collects `nvidia-smi` names. The check
  passes when exactly `COUNT` (default 1) devices have a name containing
  `TYPE` (case-insensitive, without a `nvidia-` prefix). `Tesla T4` matches
  `T4`, and `NVIDIA A100 80GB PCIe` matches `A100`.
- If `nvidia-smi` finds no GPUs, the error names the VM size
  (`hardwareProfile.vmSize`): `run.gpu T4 does not match VM NAME
  (Standard_B2s: no GPUs detected; if this size has GPUs, install the NVIDIA
  driver)`.

This avoids keeping a table of VM sizes. The cost is that a GPU VM without a
driver is reported as "no GPUs" rather than "driver missing". The message
covers both cases.

## 8. Live test environment (CPU)

GPU VMs were not tested.

**Region and size availability is the main setup obstacle.**
`az vm list-skus` can show a size as unrestricted in a region where
deployment then fails with `RequestDisallowedByAzure` ("the selected region is
currently not accepting new customers") or `SkuNotAvailable` (no capacity).

`docs/azure.md` explains both errors and says to try another region or size.
Skyrun never creates VMs, so these errors only appear during the user's own
setup.

Recommended VM for Skyrun, and the setup that was tested:

| Setting | Value | Why |
|---|---|---|
| Size | `Standard_B2s_v2` or `Standard_D2as_v5` (2 vCPU, 8 GiB) | Fits the quota; no temp disk on either |
| OS disk | `--os-disk-size-gb 128` or more (P10: 500 IOPS, 100 MB/s) | The default 30 GB P4 is rated at only 120 IOPS and 25 MB/s. It measured 80 MB/s write and 133 MB/s read on burst credits, and a torch environment takes 5.2 GB |
| Identity | `--assign-identity` | Key Vault secrets (§6) |
| Public IP | `--public-ip-sku Standard` | Static, so it survives deallocate |
| Image | `Ubuntu2404` | Python 3.12, curl, flock, sudo, git included; uv downloads other Python versions in about 1 s |

```bash
az group create -n skyrun-rg -l swedencentral
az vm create -g skyrun-rg -n skyrun-box --image Ubuntu2404 --size Standard_B2s_v2 \
  --os-disk-size-gb 128 --admin-username azureuser \
  --ssh-key-values ~/.ssh/id_ed25519.pub --assign-identity --public-ip-sku Standard
az vm create -g skyrun-rg -n skyrun-spot --image Ubuntu2404 --size Standard_B2s_v2 \
  --priority Spot --eviction-policy Deallocate --max-price -1 \
  --admin-username azureuser --ssh-key-values ~/.ssh/id_ed25519.pub --public-ip-sku Standard
az keyvault create -g skyrun-rg -n <unique-vault> -l swedencentral \
  --enable-rbac-authorization true --retention-days 7
# grant yourself "Key Vault Secrets Officer" and the skyrun-box identity
# "Key Vault Secrets User" on the vault
```

The two VMs together need 4 regular and 2 Spot vCPUs of quota.

Cleanup:

1. `az group delete -n skyrun-rg --yes` (took about 3 minutes).
2. `az keyvault purge -n <vault> -l swedencentral`, because a deleted vault
   stays soft-deleted and keeps its name reserved.
3. `az group delete -n NetworkWatcherRG --yes`. Azure creates this group
   automatically with the first network in a region.

Role assignments scoped to the vault were removed with it. These resources
are created only for live testing and only with explicit approval.
