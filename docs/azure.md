# Azure (Virtual Machines)

`provider = "azure"` runs your project on an Azure VM that **you** create and own.
Azure support in the community version is a preview of the Enterprise version.
Skyrun drives the VM with the `az` CLI and plain ssh. The experience is the same
as on Modal and GCP: frozen source upload, live terminal output (including tqdm
bars), three-level Ctrl-C, `runs/<run-id>/`, `skyrun download`, and optional
bidirectional sync. As on GCP, the run keeps going if your client disconnects,
and you can reattach later.

Skyrun never creates VMs, disks, networks, vaults, or role assignments. It can
start a deallocated VM before a run and deallocate it afterwards, if configured.
Everything else stays in the Portal or `az`.

## One-time setup (yours, outside Skyrun)

```bash
az login
az group create -n skyrun-rg -l swedencentral
az vm create -g skyrun-rg -n skyrun-box --image Ubuntu2404 --size Standard_D2as_v5 \
  --os-disk-size-gb 128 --admin-username azureuser \
  --ssh-key-values ~/.ssh/id_ed25519.pub --assign-identity --public-ip-sku Standard
ssh azureuser@$(az vm show -d -g skyrun-rg -n skyrun-box --query publicIps -o tsv) true
```

- **Disk:** use 128 GB or more. The default 30 GB disk (P4) is rated at only
  25 MB/s, and a PyTorch environment alone is about 5 GB.
- **Region or size refused:** errors such as "not accepting new customers" or
  `SkuNotAvailable` mean that region or size has no capacity for your
  subscription. Try another region or size.
- **GPU:** pick a GPU size (for example `Standard_NC4as_T4_v3`, which needs GPU
  quota) and an image with the NVIDIA driver.

Requirements on the VM: Linux with `sh`, `tar`, GNU coreutils/findutils, `flock`,
and internet access. Ubuntu 24.04 has all of them. Skyrun installs its own
pinned [uv](https://docs.astral.sh/uv/) (currently 0.13.8) under
`remote_root/uv/<version>/`. Missing `image.apt_packages` are installed with
passwordless `sudo`. If `unattended-upgrades` holds the apt lock after boot,
Skyrun waits up to 5 minutes.

## Configuration

```toml
provider = "azure"

[run]
app_name = "my-training"
gpu = ""                    # no GPU; or T4, A100:2, H100:8 (checked against the VM)
timeout_seconds = 3600

[azure]
instance = "skyrun-box"              # required
resource_group = "skyrun-rg"         # required
# subscription = "..."               # default: the az CLI's current subscription
start = "if-stopped"                 # or "never"
stop_after = "never"                 # or "if-started" / "always" (deallocates, after download)
# address = "public"                 # or "private" (VPN or peered network)
# user = "azureuser"                 # default: the VM's admin user
# ssh_flags = ["-i", "~/.ssh/skyrun"]
# remote_root = "~/.skyrun"
# secrets = { HF_TOKEN = "my-vault/hf-token" }   # Key Vault vault/secret[/version]
# concurrent_runs = false
# provisioning = "any"               # or "spot" / "standard"
# preemption_grace_seconds = 10      # at most 12 (see Spot below)
# az = "az"
```

- **`run.gpu`** is not a request: the VM has whatever GPUs its size has. Skyrun
  checks `run.gpu` against `nvidia-smi` and refuses to run on a mismatch. `""`
  runs on any VM. The default is `T4`, so set `gpu = ""` on a VM without GPUs.
- **`run.cpu` and `run.memory_mib`** are ignored for VMs. `image.base_image` is
  rejected, because the VM's image is the base.
- **`[image]`** becomes a cached `uv` environment on the VM, one per dependency
  set, exactly as on GCP.
- **`secrets`** are read on the VM through its managed identity, so values never
  pass through your machine and never land in run records. Grant the VM's
  identity `Key Vault Secrets User` on the vault. Role assignments can take a
  few minutes to apply, and until then Skyrun reports HTTP 403.

## Commands

```bash
skyrun run -- python train.py          # same as on Modal and GCP
skyrun attach RUN_ID                   # reconnect, follow to the end, download + sync
skyrun stop RUN_ID [--force]           # graceful (or forced) stop from any terminal
skyrun download RUN_ID [--sync]        # recover files; starts the VM if allowed
```

| Event | Result |
|---|---|
| Ctrl-C ×1 / ×2 / ×3 | Graceful SIGINT with grace period / forced kill / emergency cancel. Same as Modal |
| Client killed, laptop sleeps, network drops | The run continues on the VM. Short drops reconnect automatically; otherwise run `skyrun attach RUN_ID` |
| Second run while one is active | Refused ("VM busy"), unless `concurrent_runs = true` |
| Spot eviction | See below. Status `preempted`, exit 1 |

## Spot VMs

Azure's eviction notice is short. In testing, the event gave 14 s before
`NotBefore`, and the VM was powered off about 6 s after that. Skyrun acts on the
event at once: SIGINT to your workload, a forced stop after
`preemption_grace_seconds` (10 s by default), then it commits saved files. After
an eviction, recover with `skyrun download` and rerun to resume from your
checkpoints.

- **Save checkpoints periodically on Spot.** The save on eviction is best
  effort.
- **Notices start about a minute after boot:** Azure takes about 55 s to answer
  the first Scheduled Events request, so an eviction in the first minute can't
  be seen in time.
- **Use eviction policy `Deallocate`.** With `Delete`, the VM and every unsaved
  artifact are gone.

## Connection

Skyrun reads the VM's IP and admin user with one `az vm show` call (1–2 s), then
runs plain ssh over one shared connection, so each VM command takes about 0.2 s.
Your own ssh key is used, from the agent, `~/.ssh`, or `-i` in `ssh_flags`.
Host keys are recorded under the VM's ID rather than its IP, so a changed IP
doesn't cause a host-key warning. A new VM is trusted on first connect.

## On the VM

The layout under `remote_root` is the same as on GCP; see [gcp.md](gcp.md#on-the-vm).
Artifacts live on the VM disk and survive deallocation, but not VM deletion.

## Costs

A running VM is billed whether or not a run is active. A deallocated VM costs only
its disk and public IP. `stop_after` always **deallocates**, because a merely
stopped Azure VM still bills compute. Use `stop_after = "if-started"` or
`"always"`, or a Spot VM, to bound idle time. It applies after a download and skips a VM
that another run is using, except with `concurrent_runs = true`, where it cannot tell.
