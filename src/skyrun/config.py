import copy
import math
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path

from skyrun.errors import ConfigError
from skyrun.paths import RESERVED, checked_root, inside, output_paths, relative_path

DEFAULTS = {
    "provider": "modal",
    "provider_options": {},
    "run": {
        "app_name": "skyrun",
        "gpu": "T4",
        "cpu": 1,
        "memory_mib": 4096,
        "timeout_seconds": 600,
        "startup_timeout_seconds": 600,
        "shutdown_grace_seconds": 60,
    },
    "modal": {
        "cache_volume": "skyrun-cache",
        "artifact_volume": "skyrun-artifacts",
        "source_volume": "skyrun-source",
        "environment_name": None,
        "secrets": [],
    },
    "gcp": {
        "instance": None,
        "zone": None,
        "project": None,
        "start": "if-stopped",
        "stop_after": "never",
        "tunnel_through_iap": False,
        "internal_ip": False,
        "ssh_flags": [],
        "remote_root": "~/.skyrun",
        "secrets": {},
        "concurrent_runs": False,
        "provisioning": "any",
        "preemption_grace_seconds": 25,
        "gcloud": "gcloud",
    },
    "azure": {
        "instance": None,
        "resource_group": None,
        "subscription": None,
        "start": "if-stopped",
        "stop_after": "never",
        "address": "public",
        "user": None,
        "ssh_flags": [],
        "remote_root": "~/.skyrun",
        "secrets": {},
        "concurrent_runs": False,
        "provisioning": "any",
        "preemption_grace_seconds": 10,
        "az": "az",
    },
    "brev": {
        "instance": None,
        "org": None,
        "start": "if-stopped",
        "stop_after": "never",
        "ssh_flags": [],
        "remote_root": "~/.skyrun",
        "secrets": {},
        "concurrent_runs": False,
        "brev": "brev",
    },
    "image": {
        "python_version": "3.11",
        "apt_packages": ["git"],
        "requirements": None,
        "pip_packages": [],
        "base_image": None,
    },
    "environment": {},
    "sync": {
        "project_dir": ".",
        "output_dirs": ["outputs", "checkpoints"],
        "local_dir": "runs",
        "max_upload_files": 1024,
        "max_upload_mib": 64,
        "ignore_file": ".modalignore",
        "bidirectional": [],
    },
    "workload": {"terminal": True, "command": ["python", "main.py"]},
}


VARIABLE = r"[A-Za-z_][A-Za-z0-9_]*"


@dataclass(frozen=True)
class Config:
    root: Path
    data: dict
    path: Path | None = None

    def __getitem__(self, key):
        return self.data[key]

    @property
    def project(self):
        name = self.data["sync"]["project_dir"]
        if Path(name).is_absolute():
            return checked_root(name)
        return self.root if name == "." else inside(self.root, name, allow_hidden=True)

    def override(self, *, gpu=None, timeout=None, command=None, provider=None, project_dir=None):
        data = copy.deepcopy(self.data)
        if gpu is not None:
            data["run"]["gpu"] = gpu
        if timeout is not None:
            data["run"]["timeout_seconds"] = timeout
        if command is not None:
            data["workload"]["command"] = list(command)
        if provider is not None:
            data["provider"] = provider
        if project_dir is not None:
            data["sync"]["project_dir"] = str(checked_root(project_dir))
        validate(data)
        return Config(self.root, data, self.path)


def _normalize(raw):
    if not isinstance(raw, dict):
        raise ConfigError("skyrun configuration must be a TOML table")
    raw = copy.deepcopy(raw)
    unknown = raw.keys() - DEFAULTS.keys()
    if unknown:
        raise ConfigError(f"unknown configuration keys: {', '.join(sorted(unknown))}")
    data = copy.deepcopy(DEFAULTS)
    for section, value in raw.items():
        if isinstance(DEFAULTS[section], dict):
            if not isinstance(value, dict):
                raise ConfigError(f"{section} must be a table")
            extra = (
                value.keys() - DEFAULTS[section].keys()
                if section not in {"environment", "provider_options"}
                else set()
            )
            if extra:
                raise ConfigError(f"unknown {section} keys: {', '.join(sorted(extra))}")
            data[section].update(value)
        else:
            data[section] = value
    for name, suffix in (
        ("source_volume", "source"),
        ("cache_volume", "cache"),
        ("artifact_volume", "artifacts"),
    ):
        if name not in raw.get("modal", {}):
            data["modal"][name] = str(data["run"]["app_name"]) + "-" + suffix
    validate(data)
    return data


def _matches(value, pattern):
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def _text(value):
    return isinstance(value, str) and value != "" and "\x00" not in value


def _positive_int(value, name, maximum=None):
    if type(value) is not int or value < 1 or (maximum is not None and value > maximum):
        suffix = f" from 1 to {maximum}" if maximum else " greater than zero"
        raise ConfigError(f"{name} must be an integer{suffix}")


def _strings(value, name, *, nonempty=False):
    if not isinstance(value, list) or (nonempty and not value) or not all(map(_text, value)):
        raise ConfigError(f"{name} must be a {'nonempty ' if nonempty else ''}list of strings")


def validate(data):
    run, sync, image = data["run"], data["sync"], data["image"]
    if not _matches(data["provider"], r"[a-z][a-z0-9_-]*"):
        raise ConfigError("provider must be a lowercase provider name")
    if not _text(run["app_name"]):
        raise ConfigError("run.app_name must be a nonempty string")
    if not isinstance(run["gpu"], str) or "\x00" in run["gpu"]:
        raise ConfigError('run.gpu must be a string; "" means no GPU')
    cpu = run["cpu"]
    if (
        isinstance(cpu, bool)
        or not isinstance(cpu, (int, float))
        or not math.isfinite(cpu)
        or cpu <= 0
    ):
        raise ConfigError("run.cpu must be a positive finite number")
    for name in ("memory_mib", "timeout_seconds", "startup_timeout_seconds"):
        _positive_int(run[name], f"run.{name}")
    _positive_int(run["shutdown_grace_seconds"], "run.shutdown_grace_seconds", 3600)
    _positive_int(sync["max_upload_files"], "sync.max_upload_files")
    _positive_int(sync["max_upload_mib"], "sync.max_upload_mib")
    try:
        if not isinstance(sync["project_dir"], str) or not sync["project_dir"]:
            raise ConfigError("sync.project_dir must be a directory path")
        if Path(sync["project_dir"]).is_absolute():
            checked_root(sync["project_dir"])
        elif sync["project_dir"] != ".":
            relative_path(sync["project_dir"], allow_hidden=True)
        relative_path(sync["local_dir"], allow_hidden=True)
        relative_path(sync["ignore_file"], allow_hidden=True)
        outputs = output_paths(sync["output_dirs"], allow_empty=True)
        selections = output_paths(sync["bidirectional"], allow_empty=True, allow_hidden=True)
        if any(".git" in p.parts for p in selections):
            raise ConfigError("Git metadata cannot be synchronized")
        if any(any(c in str(p) for c in "*?[]") for p in selections):
            raise ConfigError(
                "sync.bidirectional accepts literal file or directory paths, without globs"
            )
        for selected in selections:
            for output in outputs:
                if selected == output or selected in output.parents or output in selected.parents:
                    raise ConfigError("bidirectional paths and output_dirs cannot overlap")
        if any(p.parts[0] in RESERVED for p in selections):
            raise ConfigError("runner metadata cannot be synchronized")
    except (ValueError, TypeError) as error:
        raise ConfigError(str(error)) from error
    environment = data["environment"]
    if not isinstance(environment, dict) or any(
        not re.fullmatch(VARIABLE, key) or not isinstance(value, str) or "\x00" in value
        for key, value in environment.items()
    ):
        raise ConfigError("environment must contain valid variable names and string values")
    _strings(data["workload"]["command"], "workload.command", nonempty=True)
    if not isinstance(data["workload"]["terminal"], bool):
        raise ConfigError("workload.terminal must be true or false")
    _strings(image["apt_packages"], "image.apt_packages")
    _strings(image["pip_packages"], "image.pip_packages")
    if not _matches(image["python_version"], r"3\.(?:11|12|13|14)"):
        raise ConfigError("image.python_version must be 3.11, 3.12, 3.13, or 3.14")
    for key in ("base_image", "requirements"):
        if image[key] is not None and not _text(image[key]):
            raise ConfigError(f"image.{key} must be a nonempty string")
    if image["requirements"] is not None:
        try:
            relative_path(image["requirements"], allow_hidden=True)
        except ValueError as error:
            raise ConfigError(str(error)) from error
    if data["provider"] == "modal":
        validate_modal(data)
    elif data["provider"] == "gcp":
        validate_gcp(data)
    elif data["provider"] == "azure":
        validate_azure(data)
    elif data["provider"] == "brev":
        validate_brev(data)


def validate_modal(data):
    run, modal = data["run"], data["modal"]
    # Modal functions run for at most 24 hours; VMs have no such limit.
    if run["timeout_seconds"] + run["shutdown_grace_seconds"] + 120 > 86400:
        raise ConfigError(
            "workload timeout + shutdown grace + 120 seconds must fit within 24 hours"
        )
    volumes = ("cache_volume", "artifact_volume", "source_volume")
    for name in volumes:
        if not _matches(modal[name], r"[a-zA-Z0-9][a-zA-Z0-9_.-]*"):
            raise ConfigError(f"modal.{name} must be a valid volume name")
    if len({modal[name] for name in volumes}) != 3:
        raise ConfigError("cache, artifact, and source volumes must have distinct names")
    _strings(modal["secrets"], "modal.secrets")
    if modal["environment_name"] is not None and not _text(modal["environment_name"]):
        raise ConfigError("modal.environment_name must be a nonempty string")


def _validate_vm(
    data,
    section,
    *,
    cli,
    secret,
    secret_help,
    choices=None,
    flags=(),
    max_grace=None,
    base_help="the VM is the base",
):
    settings = data[section]
    choices = {
        "start": {"if-stopped", "never"},
        "stop_after": {"never", "if-started", "always"},
        **(choices or {}),
    }
    for key, allowed in choices.items():
        if settings[key] not in allowed:
            raise ConfigError(f"{section}.{key} must be one of: {', '.join(sorted(allowed))}")
    for key in (*flags, "concurrent_runs"):
        if not isinstance(settings[key], bool):
            raise ConfigError(f"{section}.{key} must be true or false")
    _strings(settings["ssh_flags"], f"{section}.ssh_flags")
    root = settings["remote_root"]
    if not _matches(root, r"~?(/[A-Za-z0-9_.-]+)+") or {".", ".."} & set(root.split("/")):
        raise ConfigError(f"{section}.remote_root must be an absolute or ~/ path of plain names")
    secrets = settings["secrets"]
    if not isinstance(secrets, dict) or any(
        not re.fullmatch(VARIABLE, key) or not _matches(value, secret)
        for key, value in secrets.items()
    ):
        raise ConfigError(f"{section}.secrets must map variable names to {secret_help}")
    if max_grace is not None:
        _positive_int(
            settings["preemption_grace_seconds"], f"{section}.preemption_grace_seconds", max_grace
        )
    if not isinstance(settings[cli], str) or not settings[cli]:
        raise ConfigError(f"{section}.{cli} must be a command name or path")
    if not _matches(data["run"]["app_name"], r"[a-zA-Z0-9][a-zA-Z0-9_.-]*"):
        raise ConfigError(f"run.app_name must be a plain name for provider {section}")
    if data["image"]["base_image"] is not None:
        raise ConfigError(f"image.base_image does not apply to provider {section}; {base_help}")


def validate_gcp(data):
    gcp = data["gcp"]
    if not _matches(gcp["instance"], r"[a-z]([-a-z0-9]{0,61}[a-z0-9])?"):
        raise ConfigError("gcp.instance must name an existing Compute Engine VM")
    for key in ("zone", "project"):
        if gcp[key] is not None and not _matches(gcp[key], r"[a-z0-9][a-z0-9:.-]*"):
            raise ConfigError(f"gcp.{key} must be a {key} name")
    _validate_vm(
        data,
        "gcp",
        cli="gcloud",
        secret=r"[A-Za-z0-9_-]+(:[A-Za-z0-9]+)?",
        secret_help='"secret[:version]" names',
        choices={"provisioning": {"any", "spot", "standard"}},
        flags=("tunnel_through_iap", "internal_ip"),
        max_grace=28,
    )


def validate_azure(data):
    azure = data["azure"]
    for key, pattern in (
        ("instance", r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}"),
        ("resource_group", r"[-\w.()]{0,89}[-\w()]"),
    ):
        if not _matches(azure[key], pattern):
            raise ConfigError(f"azure.{key} must name an existing VM {key.replace('_', ' ')}")
    if azure["subscription"] is not None and not _text(azure["subscription"]):
        raise ConfigError("azure.subscription must be a subscription ID or name")
    if azure["user"] is not None and not _matches(azure["user"], r"[a-z_][a-z0-9_-]*"):
        raise ConfigError("azure.user must be a Linux user name")
    _validate_vm(
        data,
        "azure",
        cli="az",
        secret=r"[A-Za-z0-9-]{3,24}/[A-Za-z0-9-]{1,127}(/[A-Za-z0-9]+)?",
        secret_help='"vault/secret[/version]"',
        choices={"address": {"public", "private"}, "provisioning": {"any", "spot", "standard"}},
        max_grace=12,  # ~14 s eviction notice; the runner needs the rest to commit artifacts
    )


def validate_brev(data):
    brev = data["brev"]
    name = r"[A-Za-z0-9][A-Za-z0-9_.-]*"
    if not _matches(brev["instance"], name):
        raise ConfigError("brev.instance must name an existing Brev instance")
    if brev["org"] is not None and not _matches(brev["org"], name):
        raise ConfigError("brev.org must be an organization name")
    _validate_vm(
        data,
        "brev",
        cli="brev",
        secret=name,
        secret_help="Brev secret names",
        base_help="choose it with brev create --container-image",
    )
    if brev["concurrent_runs"] and brev["stop_after"] != "never":
        raise ConfigError('brev.concurrent_runs requires stop_after = "never"; it stops other runs')


def discover(start=None):
    """Search the current directory and parents; a dedicated file wins at each level."""
    start = Path.cwd() if start is None else Path(start)
    start = checked_root(start)
    for root in (start, *start.parents):
        for name in ("skyrun.toml", "pyproject.toml"):
            candidate = root / name
            if candidate.is_file():
                if name == "pyproject.toml":
                    with candidate.open("rb") as stream:
                        if "skyrun" not in tomllib.load(stream).get("tool", {}):
                            continue
                return candidate
    raise ConfigError("no skyrun.toml or [tool.skyrun] found; run 'skyrun init'")


def load_config(path=None, *, start=None):
    try:
        path = discover(start) if path is None else Path(path).absolute()
        checked_root(path)
        with path.open("rb") as stream:
            raw = tomllib.load(stream)
        if path.name == "pyproject.toml":
            raw = raw.get("tool", {}).get("skyrun")
            if raw is None:
                raise ConfigError("pyproject.toml has no [tool.skyrun] table")
        data = _normalize(raw)
        return Config(path.parent, data, path)
    except (OSError, tomllib.TOMLDecodeError, ValueError, TypeError) as error:
        if isinstance(error, ConfigError):
            raise
        raise ConfigError(f"cannot load configuration: {error}") from error
