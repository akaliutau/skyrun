"""Configuration discovery, defaults, and strict local validation."""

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


def _positive_int(value, name, maximum=None):
    if type(value) is not int or value < 1 or (maximum is not None and value > maximum):
        suffix = f" from 1 to {maximum}" if maximum else " greater than zero"
        raise ConfigError(f"{name} must be an integer{suffix}")


def _strings(value, name, *, nonempty=False):
    if (
        not isinstance(value, list)
        or (nonempty and not value)
        or any(not isinstance(item, str) or not item or "\x00" in item for item in value)
    ):
        raise ConfigError(f"{name} must be a {'nonempty ' if nonempty else ''}list of strings")


def validate(data):
    run, sync, image = data["run"], data["sync"], data["image"]
    if not isinstance(data["provider"], str) or not re.fullmatch(
        r"[a-z][a-z0-9_-]*", data["provider"]
    ):
        raise ConfigError("provider must be a lowercase provider name")
    if not isinstance(run["app_name"], str) or not run["app_name"] or "\x00" in run["app_name"]:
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
    if run["timeout_seconds"] + run["shutdown_grace_seconds"] + 120 > 86400:
        raise ConfigError(
            "workload timeout + shutdown grace + 120 seconds must fit within 24 hours"
        )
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
        not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key)
        or not isinstance(value, str)
        or "\x00" in value
        for key, value in environment.items()
    ):
        raise ConfigError("environment must contain valid variable names and string values")
    _strings(data["workload"]["command"], "workload.command", nonempty=True)
    if not isinstance(data["workload"]["terminal"], bool):
        raise ConfigError("workload.terminal must be true or false")
    _strings(image["apt_packages"], "image.apt_packages")
    _strings(image["pip_packages"], "image.pip_packages")
    if not isinstance(image["python_version"], str) or not re.fullmatch(
        r"3\.(?:11|12|13|14)", image["python_version"]
    ):
        raise ConfigError("image.python_version must be 3.11, 3.12, 3.13, or 3.14")
    for key in ("base_image", "requirements"):
        value = image[key]
        if value is not None and (not isinstance(value, str) or not value or "\x00" in value):
            raise ConfigError(f"image.{key} must be a nonempty string")
    if image["requirements"] is not None:
        try:
            relative_path(image["requirements"], allow_hidden=True)
        except ValueError as error:
            raise ConfigError(str(error)) from error
    for name in ("cache_volume", "artifact_volume", "source_volume"):
        value = data["modal"][name]
        if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", value):
            raise ConfigError(f"modal.{name} must be a valid volume name")
    if (
        len({data["modal"][name] for name in ("cache_volume", "artifact_volume", "source_volume")})
        != 3
    ):
        raise ConfigError("cache, artifact, and source volumes must have distinct names")
    _strings(data["modal"]["secrets"], "modal.secrets")
    name = data["modal"]["environment_name"]
    if name is not None and (not isinstance(name, str) or not name or "\x00" in name):
        raise ConfigError("modal.environment_name must be a nonempty string")
    if data["provider"] == "gcp":
        validate_gcp(data)
    if data["provider"] == "azure":
        validate_azure(data)
    if data["provider"] == "brev":
        validate_brev(data)


def validate_gcp(data):
    """Only checked for provider = "gcp"; the VM itself is created and owned by the user."""
    gcp = data["gcp"]
    if not isinstance(gcp["instance"], str) or not re.fullmatch(
        r"[a-z]([-a-z0-9]{0,61}[a-z0-9])?", gcp["instance"]
    ):
        raise ConfigError("gcp.instance must name an existing Compute Engine VM")
    for key in ("zone", "project"):
        value = gcp[key]
        if value is not None and (
            not isinstance(value, str) or not re.fullmatch(r"[a-z0-9][a-z0-9:.-]*", value)
        ):
            raise ConfigError(f"gcp.{key} must be a {key} name")
    for key, choices in (
        ("start", {"if-stopped", "never"}),
        ("stop_after", {"never", "if-started", "always"}),
        ("provisioning", {"any", "spot", "standard"}),
    ):
        if gcp[key] not in choices:
            raise ConfigError(f"gcp.{key} must be one of: {', '.join(sorted(choices))}")
    for key in ("tunnel_through_iap", "internal_ip", "concurrent_runs"):
        if not isinstance(gcp[key], bool):
            raise ConfigError(f"gcp.{key} must be true or false")
    _strings(gcp["ssh_flags"], "gcp.ssh_flags")
    root = gcp["remote_root"]
    if (
        not isinstance(root, str)
        or not re.fullmatch(r"~?(/[A-Za-z0-9_.-]+)+", root)
        or any(part in {".", ".."} for part in root.split("/"))
    ):
        raise ConfigError("gcp.remote_root must be an absolute or ~/ path of plain names")
    secrets = gcp["secrets"]
    if not isinstance(secrets, dict) or any(
        not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key)
        or not isinstance(value, str)
        or not re.fullmatch(r"[A-Za-z0-9_-]+(:[A-Za-z0-9]+)?", value)
        for key, value in secrets.items()
    ):
        raise ConfigError('gcp.secrets must map variable names to "secret[:version]" names')
    _positive_int(gcp["preemption_grace_seconds"], "gcp.preemption_grace_seconds", 28)
    if not isinstance(gcp["gcloud"], str) or not gcp["gcloud"]:
        raise ConfigError("gcp.gcloud must be a command name or path")
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", data["run"]["app_name"]):
        raise ConfigError("run.app_name must be a plain name for provider gcp")
    if data["image"]["base_image"] is not None:
        raise ConfigError("image.base_image does not apply to provider gcp; the VM is the base")


def validate_azure(data):
    """Only checked for provider = "azure"; the VM itself is created and owned by the user."""
    azure = data["azure"]
    for key, pattern in (
        ("instance", r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}"),
        ("resource_group", r"[-\w.()]{0,89}[-\w()]"),
    ):
        if not isinstance(azure[key], str) or not re.fullmatch(pattern, azure[key]):
            raise ConfigError(f"azure.{key} must name an existing VM {key.replace('_', ' ')}")
    subscription = azure["subscription"]
    if subscription is not None and (
        not isinstance(subscription, str) or not subscription or "\x00" in subscription
    ):
        raise ConfigError("azure.subscription must be a subscription ID or name")
    user = azure["user"]
    if user is not None and (
        not isinstance(user, str) or not re.fullmatch(r"[a-z_][a-z0-9_-]*", user)
    ):
        raise ConfigError("azure.user must be a Linux user name")
    for key, choices in (
        ("start", {"if-stopped", "never"}),
        ("stop_after", {"never", "if-started", "always"}),
        ("address", {"public", "private"}),
        ("provisioning", {"any", "spot", "standard"}),
    ):
        if azure[key] not in choices:
            raise ConfigError(f"azure.{key} must be one of: {', '.join(sorted(choices))}")
    if not isinstance(azure["concurrent_runs"], bool):
        raise ConfigError("azure.concurrent_runs must be true or false")
    _strings(azure["ssh_flags"], "azure.ssh_flags")
    root = azure["remote_root"]
    if (
        not isinstance(root, str)
        or not re.fullmatch(r"~?(/[A-Za-z0-9_.-]+)+", root)
        or any(part in {".", ".."} for part in root.split("/"))
    ):
        raise ConfigError("azure.remote_root must be an absolute or ~/ path of plain names")
    secrets = azure["secrets"]
    if not isinstance(secrets, dict) or any(
        not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key)
        or not isinstance(value, str)
        or not re.fullmatch(r"[A-Za-z0-9-]{3,24}/[A-Za-z0-9-]{1,127}(/[A-Za-z0-9]+)?", value)
        for key, value in secrets.items()
    ):
        raise ConfigError('azure.secrets must map variable names to "vault/secret[/version]"')
    # Azure gives ~14 s eviction notice; the runner needs the rest to commit artifacts.
    _positive_int(azure["preemption_grace_seconds"], "azure.preemption_grace_seconds", 12)
    if not isinstance(azure["az"], str) or not azure["az"]:
        raise ConfigError("azure.az must be a command name or path")
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", data["run"]["app_name"]):
        raise ConfigError("run.app_name must be a plain name for provider azure")
    if data["image"]["base_image"] is not None:
        raise ConfigError("image.base_image does not apply to provider azure; the VM is the base")


def validate_brev(data):
    """Only checked for provider = "brev"; the instance itself is created and owned by the user."""
    brev = data["brev"]
    name = r"[A-Za-z0-9][A-Za-z0-9_.-]*"
    if not isinstance(brev["instance"], str) or not re.fullmatch(name, brev["instance"]):
        raise ConfigError("brev.instance must name an existing Brev instance")
    org = brev["org"]
    if org is not None and (not isinstance(org, str) or not re.fullmatch(name, org)):
        raise ConfigError("brev.org must be an organization name")
    for key, choices in (
        ("start", {"if-stopped", "never"}),
        ("stop_after", {"never", "if-started", "always"}),
    ):
        if brev[key] not in choices:
            raise ConfigError(f"brev.{key} must be one of: {', '.join(sorted(choices))}")
    if not isinstance(brev["concurrent_runs"], bool):
        raise ConfigError("brev.concurrent_runs must be true or false")
    if brev["concurrent_runs"] and brev["stop_after"] != "never":
        raise ConfigError('brev.concurrent_runs requires stop_after = "never"; it stops other runs')
    _strings(brev["ssh_flags"], "brev.ssh_flags")
    root = brev["remote_root"]
    if (
        not isinstance(root, str)
        or not re.fullmatch(r"~?(/[A-Za-z0-9_.-]+)+", root)
        or any(part in {".", ".."} for part in root.split("/"))
    ):
        raise ConfigError("brev.remote_root must be an absolute or ~/ path of plain names")
    secrets = brev["secrets"]
    if not isinstance(secrets, dict) or any(
        not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key)
        or not isinstance(value, str)
        or not re.fullmatch(name, value)
        for key, value in secrets.items()
    ):
        raise ConfigError("brev.secrets must map variable names to Brev secret names")
    if not isinstance(brev["brev"], str) or not brev["brev"]:
        raise ConfigError("brev.brev must be a command name or path")
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", data["run"]["app_name"]):
        raise ConfigError("run.app_name must be a plain name for provider brev")
    if data["image"]["base_image"] is not None:
        raise ConfigError(
            "image.base_image does not apply to provider brev; "
            "choose it with brev create --container-image"
        )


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
