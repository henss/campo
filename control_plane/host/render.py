"""Render connected-host Compose files, Hermes profiles, and user systemd units."""

import os
import secrets
from pathlib import Path
from typing import Any

import yaml

from control_plane.catalog.pins import REPO_ROOT
from control_plane.catalog.pins import pinned_images as pinned_images
from control_plane.chat.zulip import apply_zulip_config
from control_plane.common.constants import xdg_config_dir
from control_plane.common.yaml_io import write_private_once
from control_plane.host.config import HermesProfile, HostConfig
from control_plane.host.delivery import (
    delivery_service_name,
    delivery_service_unit,
    delivery_timer_name,
    delivery_timer_unit,
)
from control_plane.host.mcp import render_mcp_servers
from control_plane.host.paperclip_tools import (
    PaperclipConfig,
    profile_paperclip_env,
    render_paperclip_mcp_entry,
)
from control_plane.host.practices import compose_soul, write_host_skills
from control_plane.host.zulip import profile_zulip_env
from control_plane.systemd import ServiceSpec, render_service

CONTAINER_SKILLS_DIR = "/opt/campo-skills"
# Matches Campo's sandbox worker safety limits (control_plane/sandbox/worker_limits.py
# and components/agent-runtime/hermes/hire/worker.compose.yml) so a runaway agent cannot
# exhaust a shared cloud VM's memory or process table. Retest under concurrent builds or
# browser checks before lowering these defaults.
CONTAINER_MEM_LIMIT = "1536m"
CONTAINER_PIDS_LIMIT = 512
MIN_CONTAINER_ID = 1
MAX_CONTAINER_ID = 65534


def _profile_host_ids(profile_dir: Path) -> tuple[int, int] | None:
    if profile_dir.exists():
        info = profile_dir.stat()
        uid, gid = info.st_uid, info.st_gid
    else:
        uid, gid = os.getuid(), os.getgid()
    if (
        MIN_CONTAINER_ID <= uid <= MAX_CONTAINER_ID
        and MIN_CONTAINER_ID <= gid <= MAX_CONTAINER_ID
    ):
        return uid, gid
    return None


def host_network_name(host_name: str) -> str:
    """Return the shared Docker bridge name joining Paperclip and container Hermes."""
    return f"campo-host-{host_name}"


def _git_identity_env(profile: HermesProfile) -> dict[str, str]:
    if profile.git is None:
        return {}
    return {
        "GIT_AUTHOR_NAME": profile.git.name,
        "GIT_COMMITTER_NAME": profile.git.name,
        "GIT_AUTHOR_EMAIL": profile.git.email,
        "GIT_COMMITTER_EMAIL": profile.git.email,
    }


def paperclip_compose(config: HostConfig, images: dict[str, str]) -> dict[str, Any]:
    """Build Paperclip Docker Compose referencing host.docker.internal for host Hermes."""
    port = config.paperclip.port
    image = config.paperclip.image or images["paperclip"]
    container_runtime = config.hermes.runtime == "container"
    db_service: dict[str, Any] = {
        "image": images["paperclip_db"],
        "volumes": ["pgdata:/var/lib/postgresql"],
        "environment": {
            "PGDATA": "/var/lib/postgresql",
            "POSTGRES_USER": "paperclip",
            "POSTGRES_DB": "paperclip",
            "POSTGRES_PASSWORD": "${PAPERCLIP_DB_PASSWORD:?Set database password}",
        },
        "healthcheck": {
            "test": [
                "CMD",
                "pg_isready",
                "-h",
                "127.0.0.1",
                "-U",
                "paperclip",
                "-d",
                "paperclip",
            ],
            "interval": "41s",
            # start_interval requires Docker >= 25.0 and Compose >= 2.20.2
            # (older engines reject it or wait the full steady interval).
            "start_interval": "5s",
            "timeout": "3s",
            "retries": 3,
            "start_period": "60s",
        },
        "restart": "unless-stopped",
    }
    server_service: dict[str, Any] = {
        "image": image,
        "stop_grace_period": "120s",
        "depends_on": {"db": {"condition": "service_healthy"}},
        # Lets containerized Paperclip reach native host Hermes gateways
        # listening on the host without disabling container networking.
        "extra_hosts": ["host.docker.internal:host-gateway"],
        "ports": [f"127.0.0.1:{port}:{port}"],
        "environment": {
            "PORT": str(port),
            "DATABASE_URL": "${PAPERCLIP_DATABASE_URL:?Set database URL}",
            "BETTER_AUTH_SECRET": "${BETTER_AUTH_SECRET:?Set BETTER_AUTH_SECRET}",
            "PAPERCLIP_PUBLIC_URL": config.paperclip.public_url,
            # Paperclip's Better Auth layer requires explicit base-URL mode pinned
            # to PAPERCLIP_PUBLIC_URL when accessed over loopback port-forwards or
            # reverse proxies; changing this mode or mismatching public_url breaks
            # auth callback and session redirects.
            "PAPERCLIP_AUTH_BASE_URL_MODE": "explicit",
            "PAPERCLIP_AUTH_PUBLIC_BASE_URL": config.paperclip.public_url,
            "PAPERCLIP_DEPLOYMENT_MODE": "authenticated",
            "PAPERCLIP_DEPLOYMENT_EXPOSURE": "private",
            # Keep the heartbeat scheduler enabled by default so assigned tasks and
            # recurring routines wake Hermes gateways without manual triggers.
            # Disabling it stops automatic heartbeats and routines (useful only for
            # UI-only checks without background LLM spend).
            "HEARTBEAT_SCHEDULER_ENABLED": "true",
        },
        "volumes": ["paperclip:/paperclip"],
        "healthcheck": {
            "test": [
                "CMD-SHELL",
                (
                    f'curl -fsS "http://127.0.0.1:{port}/api/health" '
                    '| grep -Eq \'"status"[[:space:]]*:[[:space:]]*"ok"\''
                ),
            ],
            "interval": "31s",
            # start_interval requires Docker >= 25.0 and Compose >= 2.20.2.
            "start_interval": "5s",
            "timeout": "4s",
            "retries": 3,
            "start_period": "120s",
        },
        # Matches
        # components/orchestration/paperclip/deploy/templates/paperclip.compose.yml.j2:
        # caps runaway child processes while leaving headroom for the Node server,
        # plugin workers, and concurrent requests. Exceeding this limit fails new
        # process spawns with EAGAIN; retest under concurrent load before lowering.
        "pids_limit": 2048,
        "restart": "unless-stopped",
    }
    compose: dict[str, Any] = {
        "services": {"db": db_service, "server": server_service},
        "volumes": {"pgdata": {}, "paperclip": {}},
    }
    if container_runtime:
        # Matches components/orchestration/paperclip/deploy/templates/paperclip.compose.yml.j2:
        # allow the internal `paperclip` alias in private/authenticated mode so Hermes
        # requests to `http://paperclip:<port>` do not fail with HTTP 403.
        server_service["environment"]["PAPERCLIP_ALLOWED_HOSTNAMES"] = "paperclip"
        # Keep PostgreSQL on Paperclip's private default network while joining only the
        # Paperclip server and Hermes containers on `campo_host` so agents can reach
        # `http://paperclip:<port>` without accessing the database directly.
        db_service["networks"] = ["default"]
        server_service["networks"] = {
            "default": {},
            "campo_host": {"aliases": ["paperclip"]},
        }
        compose["networks"] = {
            "default": {},
            "campo_host": {"name": host_network_name(config.name)},
        }
    return compose


def _paperclip_api_url(paperclip: PaperclipConfig, runtime: str) -> str:
    host = "127.0.0.1" if runtime == "host" else "paperclip"
    return f"http://{host}:{paperclip.port}"


def hermes_profile_config(
    profile: HermesProfile,
    *,
    skills_dir: str | None = None,
    paperclip: PaperclipConfig | None = None,
    runtime: str = "host",
    zulip_ingress: str = "paperclip",
) -> dict[str, Any]:
    """Minimal Hermes config.yaml keeping Hermes defaults and explicit model binding."""
    model: dict[str, Any] = {
        "provider": profile.model.provider,
        "default": profile.model.name,
    }
    if profile.model.base_url:
        model["base_url"] = profile.model.base_url
    if profile.model.reasoning_effort:
        model["reasoning_effort"] = profile.model.reasoning_effort
    cfg: dict[str, Any] = {"model": model, "gateway": {"standalone": True}}
    if skills_dir:
        # Depends on Hermes `skills.external_dirs` support (verified on the pinned
        # CAMPO_HERMES_MANAGED_IMAGE in components/build/pins.env). If absent in a
        # different Hermes version, skills silently stop loading; verify with
        # `hermes skills list` and `tools.skills_tool.skill_view` before bumping Hermes.
        cfg["skills"] = {"external_dirs": [skills_dir]}
    mcp_servers = render_mcp_servers(profile.mcp_servers) if profile.mcp_servers else {}
    if profile.paperclip is not None and profile.paperclip.mcp_enabled:
        effective_paperclip = paperclip or PaperclipConfig()
        mcp_servers["paperclip"] = render_paperclip_mcp_entry(
            _paperclip_api_url(effective_paperclip, runtime),
            effective_paperclip,
            profile.paperclip,
            profile.role,
        )
    if mcp_servers:
        # Depends on Hermes `mcp_servers` and `tools` filtering support
        # (verified via mcp_tool_config and mcp_security on the pinned image).
        cfg["mcp_servers"] = mcp_servers
    # Only enable Hermes's direct Zulip plugin under legacy `ingress: hermes`. Enabling
    # it alongside Paperclip's native Zulip receiver double-polls the same bot account
    # and produces duplicate replies.
    if (
        profile.zulip is not None
        and profile.zulip.enabled
        and zulip_ingress == "hermes"
    ):
        apply_zulip_config(cfg)
    return cfg


def _zulip_env_map(config: HostConfig, profile: HermesProfile) -> dict[str, str]:
    if not config.zulip.enabled or config.zulip.ingress != "hermes":
        return {}
    resolved = profile_zulip_env(config.zulip, profile, config.hermes.profiles)
    return resolved if resolved else {"ZULIP_SITE": config.zulip.url}


def systemd_unit_name(host_name: str, profile_id: str) -> str:
    return f"campo-hermes-{host_name}-{profile_id}.service"


def hermes_systemd_unit(
    config: HostConfig,
    profile: HermesProfile,
    profile_dir: Path,
    gateway_env: Path,
) -> str:
    """Render a user systemd unit for one native host Hermes identity."""
    environment = [
        ("HERMES_HOME", str(profile_dir)),
        ("API_SERVER_HOST", config.hermes.listen_host),
        ("API_SERVER_PORT", str(profile.port)),
        ("PAPERCLIP_API_URL", _paperclip_api_url(config.paperclip, "host")),
    ]
    for key, value in profile_paperclip_env(
        config.paperclip, profile.paperclip
    ).items():
        environment.append((key, value))
    for key, value in _zulip_env_map(config, profile).items():
        environment.append((key, value))
    for key, value in _git_identity_env(profile).items():
        environment.append((key, value))
    env_files = [str(gateway_env)]
    if profile.env_file is not None:
        env_files.append(f"-{profile.env_file}")
    # Systemd requires an absolute path in ExecStart; wrap bare command names with
    # /usr/bin/env so the unit passes `systemd-analyze verify` while resolving PATH.
    exe = config.hermes.executable
    exec_start = (
        f"{exe} gateway run"
        if Path(exe).is_absolute()
        else f"/usr/bin/env {exe} gateway run"
    )
    return render_service(
        ServiceSpec(
            description=(
                f"Campo Hermes identity {profile.name} ({config.name}/{profile.id})"
            ),
            service_type="simple",
            after=("network-online.target",),
            working_directory=profile_dir,
            environment=tuple(environment),
            environment_files=tuple(env_files),
            exec_start=exec_start,
            restart="on-failure",
            restart_sec=5,
            wanted_by="default.target",
        )
    )


def hermes_container_compose(
    config: HostConfig,
    images: dict[str, str],
    hermes_root: Path,
    *,
    skills_root: Path | None = None,
) -> dict[str, Any]:
    """Render Docker Compose when `hermes.runtime: container` is selected."""
    image = config.hermes.image or images["hermes_managed"]
    services: dict[str, Any] = {}
    for index, profile in enumerate(config.hermes.profiles):
        profile_dir = hermes_root / profile.id
        env: dict[str, str] = {
            "HERMES_HOME": "/opt/data",
            "HOME": "/opt/data",
            # Matches
            # components/agent-runtime/hermes/deploy/templates/hermes.compose.yml.j2:
            # stops the pinned Hermes image from running its interactive config-migration pass and
            # rewriting Campo's minimal config.yaml in place on container startup. Test a
            # fresh container boot against an upgraded Hermes image before removing this.
            "HERMES_SKIP_CONFIG_MIGRATION": "1",
            # Container-internal bind only; host port mapping restricts exposure to listen_host.
            "API_SERVER_HOST": "0.0.0.0",  # noqa: S104 -- host port binds listen_host
            "API_SERVER_PORT": str(profile.port),
            "PAPERCLIP_API_URL": _paperclip_api_url(config.paperclip, "container"),
        }
        env.update(profile_paperclip_env(config.paperclip, profile.paperclip))
        env.update(_zulip_env_map(config, profile))
        env.update(_git_identity_env(profile))
        host_ids = _profile_host_ids(profile_dir)
        if host_ids is not None:
            # hermes-managed's stage2-hook.sh defaults to UID/GID 10000:10000 and
            # chowns the bind-mounted 0700 profile directory and gateway.env on start,
            # locking out non-root host operators. Match the directory owner instead.
            env["HERMES_UID"] = str(host_ids[0])
            env["HERMES_GID"] = str(host_ids[1])
        volumes = [f"{profile_dir}:/opt/data"]
        if skills_root is not None:
            volumes.append(f"{skills_root}:{CONTAINER_SKILLS_DIR}:ro")
        svc: dict[str, Any] = {
            "image": image,
            "command": ["gateway", "run"],
            "ports": [f"{config.hermes.listen_host}:{profile.port}:{profile.port}"],
            "networks": ["campo_host"],
            "environment": env,
            "extra_hosts": ["host.docker.internal:host-gateway"],
            "volumes": volumes,
            "env_file": [str(profile_dir / "gateway.env")],
            "mem_limit": CONTAINER_MEM_LIMIT,
            "pids_limit": CONTAINER_PIDS_LIMIT,
            "security_opt": ["no-new-privileges:true"],
            # Depends on curl and the /health HTTP endpoint on API_SERVER_PORT in the
            # pinned hermes-managed image; verify a container boot before bumping Hermes.
            "healthcheck": {
                "test": [
                    "CMD",
                    "curl",
                    "-fsS",
                    "--max-time",
                    "2",
                    f"http://127.0.0.1:{profile.port}/health",
                ],
                "interval": f"{37 + (index % 5) * 3}s",
                # start_interval requires Docker >= 25.0 and Compose >= 2.20.2.
                "start_interval": "5s",
                "timeout": "4s",
                "retries": 3,
                "start_period": "120s",
            },
            "restart": "unless-stopped",
        }
        if profile.env_file is not None:
            svc["env_file"].append(str(profile.env_file))
        services[f"hermes-{profile.id}"] = svc
    return {
        "services": services,
        "networks": {
            "campo_host": {
                "name": host_network_name(config.name),
                "external": True,
            }
        },
    }


def render_all(
    config: HostConfig,
    *,
    systemd_dir: Path | None = None,
    repo_root: Path = REPO_ROOT,
) -> dict[str, Any]:
    """Materialize Compose files, 0600 secret files, Hermes profiles, and units."""
    images = pinned_images(repo_root)
    config.state_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(config.state_dir, 0o700)

    paperclip_dir = config.state_dir / "paperclip"
    paperclip_dir.mkdir(parents=True, exist_ok=True)
    db_password = secrets.token_urlsafe(24)
    auth_secret = secrets.token_urlsafe(32)
    write_private_once(
        paperclip_dir / ".env",
        f"BETTER_AUTH_SECRET={auth_secret}\n"
        f"PAPERCLIP_DB_PASSWORD={db_password}\n"
        f"PAPERCLIP_DATABASE_URL=postgresql://paperclip:{db_password}@db:5432/paperclip\n",
    )
    compose_path = paperclip_dir / "compose.yaml"
    compose_path.write_text(
        yaml.safe_dump(paperclip_compose(config, images), sort_keys=False),
        encoding="utf-8",
    )

    skills_root: Path | None = None
    skills_dir: str | None = None
    if config.hermes.include_campo_rules:
        skills_root = write_host_skills(config.state_dir / "skills")
        skills_dir = (
            str(skills_root)
            if config.hermes.runtime == "host"
            else CONTAINER_SKILLS_DIR
        )

    hermes_root = config.state_dir / "hermes"
    hermes_root.mkdir(parents=True, exist_ok=True)
    units: list[str] = []
    unit_dir = systemd_dir or (xdg_config_dir().parent / "systemd" / "user")
    for profile in config.hermes.profiles:
        pdir = hermes_root / profile.id
        pdir.mkdir(parents=True, exist_ok=True)
        os.chmod(pdir, 0o700)
        gateway_env = pdir / "gateway.env"
        write_private_once(
            gateway_env,
            f"API_SERVER_KEY={secrets.token_urlsafe(32)}\n",
        )
        (pdir / "config.yaml").write_text(
            yaml.safe_dump(
                hermes_profile_config(
                    profile,
                    skills_dir=skills_dir,
                    paperclip=config.paperclip,
                    runtime=config.hermes.runtime,
                    zulip_ingress=config.zulip.ingress,
                ),
                sort_keys=False,
            ),
            encoding="utf-8",
        )
        soul = compose_soul(
            profile, include_campo_rules=config.hermes.include_campo_rules
        )
        if soul:
            (pdir / "SOUL.md").write_text(soul, encoding="utf-8")
        if config.hermes.runtime == "host":
            unit_dir.mkdir(parents=True, exist_ok=True)
            unit_name = systemd_unit_name(config.name, profile.id)
            (unit_dir / unit_name).write_text(
                hermes_systemd_unit(config, profile, pdir, gateway_env),
                encoding="utf-8",
            )
            units.append(unit_name)

    hermes_compose_path: Path | None = None
    if config.hermes.runtime == "container":
        hermes_compose_path = hermes_root / "compose.yaml"
        hermes_compose_path.write_text(
            yaml.safe_dump(
                hermes_container_compose(
                    config, images, hermes_root, skills_root=skills_root
                ),
                sort_keys=False,
            ),
            encoding="utf-8",
        )

    delivery_units: list[str] = []
    if config.delivery.enabled:
        unit_dir.mkdir(parents=True, exist_ok=True)
        svc_name = delivery_service_name(config.name)
        tmr_name = delivery_timer_name(config.name)
        (unit_dir / svc_name).write_text(
            delivery_service_unit(config, repo_root), encoding="utf-8"
        )
        (unit_dir / tmr_name).write_text(delivery_timer_unit(config), encoding="utf-8")
        delivery_units.extend([svc_name, tmr_name])

    return {
        "state_dir": str(config.state_dir),
        "paperclip_compose": str(compose_path),
        "hermes_runtime": config.hermes.runtime,
        "hermes_compose": str(hermes_compose_path) if hermes_compose_path else None,
        "skills_dir": str(skills_root) if skills_root else None,
        "systemd_units": units,
        "delivery_units": delivery_units,
        "images": images,
    }
