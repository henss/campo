"""Pre-warmed isolated dynamic hiring slots for container-mode connected hosts."""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from control_plane.common.constants import CheckResult
from control_plane.common.yaml_io import write_private_once
from control_plane.host.compose_project import (
    compose_project_name,
    detect_legacy_volumes,
    legacy_volume_specs,
    write_compose_yaml,
)
from control_plane.host.internal_tls import INTERNAL_TLS_PROXY_HOST

if TYPE_CHECKING:
    from control_plane.host.config import HostConfig

# Shared pinned HAProxy digest from components/agent-runtime/hermes/hire/routes.compose.yml.
HAPROXY_IMAGE = (
    "haproxy@sha256:7430e63d3052198b18a40665b59a5826bc428e8bceb0c561d82258149ef855ee"
)
# Two pre-warmed slots fit comfortably on an 8+ GiB cloud VM (~1.5 GiB per slot
# plus standing profiles and Paperclip) while keeping parallel hires isolated.
# Capping at 8 slots prevents exhausting VM memory (~12 GiB) and port blocks.
DEFAULT_HIRE_SLOTS = 2
MIN_HIRE_SLOTS = 1
MAX_HIRE_SLOTS = 8
DEFAULT_BASE_GATEWAY_PORT = 8650
DEFAULT_BASE_DASHBOARD_PORT = 9150
# Start dedicated slot UIDs at 1011 to leave 1000..1010 free for the host operator
# and standing Hermes profiles while staying well below the 65534 container ceiling.
DEFAULT_BASE_UID = 1011
MIN_PORT = 1024
MAX_PORT = 65535
# Fixed in-slot loopback listeners inside `hermes-managed` (also used in routes.cfg).
SLOT_INTERNAL_DASHBOARD_PORT = 9119
SLOT_INTERNAL_GATEWAY_PORT = 18642
# Cap each slot at 1536 MiB RAM / 512 PIDs so two pre-warmed slots share an 8+ GiB
# VM alongside Paperclip and standing profiles without exhausting host memory or PIDs.
# Lower values risk OOM kills or EAGAIN during pytest/node worker pools; higher values
# let runaway hires starve the host. Test a real hired-slot build+test run before tuning.
SLOT_MEM_LIMIT = "1536m"
SLOT_PIDS_LIMIT = 512
POLICY_MOUNT_PATH = "/etc/paperclip/hire-policy.json"
HIRE_ROUTES_CONFIG_DIGEST_LABEL = "org.campo.routes-config-sha256"
HIRING_KEYS = frozenset(
    {
        "enabled",
        "slots",
        "base_gateway_port",
        "base_dashboard_port",
        "base_uid",
        "allow_reporting_line_hires",
        "model_env_file",
        "task_bridge_dir",
    }
)


@dataclass(frozen=True)
class HiringConfig:  # pylint: disable=too-many-instance-attributes
    """Configuration for pre-warmed dynamic hiring worker slots."""

    enabled: bool = False
    slots: int = DEFAULT_HIRE_SLOTS
    base_gateway_port: int = DEFAULT_BASE_GATEWAY_PORT
    base_dashboard_port: int = DEFAULT_BASE_DASHBOARD_PORT
    base_uid: int = DEFAULT_BASE_UID
    allow_reporting_line_hires: bool = True
    model_env_file: Path | None = None
    task_bridge_dir: Path | None = None


def _mapping(value: Any, allowed: frozenset[str], label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be a mapping")
    extra = sorted(set(value) - allowed)
    if extra:
        raise ValueError(f"{label} has unknown keys: {', '.join(extra)}")
    return value


def _int_range(value: Any, min_val: int, max_val: int, label: str) -> int:
    if type(value) is not int or not min_val <= value <= max_val:
        raise ValueError(f"{label} must be an integer between {min_val} and {max_val}")
    return value


def _opt_path(data: dict[str, Any], key: str, base_dir: Path) -> Path | None:
    if key not in data or data[key] is None:
        return None
    raw = data[key]
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(f"hiring.{key} must be a non-empty path string")
    resolved = Path(raw.strip()).expanduser()
    return resolved if resolved.is_absolute() else (base_dir / resolved).resolve()


def parse_hiring_config(
    raw: Any,
    base_dir: Path,
    *,
    runtime: str,
    internal_tls: bool = True,
    reserved_ports: set[int],
) -> HiringConfig:
    """Parse optional `hiring:` settings, off unless enabled."""
    data = {} if raw is None else _mapping(raw, HIRING_KEYS, "hiring")
    # Off by default because Paperclip rejects the generated hire-policy.json. Turning
    # the default on needs a test that loads the rendered file with Paperclip's policy
    # code, and one real hire that works.
    enabled = data.get("enabled", False)
    if type(enabled) is not bool:
        raise ValueError("hiring.enabled must be true or false")
    if not enabled:
        return HiringConfig(enabled=False)
    if runtime != "container":
        raise ValueError("hiring.enabled requires hermes.runtime: 'container'")
    if not internal_tls:
        raise ValueError("hiring.enabled requires hermes.internal_tls: true")
    slots = _int_range(
        data.get("slots", DEFAULT_HIRE_SLOTS),
        MIN_HIRE_SLOTS,
        MAX_HIRE_SLOTS,
        "hiring.slots",
    )
    gw_base = _int_range(
        data.get("base_gateway_port", DEFAULT_BASE_GATEWAY_PORT),
        MIN_PORT,
        MAX_PORT - slots + 1,
        "hiring.base_gateway_port",
    )
    dash_base = _int_range(
        data.get("base_dashboard_port", DEFAULT_BASE_DASHBOARD_PORT),
        MIN_PORT,
        MAX_PORT - slots + 1,
        "hiring.base_dashboard_port",
    )
    base_uid = _int_range(
        data.get("base_uid", DEFAULT_BASE_UID), 1000, 65000, "hiring.base_uid"
    )
    allow_rl = data.get("allow_reporting_line_hires", True)
    if type(allow_rl) is not bool:
        raise ValueError("hiring.allow_reporting_line_hires must be true or false")

    # Reserve the fixed in-slot loopback ports because HAProxy shares the slot's
    # network namespace and binds 0.0.0.0 on configured slot ports, which would collide.
    reserved = set(reserved_ports) | {
        SLOT_INTERNAL_DASHBOARD_PORT,
        SLOT_INTERNAL_GATEWAY_PORT,
    }
    for idx in range(slots):
        gw_port = gw_base + idx
        dash_port = dash_base + idx
        if gw_port in reserved or dash_port in reserved or gw_port == dash_port:
            raise ValueError(
                f"hiring slot {idx + 1} ports ({gw_port}/{dash_port}) collide with "
                "existing Paperclip, Hermes, or hiring ports"
            )
        reserved.update({gw_port, dash_port})
    return HiringConfig(
        enabled=True,
        slots=slots,
        base_gateway_port=gw_base,
        base_dashboard_port=dash_base,
        base_uid=base_uid,
        allow_reporting_line_hires=allow_rl,
        model_env_file=_opt_path(data, "model_env_file", base_dir),
        task_bridge_dir=_opt_path(data, "task_bridge_dir", base_dir),
    )


def hire_dir(state_dir: Path) -> Path:
    """Return the directory holding generated dynamic hiring Compose and tokens."""
    return state_dir / "hire"


def hire_policy_path(state_dir: Path) -> Path:
    """Return the path to the generated Paperclip hiring policy JSON."""
    return state_dir / "paperclip" / "hire-policy.json"


def slot_ports(cfg: HiringConfig, index: int) -> tuple[int, int]:
    """Return `(gateway_port, dashboard_port)` for 1-based slot `index`."""
    offset = index - 1
    return cfg.base_gateway_port + offset, cfg.base_dashboard_port + offset


def hire_tls_upstreams(config: HostConfig) -> list[tuple[int, str, int]]:
    """Return `(listen_port, upstream_host, upstream_port)` for TLS termination."""
    if not config.hiring.enabled:
        return []
    upstreams: list[tuple[int, str, int]] = []
    for idx in range(1, config.hiring.slots + 1):
        gw_port, dash_port = slot_ports(config.hiring, idx)
        # Target `hire-slot-<idx>` because `hire-slot-<idx>-routes` shares its
        # network namespace via `network_mode: service:` and has no Docker DNS entry.
        host = f"hire-slot-{idx}"
        upstreams.append((gw_port, host, gw_port))
        upstreams.append((dash_port, host, dash_port))
    return upstreams


def render_slot_routes_cfg(gateway_port: int, dashboard_port: int) -> str:
    """Render per-slot HAProxy routing with Hermes Dashboard Host rewrite."""
    return (
        "defaults\n"
        "    mode http\n"
        "    timeout connect 3s\n"
        # Match nginx INTERNAL_TLS_PROXY_TIMEOUT (300s) so long synchronous
        # Hermes gateway turns are not cut off early by HAProxy.
        "    timeout client 300s\n"
        "    timeout server 300s\n\n"
        "frontend slot_gateway\n"
        f"    bind 0.0.0.0:{gateway_port}\n"
        "    default_backend gateway\n\n"
        "frontend slot_dashboard\n"
        f"    bind 0.0.0.0:{dashboard_port}\n"
        "    default_backend management\n\n"
        "backend management\n"
        "    # Hermes Dashboard rejects non-loopback Host headers with HTTP 400.\n"
        f"    http-request set-header Host 127.0.0.1:{SLOT_INTERNAL_DASHBOARD_PORT}\n"
        f"    server dashboard 127.0.0.1:{SLOT_INTERNAL_DASHBOARD_PORT}\n\n"
        "backend gateway\n"
        f"    server profile 127.0.0.1:{SLOT_INTERNAL_GATEWAY_PORT}\n"
    )


def _slot_services(
    config: HostConfig,
    image: str,
    hdir: Path,
    idx: int,
) -> tuple[dict[str, Any], str]:
    hc = config.hiring
    gw_port, dash_port = slot_ports(hc, idx)
    uid = hc.base_uid + idx - 1
    prefix = f"hire-slot-{idx}"
    vol_hermes = f"{prefix}-data"
    vol_sup = f"{prefix}-supervisor"
    token_file = hdir / f"{prefix}-admin.token"
    write_private_once(token_file, secrets.token_urlsafe(32) + "\n")
    routes_file = hdir / f"{prefix}-routes.cfg"
    routes_cfg = render_slot_routes_cfg(gw_port, dash_port)
    routes_file.write_text(routes_cfg, encoding="utf-8")
    routes_digest = hashlib.sha256(routes_cfg.encode("utf-8")).hexdigest()

    # Worker slots stay least-privilege: never mount PAPERCLIP_API_KEY or github.token.
    # Mount only `subpath: active` at /opt/data so the same-UID worker cannot see
    # /var/lib/hermes-slot/admin.token or retired/ archives at the volume root.
    worker_vols: list[dict[str, Any] | str] = [
        {
            "type": "volume",
            "source": vol_hermes,
            "target": "/opt/data",
            "volume": {"subpath": "active"},
        },
        f"{vol_sup}:/run/hermes-service",
    ]
    if hc.task_bridge_dir is not None:
        worker_vols.append(f"{hc.task_bridge_dir}:/opt/native-hire/task-helper:ro")
    worker_env: dict[str, str] = {
        "HERMES_DISABLE_LAZY_INSTALLS": "1",
        "HERMES_DASHBOARD": "0",
        "HERMES_UID": str(uid),
        "HERMES_GID": str(uid),
    }
    # `sleep infinity` + shared `/run/hermes-service` matches the external-controller
    # contract in components/agent-runtime/hermes/hire/worker.compose.yml and
    # image/hermes-managed-profile.patch so the Dashboard container drives s6.
    worker_svc: dict[str, Any] = {
        "image": image,
        "command": ["sleep", "infinity"],
        "depends_on": {
            f"{prefix}-store": {"condition": "service_completed_successfully"}
        },
        "networks": ["campo_host"],
        "environment": worker_env,
        "volumes": worker_vols,
        "mem_limit": SLOT_MEM_LIMIT,
        "pids_limit": SLOT_PIDS_LIMIT,
        "security_opt": ["no-new-privileges:true"],
        "restart": "unless-stopped",
    }
    if hc.model_env_file is not None:
        worker_svc["env_file"] = [str(hc.model_env_file)]

    services: dict[str, Any] = {
        f"{prefix}-store": {
            "image": image,
            # Provision slot dirs and copy the 0600 host admin token with owner-only
            # mode 0400 matching the Dashboard UID so host files never become world-readable.
            "entrypoint": [
                "sh",
                "-c",
                f"install -d -m 0700 -o {uid} -g {uid} "
                "/var/lib/hermes-slot/active /var/lib/hermes-slot/retired "
                f"&& install -m 0400 -o {uid} -g {uid} "
                "/run/secrets/host-admin.token /var/lib/hermes-slot/admin.token",
            ],
            "network_mode": "none",
            "volumes": [
                f"{vol_hermes}:/var/lib/hermes-slot",
                f"{token_file}:/run/secrets/host-admin.token:ro",
            ],
        },
        prefix: worker_svc,
        f"{prefix}-dashboard": {
            "image": image,
            "entrypoint": ["/opt/hermes/.venv/bin/hermes"],
            "init": True,
            "command": ["dashboard", "--host", "127.0.0.1", "--no-open"],
            "depends_on": {
                f"{prefix}-store": {"condition": "service_completed_successfully"}
            },
            "network_mode": f"service:{prefix}",
            "user": f"{uid}:{uid}",
            "environment": {
                "HOME": "/opt/data",
                "HERMES_HOME": "/opt/data",
                "HERMES_DASHBOARD_SESSION_TOKEN": "file:/var/lib/hermes-slot/admin.token",
                "HERMES_EXTERNAL_S6_CONTROLLER": "1",
                "HERMES_SLOT_ARCHIVE": "/var/lib/hermes-slot/retired",
                "GATEWAY_HEALTH_URL": "http://127.0.0.1:18642/health",
            },
            "security_opt": ["no-new-privileges:true"],
            "volumes": [
                {
                    "type": "volume",
                    "source": vol_hermes,
                    "target": "/opt/data",
                    "volume": {"subpath": "active"},
                },
                f"{vol_hermes}:/var/lib/hermes-slot",
                f"{vol_sup}:/run/hermes-service",
            ],
            "restart": "unless-stopped",
        },
        f"{prefix}-routes": {
            "image": HAPROXY_IMAGE,
            "command": ["haproxy", "-f", "/usr/local/etc/haproxy/haproxy.cfg"],
            "network_mode": f"service:{prefix}",
            # Label forces Docker Compose to recreate HAProxy when slot ports change.
            "labels": {HIRE_ROUTES_CONFIG_DIGEST_LABEL: routes_digest},
            "security_opt": ["no-new-privileges:true"],
            "volumes": [f"{routes_file}:/usr/local/etc/haproxy/haproxy.cfg:ro"],
            "restart": "unless-stopped",
        },
    }
    return services, prefix


def render_hire_policy(config: HostConfig, hdir: Path) -> dict[str, Any]:
    """Build Paperclip's `hire-policy.json` matching the rendered worker slots."""
    hc = config.hiring
    use_tls = config.hermes.internal_tls
    scheme = "https" if use_tls else "http"
    slots = []
    for idx in range(1, hc.slots + 1):
        gw_port, dash_port = slot_ports(hc, idx)
        host = INTERNAL_TLS_PROXY_HOST if use_tls else f"hire-slot-{idx}"
        slots.append(
            {
                "port": gw_port,
                "adminUrl": f"{scheme}://{host}:{dash_port}",
                "adminTokenFile": f"/run/secrets/hire-slot-{idx}-admin.token",
            }
        )
    policy: dict[str, Any] = {
        "allowReportingLineHires": hc.allow_reporting_line_hires,
        "gatewayHost": f"{scheme}://{INTERNAL_TLS_PROXY_HOST}"
        if use_tls
        else "http://hire-slot-1",
        "slots": slots,
        "paperclipApiUrl": f"http://paperclip:{config.paperclip.port}",
    }
    if config.paperclip.company_id:
        policy["companyId"] = config.paperclip.company_id
    if config.paperclip.project_id:
        policy["projectId"] = config.paperclip.project_id
    _ = hdir
    return policy


def apply_hire_policy_to_paperclip(
    server_service: dict[str, Any], config: HostConfig, state_dir: Path
) -> None:
    """Mount `hire-policy.json` and per-slot Dashboard tokens into Paperclip."""
    if not config.hiring.enabled:
        return
    hdir = hire_dir(state_dir)
    policy_file = hire_policy_path(state_dir)
    server_service["environment"]["PAPERCLIP_HERMES_PROFILE_POLICY_FILE"] = (
        POLICY_MOUNT_PATH
    )
    server_service["volumes"].append(f"{policy_file}:{POLICY_MOUNT_PATH}:ro")
    for idx in range(1, config.hiring.slots + 1):
        token_file = hdir / f"hire-slot-{idx}-admin.token"
        server_service["volumes"].append(
            f"{token_file}:/run/secrets/hire-slot-{idx}-admin.token:ro"
        )


def render_hiring(
    config: HostConfig, images: dict[str, str], network_name: str
) -> tuple[Path | None, Path | None]:
    """Render dynamic hiring Compose, per-slot admin tokens, and Paperclip policy."""
    if not config.hiring.enabled:
        return None, None
    hdir = hire_dir(config.state_dir)
    hdir.mkdir(parents=True, exist_ok=True)
    os.chmod(hdir, 0o700)
    image = config.hermes.image or images["hermes_managed"]
    services: dict[str, Any] = {}
    volumes: dict[str, Any] = {}
    for idx in range(1, config.hiring.slots + 1):
        slot_svcs, prefix = _slot_services(config, image, hdir, idx)
        services.update(slot_svcs)
        volumes[f"{prefix}-data"] = {}
        volumes[f"{prefix}-supervisor"] = {}
    compose_path = hdir / "compose.yaml"
    vol_names = tuple(volumes)
    legacy_project = compose_path.parent.name
    legacy_vols = detect_legacy_volumes(
        compose_path, vol_names, legacy_project=legacy_project
    )
    write_compose_yaml(
        compose_path,
        {
            "name": compose_project_name(config.name, "hire"),
            "services": services,
            "volumes": legacy_volume_specs(vol_names, legacy_vols, legacy_project),
            "networks": {"campo_host": {"name": network_name, "external": True}},
        },
    )
    policy_file = hire_policy_path(config.state_dir)
    policy_file.parent.mkdir(parents=True, exist_ok=True)
    policy_file.write_text(
        json.dumps(render_hire_policy(config, hdir), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return compose_path, policy_file


def doctor_hiring(config: HostConfig) -> list[CheckResult]:
    """Verify generated hire policy and per-slot `0600` admin token files."""
    if not config.hiring.enabled:
        return []
    hdir = hire_dir(config.state_dir)
    policy_file = hire_policy_path(config.state_dir)
    checks = [
        CheckResult(
            "hiring:policy",
            "hire-policy.json",
            policy_file.is_file(),
            "present" if policy_file.is_file() else f"missing ({policy_file})",
            ""
            if policy_file.is_file()
            else "Run `campo host apply` to generate hiring policy.",
        )
    ]
    for idx in range(1, config.hiring.slots + 1):
        tok = hdir / f"hire-slot-{idx}-admin.token"
        ok = tok.is_file() and stat.S_IMODE(tok.stat().st_mode) == 0o600
        checks.append(
            CheckResult(
                f"hiring:slot-{idx}",
                f"admin token ({tok.name})",
                ok,
                "0600 present" if ok else f"missing or insecure ({tok})",
                "" if ok else "Run `campo host apply` to generate slot admin tokens.",
            )
        )
    if config.hiring.model_env_file is not None:
        mfile = config.hiring.model_env_file
        ok = mfile.is_file() and stat.S_IMODE(mfile.stat().st_mode) == 0o600
        checks.append(
            CheckResult(
                "hiring:model_env",
                f"model env ({mfile.name})",
                ok,
                "0600 present" if ok else f"missing or insecure ({mfile})",
                "" if ok else f"Ensure {mfile} exists with mode 0600.",
            )
        )
    return checks
