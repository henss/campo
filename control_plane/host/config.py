"""Parse and validate declarative YAML configs for connected Linux host deployments.

Connected host mode deploys Paperclip (and optional Zulip) alongside per-identity
Hermes gateways directly on an existing Linux VM without nested sandbox VMs or
self-hosted Forgejo. Hermes can run either natively as user systemd services
(`runtime: host`, inheriting host CLIs and tools) or in Docker containers
(`runtime: container`). Credentials always live in separate `0600` env files or
environment variables, never inline in YAML.
"""

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from control_plane.common.constants import validate_slug, xdg_state_dir
from control_plane.common.model_routes import EFFORTS
from control_plane.common.yaml_io import read_yaml
from control_plane.host.mcp import McpServerConfig, parse_mcp_servers
from control_plane.host.paperclip_tools import (
    DEFAULT_PAPERCLIP_PORT as DEFAULT_PAPERCLIP_PORT,
)
from control_plane.host.paperclip_tools import (
    PaperclipConfig as PaperclipConfig,
)
from control_plane.host.paperclip_tools import (
    ProfilePaperclipConfig as ProfilePaperclipConfig,
)
from control_plane.host.paperclip_tools import (
    parse_paperclip_config,
    parse_profile_paperclip,
)
from control_plane.host.zulip import (
    ProfileZulipConfig as ProfileZulipConfig,
)
from control_plane.host.zulip import (
    ZulipConfig as ZulipConfig,
)
from control_plane.host.zulip import (
    parse_profile_zulip,
    parse_zulip_config,
    validate_host_zulip,
)

HERMES_RUNTIMES = ("host", "container")
GIT_PROVIDER_KINDS = ("none", "github", "forgejo")
# Standard unprivileged TCP port range so host configs cannot bind privileged
# system ports (<1024) or invalid port numbers.
MIN_PORT = 1024
MAX_PORT = 65535
DEFAULT_HERMES_LISTEN_HOST = "127.0.0.1"
# Matches Campo's sandbox delivery reconciler cadence (2 minutes): intervals below
# 1 minute risk overlapping runs or GitHub API rate-limit pressure, while intervals
# above 60 minutes delay review wakes. Retest against GitHub API quota before lowering.
MIN_DELIVERY_INTERVAL_MINUTES = 1
MAX_DELIVERY_INTERVAL_MINUTES = 60
DEFAULT_DELIVERY_INTERVAL_MINUTES = 2
# Matches control_plane.delivery.reconcile.SLA_HOURS (24h = one business day
# before nudging an idle PR head, and 48h / 2x SLA before escalating to the lead).
# Shorter windows cause noisy nudges on async reviews; longer windows delay stall
# alerts (set 0 to disable chasing). Retest tests/test_delivery.py and
# tests/test_host_practices.py before changing this default.
DEFAULT_DELIVERY_SLA_HOURS = 24.0


@dataclass(frozen=True)
class ModelBinding:
    provider: str
    name: str
    base_url: str | None = None
    reasoning_effort: str | None = None


@dataclass(frozen=True)
class GitIdentity:
    name: str
    email: str


@dataclass(frozen=True)
class HermesProfile:  # pylint: disable=too-many-instance-attributes
    id: str
    name: str
    role: str
    port: int
    model: ModelBinding
    model_key: str | None = None
    instructions: str = ""
    env_file: Path | None = None
    git: GitIdentity | None = None
    mcp_servers: dict[str, McpServerConfig] = field(default_factory=dict)
    zulip: ProfileZulipConfig | None = None
    paperclip: ProfilePaperclipConfig | None = None


@dataclass(frozen=True)
class HermesConfig:
    runtime: str
    executable: str
    profiles: tuple[HermesProfile, ...]
    listen_host: str = DEFAULT_HERMES_LISTEN_HOST
    image: str | None = None
    # On by default so connected hosts automatically inherit Campo's reuse-first,
    # plain-English, and four-lens review discipline plus native Hermes skills;
    # set false only when an operator supplies external rule files instead.
    include_campo_rules: bool = True


@dataclass(frozen=True)
class GitProviderConfig:
    kind: str = "none"
    url: str = ""
    repository: str = ""
    token_env: str | None = None
    token_file: Path | None = None


@dataclass(frozen=True)
class DeliveryConfig:  # pylint: disable=too-many-instance-attributes
    enabled: bool = False
    company_id: str = ""
    project_id: str = ""
    reviewer_pool: str = "reviewer"
    lead: str = ""
    interval_minutes: int = DEFAULT_DELIVERY_INTERVAL_MINUTES
    sla_hours: float = DEFAULT_DELIVERY_SLA_HOURS
    routing_file: Path | None = None
    env_file: Path | None = None


@dataclass(frozen=True)
class HostConfig:  # pylint: disable=too-many-instance-attributes
    name: str
    state_dir: Path
    paperclip: PaperclipConfig
    hermes: HermesConfig
    models: dict[str, ModelBinding] = field(default_factory=dict)
    default_model: str | None = None
    zulip: ZulipConfig = field(default_factory=ZulipConfig)
    git_provider: GitProviderConfig = field(default_factory=GitProviderConfig)
    delivery: DeliveryConfig = field(default_factory=DeliveryConfig)


def _mapping(value: Any, allowed: set[str], label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be a mapping")
    extra = sorted(set(value) - allowed)
    if extra:
        raise ValueError(f"{label} has unknown keys: {', '.join(extra)}")
    return value


def _text(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be a non-empty string")
    cleaned = value.strip()
    if any(ch in cleaned for ch in ("\n", "\r")):
        raise ValueError(f"{label} must be a single line")
    return cleaned


def _port(value: Any, label: str) -> int:
    if type(value) is not int or not MIN_PORT <= value <= MAX_PORT:
        raise ValueError(
            f"{label} must be an integer between {MIN_PORT} and {MAX_PORT}"
        )
    return value


def _path(value: Any, base_dir: Path, label: str) -> Path:
    raw = _text(value, label)
    resolved = Path(raw).expanduser()
    return resolved if resolved.is_absolute() else (base_dir / resolved).resolve()


def _opt_path(
    data: dict[str, Any], key: str, base_dir: Path, prefix: str
) -> Path | None:
    return _path(data[key], base_dir, f"{prefix}.{key}") if key in data else None


def _parse_model(raw: Any, label: str) -> ModelBinding:
    data = _mapping(raw, {"provider", "name", "base_url", "reasoning_effort"}, label)
    provider = _text(data.get("provider"), f"{label}.provider")
    name = _text(data.get("name"), f"{label}.name")
    base_url = (
        _text(data["base_url"], f"{label}.base_url") if "base_url" in data else None
    )
    effort = (
        _text(data["reasoning_effort"], f"{label}.reasoning_effort")
        if "reasoning_effort" in data
        else None
    )
    if effort is not None and effort not in EFFORTS:
        raise ValueError(
            f"{label}.reasoning_effort must be one of {', '.join(sorted(EFFORTS))}"
        )
    return ModelBinding(
        provider=provider, name=name, base_url=base_url, reasoning_effort=effort
    )


def _parse_models(raw: Any) -> dict[str, ModelBinding]:
    if raw is None:
        return {}
    if not isinstance(raw, dict) or not raw:
        raise ValueError("models must be a non-empty mapping")
    catalog: dict[str, ModelBinding] = {}
    for alias, entry in raw.items():
        key = validate_slug(alias, "models key")
        catalog[key] = _parse_model(entry, f"models.{key}")
    return catalog


def _resolve_profile_model(
    raw_model: Any,
    label: str,
    models: dict[str, ModelBinding],
    default_model: str | None,
) -> tuple[ModelBinding, str | None]:
    if raw_model is None:
        if default_model is None:
            raise ValueError(f"{label}.model is required unless default_model is set")
        return models[default_model], default_model
    if isinstance(raw_model, str):
        if raw_model not in models:
            raise ValueError(f"{label}.model must name a key in models: {raw_model}")
        return models[raw_model], raw_model
    return _parse_model(raw_model, f"{label}.model"), None


def _parse_profile_git(raw: Any, label: str) -> GitIdentity | None:
    if raw is None:
        return None
    data = _mapping(raw, {"name", "email"}, label)
    name = _text(data.get("name"), f"{label}.name")
    email = _text(data.get("email"), f"{label}.email")
    return GitIdentity(name=name, email=email)


def _parse_profiles(
    raw: Any,
    base_dir: Path,
    models: dict[str, ModelBinding],
    default_model: str | None,
) -> tuple[HermesProfile, ...]:
    if not isinstance(raw, list) or not raw:
        raise ValueError("hermes.profiles must be a non-empty list")
    profiles: list[HermesProfile] = []
    seen_ids: set[str] = set()
    seen_ports: set[int] = set()
    for idx, item in enumerate(raw):
        label = f"hermes.profiles[{idx}]"
        data = _mapping(
            item,
            {
                "id",
                "name",
                "role",
                "port",
                "model",
                "instructions",
                "env_file",
                "git",
                "mcp_servers",
                "zulip",
                "paperclip",
            },
            label,
        )
        pid = validate_slug(data.get("id"), f"{label}.id")
        if pid in seen_ids:
            raise ValueError(f"duplicate hermes profile id: {pid}")
        seen_ids.add(pid)
        port = _port(data.get("port"), f"{label}.port")
        if port in seen_ports:
            raise ValueError(f"duplicate hermes profile port: {port}")
        seen_ports.add(port)
        instructions = data.get("instructions", "")
        if not isinstance(instructions, str):
            raise ValueError(f"{label}.instructions must be a string")
        env_file = _opt_path(data, "env_file", base_dir, label)
        model_binding, model_key = _resolve_profile_model(
            data.get("model"), label, models, default_model
        )
        mcp_servers = parse_mcp_servers(data.get("mcp_servers"), f"{label}.mcp_servers")
        profile_paperclip = parse_profile_paperclip(
            data.get("paperclip"), f"{label}.paperclip"
        )
        if (
            profile_paperclip is not None
            and profile_paperclip.mcp_enabled
            and "paperclip" in mcp_servers
        ):
            raise ValueError(
                f"{label}.paperclip.mcp_enabled conflicts with {label}.mcp_servers.paperclip; "
                "configure only one"
            )
        profiles.append(
            HermesProfile(
                id=pid,
                name=_text(data.get("name", pid), f"{label}.name"),
                role=validate_slug(data.get("role", "general"), f"{label}.role"),
                port=port,
                model=model_binding,
                model_key=model_key,
                instructions=instructions.strip(),
                env_file=env_file,
                git=_parse_profile_git(data.get("git"), f"{label}.git"),
                mcp_servers=mcp_servers,
                zulip=parse_profile_zulip(
                    data.get("zulip"), f"{label}.zulip", base_dir
                ),
                paperclip=profile_paperclip,
            )
        )
    return tuple(profiles)


def _parse_hermes(
    raw: Any,
    base_dir: Path,
    models: dict[str, ModelBinding],
    default_model: str | None,
) -> HermesConfig:
    data = _mapping(
        raw,
        {
            "runtime",
            "executable",
            "listen_host",
            "image",
            "profiles",
            "include_campo_rules",
        },
        "hermes",
    )
    runtime = data.get("runtime", "host")
    if runtime not in HERMES_RUNTIMES:
        raise ValueError(f"hermes.runtime must be one of {', '.join(HERMES_RUNTIMES)}")
    executable = _text(data.get("executable", "hermes"), "hermes.executable")
    listen_host = _text(
        data.get("listen_host", DEFAULT_HERMES_LISTEN_HOST), "hermes.listen_host"
    )
    if any(ch.isspace() for ch in listen_host):
        raise ValueError("hermes.listen_host must not contain whitespace")
    image = _text(data["image"], "hermes.image") if "image" in data else None
    include_rules = data.get("include_campo_rules", True)
    if type(include_rules) is not bool:
        raise ValueError("hermes.include_campo_rules must be true or false")
    profiles = _parse_profiles(data.get("profiles"), base_dir, models, default_model)
    return HermesConfig(
        runtime=runtime,
        executable=executable,
        profiles=profiles,
        listen_host=listen_host,
        image=image,
        include_campo_rules=include_rules,
    )


def _parse_git_provider(raw: Any, base_dir: Path) -> GitProviderConfig:
    if raw is None:
        return GitProviderConfig()
    data = _mapping(
        raw, {"kind", "url", "repository", "token_env", "token_file"}, "git_provider"
    )
    kind = data.get("kind", "none")
    if kind not in GIT_PROVIDER_KINDS:
        raise ValueError(
            f"git_provider.kind must be one of {', '.join(GIT_PROVIDER_KINDS)}"
        )
    if kind == "none":
        return GitProviderConfig(kind="none")
    default_url = "https://api.github.com" if kind == "github" else ""
    url = _text(data.get("url", default_url), "git_provider.url")
    repo = _text(data.get("repository"), "git_provider.repository")
    if "/" not in repo:
        raise ValueError("git_provider.repository must be in owner/repo format")
    token_env = (
        _text(data["token_env"], "git_provider.token_env")
        if "token_env" in data
        else None
    )
    token_file = _opt_path(data, "token_file", base_dir, "git_provider")
    return GitProviderConfig(
        kind=kind, url=url, repository=repo, token_env=token_env, token_file=token_file
    )


def _parse_delivery(raw: Any, base_dir: Path) -> DeliveryConfig:
    if raw is None:
        return DeliveryConfig()
    data = _mapping(
        raw,
        {
            "enabled",
            "company_id",
            "project_id",
            "reviewer_pool",
            "lead",
            "interval_minutes",
            "sla_hours",
            "routing_file",
            "env_file",
        },
        "delivery",
    )
    enabled = data.get("enabled", False)
    if type(enabled) is not bool:
        raise ValueError("delivery.enabled must be true or false")
    if not enabled:
        return DeliveryConfig(enabled=False)
    company_id = _text(data.get("company_id"), "delivery.company_id")
    project_id = _text(data.get("project_id"), "delivery.project_id")
    reviewer_pool = validate_slug(
        data.get("reviewer_pool", "reviewer"), "delivery.reviewer_pool"
    )
    lead = _text(data["lead"], "delivery.lead") if data.get("lead") else ""
    interval = data.get("interval_minutes", DEFAULT_DELIVERY_INTERVAL_MINUTES)
    if (
        type(interval) is not int
        or not MIN_DELIVERY_INTERVAL_MINUTES
        <= interval
        <= MAX_DELIVERY_INTERVAL_MINUTES
    ):
        raise ValueError(
            "delivery.interval_minutes must be an integer between "
            f"{MIN_DELIVERY_INTERVAL_MINUTES} and {MAX_DELIVERY_INTERVAL_MINUTES}"
        )
    sla = data.get("sla_hours", DEFAULT_DELIVERY_SLA_HOURS)
    if type(sla) not in (int, float) or float(sla) < 0:
        raise ValueError("delivery.sla_hours must be a non-negative number")
    routing_file = _opt_path(data, "routing_file", base_dir, "delivery")
    env_file = _opt_path(data, "env_file", base_dir, "delivery")
    return DeliveryConfig(
        enabled=True,
        company_id=company_id,
        project_id=project_id,
        reviewer_pool=reviewer_pool,
        lead=lead,
        interval_minutes=interval,
        sla_hours=float(sla),
        routing_file=routing_file,
        env_file=env_file,
    )


def load(path: Path) -> HostConfig:
    """Load and validate a connected-host deployment YAML file."""
    raw = read_yaml(path)
    data = _mapping(
        raw,
        {
            "name",
            "state_dir",
            "models",
            "default_model",
            "paperclip",
            "hermes",
            "zulip",
            "git_provider",
            "delivery",
        },
        "host config",
    )
    name = validate_slug(data.get("name"), "name")
    models = _parse_models(data.get("models"))
    default_model: str | None = None
    if "default_model" in data:
        raw_default = data["default_model"]
        if not isinstance(raw_default, str) or raw_default not in models:
            raise ValueError("default_model must name a key in models")
        default_model = raw_default
    base_dir = path.resolve().parent
    # Mutable host runtime state (generated Compose files, 0600 secrets, and Hermes
    # homes) belongs under XDG_STATE_HOME (~/.local/state/campo/hosts/<name>) rather
    # than XDG_DATA_HOME (~/.local/share/campo/hosts/<name>). Existing deployments
    # that relied on the old default must move that directory or set state_dir
    # explicitly before running `campo host apply`; otherwise apply treats the new path
    # as empty, regenerates secrets, and leaves earlier services running at the old path.
    default_state = xdg_state_dir("hosts", name)
    state_dir = (
        _path(data["state_dir"], base_dir, "state_dir")
        if "state_dir" in data
        else default_state
    )
    paperclip = parse_paperclip_config(data.get("paperclip"))
    hermes = _parse_hermes(data.get("hermes"), base_dir, models, default_model)
    if any(p.port == paperclip.port for p in hermes.profiles):
        raise ValueError(
            f"hermes profile port cannot collide with paperclip.port ({paperclip.port})"
        )
    zulip = parse_zulip_config(data.get("zulip"))
    validate_host_zulip(zulip, hermes.profiles, paperclip)
    git_provider = _parse_git_provider(data.get("git_provider"), base_dir)
    delivery = _parse_delivery(data.get("delivery"), base_dir)
    if delivery.enabled and git_provider.kind == "none":
        raise ValueError("delivery.enabled requires git_provider.kind to be configured")
    return HostConfig(
        name=name,
        state_dir=state_dir,
        paperclip=paperclip,
        hermes=hermes,
        models=models,
        default_model=default_model,
        zulip=zulip,
        git_provider=git_provider,
        delivery=delivery,
    )
