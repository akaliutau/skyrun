# Google Cloud (Compute Engine VM)

`provider = "gcp"` runs your project on a Compute Engine VM that **you** create and
own. Skyrun drives it with the `gcloud` CLI and the ssh connection `gcloud` sets
up. The experience is the same as on Modal: frozen source upload, live terminal
output, three-level Ctrl-C, `runs/<run-id>/`, `skyrun download`, and optional
bidirectional sync. A VM adds one thing: the run keeps going if your client
disconnects, and you can reattach later.

Skyrun never creates VMs, buckets, secrets, or firewall rules. It can start a
stopped VM before a run and stop it afterwards, if configured. Everything else
stays in the Console or `gcloud`.

## One-time setup (yours, outside Skyrun)

```bash
gcloud services enable compute.googleapis.com
# CPU example; for a GPU add e.g. --machine-type g2-standard-4 (one L4)
# and a Deep Learning VM image with the NVIDIA driver installed.
gcloud compute instances create my-box --zone europe-west1-b \
  --machine-type e2-standard-4 --image-family debian-12 --image-project debian-cloud
gcloud compute ssh my-box --zone europe-west1-b --command true   # verify access
```

Requirements on the VM: Linux with `sh`, `tar`, GNU coreutils/findutils, `flock`,
and internet access. Skyrun installs its own pinned [uv](https://docs.astral.sh/uv/)
(currently 0.13.8) under `remote_root/uv/<version>/` and ignores any other uv on
the VM. The NVIDIA driver is needed for GPU runs. Missing
`image.apt_packages` are installed with passwordless `sudo`, if available.

## Configuration

```toml
provider = "gcp"

[run]
app_name = "my-training"
gpu = ""                    # no GPU; or L4, A100:2, H100:8 (checked against the VM)
timeout_seconds = 3600

[gcp]
instance = "my-box"                  # required
zone = "europe-west1-b"              # default: gcloud config get-value compute/zone
# project = "my-project"             # default: gcloud config get-value project
start = "if-stopped"                 # or "never"
stop_after = "never"                 # or "if-started" / "always" (after download)
# tunnel_through_iap = false
# internal_ip = false
# ssh_flags = ["-o", "Compression=yes"]   # adds options; cannot override Skyrun's own
# remote_root = "~/.skyrun"
# secrets = { HF_TOKEN = "hf-token" }   # Secret Manager name[:version]; read on the VM
# concurrent_runs = false
# provisioning = "any"               # or "spot" / "standard"
# preemption_grace_seconds = 25      # 1 to 28
# gcloud = "gcloud"
```

- **`run.gpu`** is not a request: the VM has whatever GPUs you attached. Skyrun
  checks that `run.gpu` matches them and that `nvidia-smi` works, then refuses to
  run on a mismatch. The default is `T4`, so set `gpu = ""` on a VM without GPUs.
- **`run.cpu` and `run.memory_mib`** are ignored for VMs. `image.base_image` is
  rejected because the VM's boot image is the base.
- **`[image]`** becomes a cached `uv` virtual environment on the VM, one per
  dependency set: Python version, requirements, pip and apt packages. The first
  run builds it, and later runs reuse it in seconds.
- **`secrets`** are read on the VM with its own `gcloud` and service account,
  so values never pass through your machine and never land in run records.
  Grant the VM's service account `roles/secretmanager.secretAccessor`.

## Commands

```bash
skyrun run -- python train.py          # as on Modal
skyrun attach RUN_ID                   # reconnect, follow to the end, download + sync
skyrun stop RUN_ID [--force]           # graceful (or forced) stop from any terminal
skyrun download RUN_ID [--sync]        # recover files; starts the VM if allowed
```

| Event | Result |
|---|---|
| Ctrl-C ×1 / ×2 / ×3 | Graceful SIGINT with grace period / forced kill / emergency cancel. Same as Modal |
| Client killed, laptop sleeps, network drops | The run continues on the VM. Short drops reconnect automatically; otherwise run `skyrun attach RUN_ID` |
| Second run while one is active | Refused ("VM busy"), unless `concurrent_runs = true` |
| Spot preemption | The notice (~30 s) triggers a graceful stop with `preemption_grace_seconds`. Status `preempted`, exit 1. Recover with `skyrun download`, then rerun to resume from your checkpoints. Checkpointing on preemption is best effort, so save checkpoints periodically on Spot |

## Connection

Skyrun asks `gcloud compute ssh --dry-run` for the exact ssh command, then runs
plain ssh over one shared connection, so each VM command takes milliseconds. If
that output can't be used (for example after a `gcloud` change) or direct ssh
fails while `gcloud compute ssh` works, Skyrun prints
`Note: using gcloud compute ssh for each VM command (slower)`. It then runs every
command through `gcloud`: slower (about 1–2 s per command), but the behaviour is
the same.

## On the VM

Everything lives under `remote_root` (default `~/.skyrun`). Inspect it with
ordinary tools (`gcloud compute ssh my-box`):

```text
~/.skyrun/uv/<version>/            Skyrun's pinned uv
~/.skyrun/runtime/<hash>/          Skyrun's remote module (one per Skyrun version)
~/.skyrun/envs/<hash>/             cached uv environments
~/.skyrun/<app>/source/blobs/      content-addressed source cache
~/.skyrun/<app>/artifacts/runs/    committed outputs, _runner/, _sync/ per run
~/.skyrun/<app>/cache/             persistent HF/Torch/XDG cache
~/.skyrun/<app>/runs/<run-id>/     control files and runner.log
```

Artifacts live on the VM disk. They survive stop/start but not VM deletion. Clean
up old runs and environments with ordinary shell commands when disk fills up.

## Costs

A running VM is billed whether or not a run is active, while a stopped VM costs
only its disk. Use `stop_after = "if-started"` or `"always"`, a Spot VM, or the
VM's own `--max-run-duration` to bound idle time. `stop_after` applies after a download
and skips a VM that another run is using, except with `concurrent_runs = true`, where it
cannot tell.
