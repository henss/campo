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
from control_plane.common.yaml_io import read_yaml
from control_plane.host import approvals, browser_config
from control_plane.host.container_resources import (
    ContainerResources,
    parse_profile_resources,
    parse_resources_checked,
    validate_hiring_resources,
)
from control_plane.host.delivery import (
    DEFAULT_DELIVERY_INTERVAL_MINUTES as DEFAULT_DELIVERY_INTERVAL_MINUTES,
)
from control_plane.host.delivery import (
    DEFAULT_DELIVERY_SLA_HOURS as DEFAULT_DELIVERY_SLA_HOURS,
)
from control_plane.host.delivery import (
    MAX_DELIVERY_INTERVAL_MINUTES as MAX_DELIVERY_INTERVAL_MINUTES,
)
from control_plane.host.delivery import (
    MIN_DELIVERY_INTERVAL_MINUTES as MIN_DELIVERY_INTERVAL_MINUTES,
)
from control_plane.host.delivery import DeliveryConfig as DeliveryConfig
from control_plane.host.delivery import parse_delivery_config
from control_plane.host.discussions.config import validate_host_discussions
from control_plane.host.feedback.config import FeedbackConfig, parse_host_feedback
from control_plane.host.git_provider import (
    GIT_PROVIDER_KINDS as GIT_PROVIDER_KINDS,
)
from control_plane.host.git_provider import (
    GitProviderConfig as GitProviderConfig,
)
from control_plane.host.git_provider import parse_git_provider as _parse_git_provider
from control_plane.host.hermes_types import (
    DEFAULT_HERMES_LISTEN_HOST as DEFAULT_HERMES_LISTEN_HOST,
)
from control_plane.host.hermes_types import HermesConfig as HermesConfig
from control_plane.host.hiring import HiringConfig as HiringConfig
from control_plane.host.hiring import parse_hiring_config
from control_plane.host.mcp import McpServerConfig, parse_mcp_servers
from control_plane.host.model_bindings import ModelBinding as ModelBinding
from control_plane.host.model_bindings import allowance_settings
from control_plane.host.model_bindings import parse_models as _parse_models
from control_plane.host.model_bindings import (
    resolve_profile_model as _resolve_profile_model,
)
from control_plane.host.paperclip_tools import (
    DEFAULT_PAPERCLIP_PORT as DEFAULT_PAPERCLIP_PORT,
)
from control_plane.host.paperclip_tools import PaperclipConfig as PaperclipConfig
from control_plane.host.paperclip_tools import (
    ProfilePaperclipConfig as ProfilePaperclipConfig,
)
from control_plane.host.paperclip_tools import (
    parse_paperclip_config,
    parse_profile_paperclip,
)
from control_plane.host.readonly_mounts import ReadonlyMount, parse_mounts
from control_plane.host.scorecard import ScorecardConfig as ScorecardConfig
from control_plane.host.scorecard import parse_scorecard_config
from control_plane.host.storage.policy import (
    ArchiveRetention,
    DumpRetention,
    parse_archives,
    parse_retention,
)
from control_plane.host.zulip import ProfileZulipConfig as ProfileZulipConfig
from control_plane.host.zulip import ZulipConfig as ZulipConfig
from control_plane.host.zulip import (
    parse_profile_zulip,
    parse_zulip_config,
    validate_host_zulip,
)
from control_plane.host.zulip_paperclip import validate_zulip_proxy_upstream

HERMES_RUNTIMES = ("host", "container")
# Standard unprivileged TCP port range so host configs cannot bind privileged
# system ports (<1024) or invalid port numbers.
MIN_PORT = 1024
MAX_PORT = 65535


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
    # Defaults to False (fail closed) so non-coding profiles never receive the
    # configured Git credential; opt in explicitly with `git_access: true`.
    git_access: bool = False
    mcp_servers: dict[str, McpServerConfig] = field(default_factory=dict)
    zulip: ProfileZulipConfig | None = None
    paperclip: ProfilePaperclipConfig | None = None
    archive_retention: ArchiveRetention | None = None
    dump_retention: DumpRetention | None = None
    readonly_mounts: tuple[ReadonlyMount, ...] = ()
    approvals: str | None = None
    # Container-only limits; wins per field over hermes.resources.
    resources: ContainerResources = field(default_factory=ContainerResources)


@dataclass(frozen=True)
class HostConfig:  # pylint: disable=too-many-instance-attributes
    name: str
    state_dir: Path
    paperclip: PaperclipConfig
    hermes: HermesConfig
    models: dict[str, ModelBinding] = field(default_factory=dict)
    default_model: str | None = None
    allowance: dict[str, Any] | None = None
    zulip: ZulipConfig = field(default_factory=ZulipConfig)
    git_provider: GitProviderConfig = field(default_factory=GitProviderConfig)
    delivery: DeliveryConfig = field(default_factory=DeliveryConfig)
    scorecard: ScorecardConfig = field(default_factory=ScorecardConfig)
    hiring: HiringConfig = field(default_factory=HiringConfig)
    feedback: FeedbackConfig = field(default_factory=FeedbackConfig)
    # Resolved access is present only when browser publishing was requested and
    # configuration loading was allowed to read connections.yml.
    browser_access: dict[str, Any] | None = None


def _mapping(value: Any, allowed: set[str], label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be a mapping")
    if extra := sorted(set(value) - allowed):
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


def _opt_text(data: dict[str, Any], key: str, prefix: str) -> str | None:
    return _text(data[key], f"{prefix}.{key}") if key in data else None


def _parse_profile_git(raw: Any, label: str) -> GitIdentity | None:
    if raw is None:
        return None
    data = _mapping(raw, {"name", "email"}, label)
    return GitIdentity(
        name=_text(data.get("name"), f"{label}.name"),
        email=_text(data.get("email"), f"{label}.email"),
    )


def _parse_profiles(  # noqa: PLR0913 -- shared model catalog plus runtime context
    hermes: dict[str, Any],
    base_dir: Path,
    models: dict[str, ModelBinding],
    default_model: str | None,
    *,
    runtime: str = "host",
    hermes_resources: ContainerResources,
) -> tuple[HermesProfile, ...]:
    raw = hermes.get("profiles")
    default_approvals = approvals.parse_approvals(hermes, "hermes")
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
                "git_access",
                "readonly_mounts",
                "archive_retention",
                "dump_retention",
                "mcp_servers",
                "zulip",
                "paperclip",
                "approvals",
                "resources",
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
        git_access = False if data.get("git_access") is None else data["git_access"]
        if type(git_access) is not bool:
            raise ValueError(f"{label}.git_access must be a boolean")
        model_binding, model_key = _resolve_profile_model(
            data.get("model"), label, models, default_model
        )
        mcp_servers = parse_mcp_servers(
            data.get("mcp_servers"), f"{label}.mcp_servers", runtime=runtime
        )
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
                "set paperclip.mcp_enabled: false or configure only one"
            )
        resources = parse_profile_resources(data, label, runtime, hermes_resources)
        profiles.append(
            HermesProfile(
                id=pid,
                name=_text(data.get("name", pid), f"{label}.name"),
                role=validate_slug(data.get("role", "general"), f"{label}.role"),
                port=port,
                model=model_binding,
                model_key=model_key,
                instructions=instructions.strip(),
                env_file=_opt_path(data, "env_file", base_dir, label),
                readonly_mounts=parse_mounts(data, runtime, label),
                git=_parse_profile_git(data.get("git"), f"{label}.git"),
                git_access=git_access,
                mcp_servers=mcp_servers,
                zulip=parse_profile_zulip(
                    data.get("zulip"), f"{label}.zulip", base_dir
                ),
                paperclip=profile_paperclip,
                archive_retention=parse_archives(data, label),
                dump_retention=parse_retention(data, label),
                approvals=approvals.parse_approvals(data, label) or default_approvals,
                resources=resources,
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
            "approvals",
            "include_campo_rules",
            "internal_tls",
            "resources",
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
    image = _opt_text(data, "image", "hermes")
    include_rules = data.get("include_campo_rules", True)
    if type(include_rules) is not bool:
        raise ValueError("hermes.include_campo_rules must be true or false")
    internal_tls = data.get("internal_tls", runtime == "container")
    if type(internal_tls) is not bool:
        raise ValueError("hermes.internal_tls must be true or false")
    if "internal_tls" in data and internal_tls and runtime != "container":
        raise ValueError(
            "hermes.internal_tls is only supported when hermes.runtime is container"
        )
    resources = parse_resources_checked(
        data.get("resources"), "hermes.resources", runtime=runtime
    )
    # shm vs mem is checked on the merged profile/hiring values below,
    # not on this layer alone: a profile may raise mem_limit.
    profiles = _parse_profiles(
        data,
        base_dir,
        models,
        default_model,
        runtime=runtime,
        hermes_resources=resources,
    )
    return HermesConfig(
        runtime=runtime,
        executable=executable,
        profiles=profiles,
        listen_host=listen_host,
        image=image,
        include_campo_rules=include_rules,
        internal_tls=internal_tls if runtime == "container" else False,
        resources=resources,
    )


def load(
    path: Path,
    *,
    preserve_state_links: bool = False,
    resolve_browser_access: bool = True,
) -> HostConfig:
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
            "routing",
            "scorecard",
            "hiring",
            "feedback",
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
    # Mutable host runtime state belongs under XDG_STATE_HOME rather than
    # XDG_DATA_HOME; existing deployments must move it or set state_dir explicitly
    # before `campo host apply`.
    default_state = xdg_state_dir("hosts", name)
    if "state_dir" not in data:
        state_dir = default_state
    elif preserve_state_links:
        state_dir = base_dir / Path(_text(data["state_dir"], "state_dir")).expanduser()
    else:
        state_dir = _path(data["state_dir"], base_dir, "state_dir")
    paperclip = parse_paperclip_config(data.get("paperclip"))
    paperclip_raw = data.get("paperclip")
    public_url_explicit = (
        isinstance(paperclip_raw, dict) and "public_url" in paperclip_raw
    )
    paperclip, browser = browser_config.resolve_host(
        name,
        paperclip,
        resolve_browser_access,
        public_url_explicit=public_url_explicit,
    )
    hermes = _parse_hermes(data.get("hermes"), base_dir, models, default_model)
    if any(p.port == paperclip.port for p in hermes.profiles):
        raise ValueError(
            f"hermes profile port cannot collide with paperclip.port ({paperclip.port})"
        )
    zulip = parse_zulip_config(data.get("zulip"), base_dir)
    validate_host_zulip(zulip, hermes.profiles, paperclip)
    validate_zulip_proxy_upstream(
        zulip, runtime=hermes.runtime, internal_tls=hermes.internal_tls
    )
    validate_host_discussions(zulip, hermes.profiles, models)
    git_provider = _parse_git_provider(data.get("git_provider"), base_dir)
    delivery = parse_delivery_config(
        data.get("delivery"),
        base_dir,
        paperclip=paperclip,
        git_provider=git_provider,
    )
    if delivery.enabled and git_provider.kind == "none":
        raise ValueError("delivery.enabled requires git_provider.kind to be configured")
    if (
        git_provider.kind != "none"
        and not git_provider.repository
        and not delivery.targets
        and git_provider.agent_token_file is None
    ):
        raise ValueError(
            "git_provider.repository must be a non-empty string unless delivery.targets is set or Forgejo has agent_token_file"
        )
    scorecard = parse_scorecard_config(
        data.get("scorecard"),
        base_dir,
        paperclip=paperclip,
        git_provider=git_provider,
        delivery=delivery,
    )
    feedback = parse_host_feedback(
        data.get("feedback"), base_dir, hermes=hermes, paperclip_port=paperclip.port
    )
    hiring = parse_hiring_config(
        data.get("hiring"),
        base_dir,
        runtime=hermes.runtime,
        internal_tls=hermes.internal_tls,
        reserved_ports={p.port for p in hermes.profiles}
        | {paperclip.port}
        | ({feedback.port} if feedback.enabled else set()),
    )
    validate_hiring_resources(
        hiring.resources, hermes.resources, enabled=hiring.enabled
    )
    return HostConfig(
        allowance=allowance_settings(
            data.get("routing", {}), hermes.profiles, delivery.routing_file
        ),
        name=name,
        state_dir=state_dir,
        paperclip=paperclip,
        hermes=hermes,
        models=models,
        default_model=default_model,
        zulip=zulip,
        git_provider=git_provider,
        delivery=delivery,
        scorecard=scorecard,
        hiring=hiring,
        feedback=feedback,
        browser_access=browser,
    )
