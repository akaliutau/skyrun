# Architecture and extension points

Skyrun keeps project code independent of infrastructure. The core owns
configuration, source policy, immutable staging, run records, and sync conflicts.
An adapter owns provider credentials, images, transport, and execution lifecycle.

```mermaid
flowchart LR
    CLI[CLI or Python API] --> Config[Validated configuration]
    Config --> Source[Frozen source and SHA-256 manifest]
    Source --> Provider[Provider adapter]
    Provider --> Cache[Content-addressed source cache]
    Cache --> Worker[Isolated project workspace]
    Worker --> Process[Ordinary subprocess and process group]
    Process --> Logs[Live output and complete log]
    Process --> Artifacts[Committed outputs and selected changes]
    Artifacts --> Download[Streamed artifact download]
    Download --> Sync[Conflict-aware local application]
```

## Python API

```python
from skyrun import download, load_config, run

config = load_config("/path/to/skyrun.toml")
result = run(config, gpu="L4", command=["python", "train.py", "--epochs", "5"])
print(result.run_id, result.status, result.returncode, result.directory)

# Download committed artifacts without starting another workload.
directory = download(result.run_id, config, output_dir="/tmp/recovered")
```

For detached runs on VMs, `skyrun.runner` also has `attach(run_id, config)`, which returns
a `RunResult` like `run()`, and `stop(run_id, config, force=False)`.

`run()` accepts a `Config`, a configuration path, or discovery from the current
directory. It returns `RunResult`, with raw metadata available as `.data` and
optional `.sync_report`. Configuration, provider, and sync errors derive from
`SkyrunError`: `ConfigError`, `ProviderError`, and `SyncConflict`. Invalid arguments raise
`ValueError`, and downloading a run without committed files raises `FileNotFoundError`. Normal workload failures return a nonzero result;
transport or configuration failures raise. `run()` uses process signal handlers
and must run on the main thread. The API is synchronous.

Use `sync=False` to defer local application. A sync conflict raises after the run
record and downloaded artifacts have been saved. Recover later with
`download(run_id, config, sync=True, conflict="local")`, or inspect the remote
versions in the run directory. `conflict="remote"` explicitly replaces conflicting
regular local files. See [sync semantics](synchronization.md).

## Package map

| Module | Responsibility |
| --- | --- |
| `config.py` | Discovery, defaults, validation |
| `manifest.py` | Ignore policy, bounded staging, file modes, hashes, deterministic bundles |
| `locking.py` | Local OS project lock shared by source snapshots and sync application |
| `runner.py` | Provider-neutral orchestration, run records, Python API |
| `providers/` | Adapter protocol, entry-point discovery, built-in Modal, GCP, Azure, and Brev adapters |
| `providers/vm.py` | Abstract `Machine` and `VmProvider` shared by the ssh-based adapters (GCP, Azure, Brev); knows no particular cloud |
| `remote/engine.py` | POSIX subprocess, PTY/pipes, process-group cleanup, harvest |
| `remote/app.py` | Modal handshake, verified source reconstruction, Volume commits |
| `remote/azure_vm.py` | Azure wrapper around `remote/vm.py`: Key Vault secrets, Spot eviction notices |
| `remote/brev_vm.py` | Brev wrapper around `remote/vm.py`: one-shot secret intake |
| `remote/vm.py` | Detached VM runner for GCP, also called by the Azure and Brev wrappers; framed attach stream, cancel, preemption handling |
| `session.py` | Local signals, raw output decoding, startup and stop handshake |
| `sync.py` | Selected-file harvesting, integrity validation, local conflict handling |
| `examples/` | Runnable projects included in wheel and source distributions |

## Adding a provider

Modal, GCP (`gcp`, Compute Engine VMs), Azure (`azure`), and NVIDIA Brev (`brev`) are the shipped backends. Third-party packages can expose another provider
without changing core source scanning or local sync policy:

```toml
[project.entry-points."skyrun.providers"]
mycloud = "mycloud_skyrun:MyProvider"
```

An entry point loads a zero-argument provider class implementing
`skyrun.providers.Provider`:

```python
class MyProvider:
    def run(self, config, source, spec, destination) -> dict:
        # Upload source.project according to source.manifest.
        # Stream logs, honor stop requests, and commit artifacts.
        # Return a JSON-serializable execution record.
        ...

    def download(self, config, run_id, destination) -> int:
        # Stream committed artifacts into destination; return file count.
        ...
```

A provider whose runs survive a lost client can also implement
`attach(config, run_id, destination) -> dict` and `stop(config, run_id, *, force=False)`.
Without them, `skyrun attach` and `skyrun stop` report that the provider does not support
them.

Set `provider = "mycloud"` in configuration and place backend-specific values in
`[provider_options]`. Duplicate registrations and missing methods fail explicitly.
The `modal`, `gcp`, `azure`, and `brev` names are reserved for the built-in backends. `Snapshot.archive()` offers
a deterministic in-memory ZIP for backends that prefer a bundle; the Modal
adapter streams missing content blobs instead.

Adapters must preserve the source manifest, argv semantics, isolated workspace,
and result fields `status`, `returncode`, and `elapsed_seconds`. Persist metadata
under `_runner/`; selected changes follow the `_sync` format produced by
`collect_sync`. Prevent remote paths from overwriting local run metadata. A
backend with compatible POSIX hosts can reuse `remote.engine.run_workload`; the
default filesystem paths and Volumes in `remote.app` are Modal-specific.

Adapters should implement the start handshake and stop escalation before claiming
parity with the Modal backend. Add contract tests and an explicitly enabled live
smoke. The extension contract is versioned with the pre-1.0 Skyrun package and may
evolve before 1.0; pin a compatible minor release in adapter dependencies.
