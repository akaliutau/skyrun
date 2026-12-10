# NVIDIA Brev

`provider = "brev"` runs your project on a Brev instance that **you** create and own.
Skyrun drives it with the `brev` CLI and plain ssh. The experience is the same as on
Modal and GCP: frozen source upload, live terminal output (including tqdm bars),
three-level Ctrl-C, `runs/<run-id>/`, `skyrun download`, and optional bidirectional
sync. As on GCP, the run keeps going if your client disconnects, and you can reattach.

Skyrun never creates or deletes instances or secrets. It can start a stopped instance
before a run and stop it afterwards, if configured. Everything else stays in `brev`.

## Quick start

```bash
pip install 'skyrun[brev]'
brev login

# Once: choose a stoppable type, then create the instance.
brev search gpu --gpu-name T4 --stoppable --wide
brev create skyrun-box --type n1-standard-2:nvidia-tesla-t4:1 \
  --mode container --container-image python:3.11-slim
```

```toml
# skyrun.toml
provider = "brev"

[run]
gpu = "T4"                 # "" for a CPU instance
timeout_seconds = 3600

[brev]
instance = "skyrun-box"
stop_after = "always"      # stop after each run; the next run restarts it
```

```bash
# Every time:
skyrun run -- python train.py
```

`brev create` returns before the instance is usable, and a new instance takes 5–10
minutes to boot. Skyrun waits for it, so you can start a run straight away.

## Reuse the instance: its disk is your cache

Keep one instance and stop it between runs. Only `brev delete` loses the cache.

| Run | Time before your code starts |
|---|---|
| First on a new instance | 5–10 min boot, then the environment build |
| Instance running | About 5 s |
| Instance stopped | 1–1.5 min restart, then about 5 s |

Your code needs no changes: `HF_HOME`, `TORCH_HOME`, and `XDG_CACHE_HOME` already point
at the disk, so a model downloads once per instance.

| `stop_after` | Use it when | Trade-off |
|---|---|---|
| `"always"` | Occasional runs; safest for cost | A restart before each run |
| `"if-started"` | You sometimes keep it up on purpose | Stops only what Skyrun started |
| `"never"` | Actively iterating | Fastest; **bills until you run `brev stop skyrun-box`** |

Tips:

- **Choose a stoppable type.** Restarting is what makes reuse work. Check `ARCH` in
  `brev search` (`T4g` is arm64), and allow 1–1.5 GiB of RAM for Brev's own agents.
- **Keep large files out of `sync.output_dirs`.** They download after every run, and ssh
  through Brev's relay measured about 5–6 MiB/s. Model caches stay on the instance.
- **Use a different `run.app_name` per project** to separate caches on a shared instance.
- **If a restart fails for lack of capacity,** wait and retry. A stopped instance cannot
  change GPU type. The fallback is `brev delete` and `brev create`, which loses anything
  you have not downloaded.

## Container modes

| Mode | `brev create` flags | Works with Skyrun |
|---|---|---|
| Single container (**recommended**) | `--mode container --container-image IMAGE` | Yes. ssh lands in your image, and the whole filesystem survives a stop. The GPU is available automatically. Brev replaces the image's entrypoint with `sleep infinity` |
| VM | none | Yes. ssh lands on Ubuntu 22.04 as `ubuntu`. Everything but `/tmp` survived a stop |
| Compose | `--mode compose --compose-file FILE` | Runs on the **host**, not in your services, and Skyrun warns. Use Compose only if you manage the services yourself |

## Configuration

```toml
[brev]
instance = "skyrun-box"       # required
# org = "my-org"              # default: the active org
start = "if-stopped"          # or "never"
stop_after = "never"          # or "if-started" / "always" (after download)
# ssh_flags = []
# remote_root = "~/.skyrun"
# secrets = { HF_TOKEN = "hf-token" }   # env var = Brev secret name
# concurrent_runs = false     # true requires stop_after = "never"
# brev = "brev"
```

- **`run.gpu`** is not a request: the instance has whatever GPUs it was created with.
  Skyrun checks `run.gpu` against `nvidia-smi` and refuses a mismatch. The default is
  `T4`, so use `gpu = ""` on a CPU instance.
- **`run.cpu` and `run.memory_mib`** are ignored. `image.base_image` is rejected: choose
  the image with `brev create --container-image`.
- **`[image]`** becomes a cached `uv` environment on the instance, one per dependency set.

## Secrets

```bash
printf '%s' "$HF_TOKEN" | brev secrets create --name hf-token
```

```toml
[brev]
secrets = { HF_TOKEN = "hf-token" }
```

Brev does not inject secrets into instances, so Skyrun reads each value with
`brev secrets get-value` on your machine, sends it over ssh to a private file, and the
runner deletes that file as it loads the value into the workload's environment. Values
never land in run records. Unlike on GCP and Azure, they do pass through your machine.

## Commands

```bash
skyrun run -- python train.py          # as on Modal
skyrun attach RUN_ID                   # reconnect, follow to the end, download + sync
skyrun stop RUN_ID [--force]           # graceful (or forced) stop from any terminal
skyrun download RUN_ID [--sync]        # recover files; starts the instance if allowed
```

| Event | Result |
|---|---|
| Ctrl-C ×1 / ×2 / ×3 | Graceful SIGINT with grace period / forced kill / emergency cancel. Same as Modal |
| Client killed, laptop sleeps, network drops | The run continues. Short drops reconnect automatically; otherwise run `skyrun attach RUN_ID` |
| Second run while one is active | Refused ("VM busy"), unless `concurrent_runs = true` |

## On the instance

Everything lives under `remote_root` (default `~/.skyrun`). Inspect it with `brev shell skyrun-box`:

```text
~/.skyrun/uv/<version>/            Skyrun's pinned uv
~/.skyrun/runtime/<hash>/          Skyrun's remote module
~/.skyrun/envs/<hash>/             cached uv environments
~/.skyrun/<app>/source/blobs/      content-addressed source cache
~/.skyrun/<app>/artifacts/runs/    committed outputs, _runner/, _sync/ per run
~/.skyrun/<app>/cache/             persistent HF/Torch/XDG cache
~/.skyrun/<app>/runs/<run-id>/     control files and runner.log
```

Skyrun never deletes any of this. When the disk fills up, remove old runs with
`rm -rf ~/.skyrun/<app>/artifacts/runs/<run-id>`.

Brev's docs promise persistence only for `/home/ubuntu/workspace` on VM instances, and the
behaviour here was measured on GCP-backed types. If another cloud loses your home directory
on stop, set `remote_root = "~/workspace/.skyrun"`.

## Costs

**`stop_after` runs on your machine, and Brev has no idle shutdown.** If your client never
comes back, the instance keeps billing after the run ends. Run `skyrun attach RUN_ID` or
`brev stop skyrun-box` to end it, and check `brev ls` if in doubt.

A running instance is billed whether or not a run is active. A stopped instance has no
compute charge, though storage may apply. A deleted instance costs nothing and loses its
disk, so delete it when the project goes quiet.

## Security

- A single container gets the Docker socket, `CAP_SYS_ADMIN`, and `CAP_NET_ADMIN`. Treat root
  in the container as root on the VM.
- Instances run Brev's monitoring and security agents. Treat source and secrets as visible
  to the platform.
- Skyrun turns off the agent forwarding that Brev's generated ssh config enables.
- Brev's CLI creates `~/.ssh/config` with an `Include`, `~/.brev/brev.pem`, and a `cloudflared`
  binary. That is Brev's behaviour, not Skyrun's.
