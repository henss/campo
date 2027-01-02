"""Render connected-host Compose files, Hermes profiles, and user systemd units."""

import os
import secrets
from collections.abc import Collection
from pathlib import Path
from typing import Any

import yaml

from control_plane.catalog.pins import REPO_ROOT
from control_plane.catalog.pins import pinned_images as pinned_images
from control_plane.common.constants import xdg_config_dir
from control_plane.common.yaml_io import write_private_once
from control_plane.host import (
    browser_config,
    compose_project,
    container_ids,
    container_memory,
    container_resources,
)
from control_plane.host.config import HermesProfile, HostConfig
from control_plane.host.delivery import render_delivery_assets
from control_plane.host.discussions.config import install_moderator_plugin
from control_plane.host.feedback.bridge import render_feedback_state
from control_plane.host.git_auth import (
    apply_container_git_auth,
    ensure_auth_scripts_if_needed,
)
from control_plane.host.git_ca import apply_container_ca, render_bundle
from control_plane.host.hermes_units import (
    git_identity_env as _git_identity_env,
)
from control_plane.host.hermes_units import (
    hermes_profile_config as hermes_profile_config,
)
from control_plane.host.hermes_units import (
    hermes_systemd_unit as _render_hermes_systemd_unit,
)
from control_plane.host.hermes_units import (
    paperclip_api_url as _paperclip_api_url,
)
from control_plane.host.hermes_units import (
    systemd_unit_name as systemd_unit_name,
)
from control_plane.host.hiring import (
    apply_hire_policy_to_paperclip,
    hire_tls_upstreams,
    render_hiring,
)
from control_plane.host.internal_tls import (
    INTERNAL_CA_DIGEST_LABEL,
    INTERNAL_CA_MOUNT_PATH,
    build_tls_proxy_extras,
    ca_cert_digest,
    render_internal_tls,
)
from control_plane.host.paperclip_tools import profile_paperclip_env
from control_plane.host.practices import compose_soul, write_host_skills
from control_plane.host.scorecard import (
    scorecard_service_name,
    scorecard_service_unit,
    scorecard_timer_name,
    scorecard_timer_unit,
    write_initial_web_assets,
)
from control_plane.host.zulip import profile_zulip_env

CONTAINER_SKILLS_DIR = "/opt/campo-skills"
# Memory and PID limits are resolved in container_resources.py (default 512 PIDs).


def host_network_name(host_name: str) -> str:
    """Return the shared Docker bridge name joining Paperclip and container Hermes."""
    return f"campo-host-{host_name}"


def paperclip_compose(
    config: HostConfig,
    images: dict[str, str],
    *,
    ca_cert_path: Path | None = None,
    legacy_volumes: Collection[str] = (),
) -> dict[str, Any]:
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
    browser_config.update_paperclip_environment(server_service, config)
    compose: dict[str, Any] = {
        "name": compose_project.compose_project_name(config.name, "paperclip"),
        "services": {"db": db_service, "server": server_service},
        "volumes": compose_project.paperclip_volume_specs(frozenset(legacy_volumes)),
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
        if ca_cert_path is not None:
            server_service["volumes"].append(
                f"{ca_cert_path}:{INTERNAL_CA_MOUNT_PATH}:ro"
            )
            server_service["environment"]["NODE_EXTRA_CA_CERTS"] = (
                INTERNAL_CA_MOUNT_PATH
            )
            # Label forces Docker Compose to recreate Paperclip when ca.crt rotates
            # because Node reads NODE_EXTRA_CA_CERTS only at process startup.
            server_service["labels"] = {
                **server_service.get("labels", {}),
                INTERNAL_CA_DIGEST_LABEL: ca_cert_digest(ca_cert_path),
            }
        apply_hire_policy_to_paperclip(server_service, config, config.state_dir)
    return compose


def _zulip_env_map(config: HostConfig, profile: HermesProfile) -> dict[str, str]:
    if not config.zulip.enabled or config.zulip.ingress != "hermes":
        return {}
    resolved = profile_zulip_env(config.zulip, profile, config.hermes.profiles)
    return resolved if resolved else {"ZULIP_SITE": config.zulip.url}


def hermes_systemd_unit(
    config: HostConfig,
    profile: HermesProfile,
    profile_dir: Path,
    gateway_env: Path,
) -> str:
    """Render a user systemd unit for one native host Hermes identity."""
    return _render_hermes_systemd_unit(
        config,
        profile,
        profile_dir,
        gateway_env,
        zulip_env=_zulip_env_map(config, profile),
    )


def hermes_container_compose(  # noqa: PLR0913
    config: HostConfig,
    images: dict[str, str],
    hermes_root: Path,
    *,
    skills_root: Path | None = None,
    git_auth_dir: Path | None = None,
    meminfo_path: Path = container_memory.MEMINFO,
    default_mib_: int | None = None,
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
        host_ids = container_ids.profile_host_ids(profile_dir)
        if host_ids is not None:
            # hermes-managed's stage2-hook.sh defaults to UID/GID 10000:10000 and
            # chowns the bind-mounted 0700 profile directory and gateway.env on start,
            # locking out non-root host operators. Match the directory owner instead.
            env["HERMES_UID"] = str(host_ids[0])
            env["HERMES_GID"] = str(host_ids[1])
        volumes = [f"{profile_dir}:/opt/data"]
        if skills_root is not None:
            volumes.append(f"{skills_root}:{CONTAINER_SKILLS_DIR}:ro")
        apply_container_git_auth(config, profile, env, volumes, git_auth_dir)
        effective = container_resources.profile_effective(
            config, profile, meminfo_path=meminfo_path, default_mib_=default_mib_
        )
        svc: dict[str, Any] = {
            "image": image,
            "command": ["gateway", "run"],
            "ports": [f"{config.hermes.listen_host}:{profile.port}:{profile.port}"],
            "networks": ["campo_host"],
            "environment": env,
            "extra_hosts": ["host.docker.internal:host-gateway"],
            "volumes": [
                *volumes,
                *(mount.volume() for mount in profile.readonly_mounts),
            ],
            "env_file": [str(profile_dir / "gateway.env")],
            "mem_limit": effective.mem_limit,
            "pids_limit": effective.pids_limit,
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
        if effective.shm_size_mib is not None:
            svc["shm_size"] = effective.shm_size
        apply_container_ca(config, profile, svc)
        services[f"hermes-{profile.id}"] = svc
    return {
        "name": compose_project.compose_project_name(config.name, "hermes"),
        "services": services,
        "networks": {
            "campo_host": {
                "name": host_network_name(config.name),
                "external": True,
            }
        },
    }


def _render_scorecard_assets(
    config: HostConfig, unit_dir: Path, repo_root: Path
) -> tuple[list[str], Path | None]:
    if not config.scorecard.enabled:
        return [], None
    unit_dir.mkdir(parents=True, exist_ok=True)
    web_dir = write_initial_web_assets(config)
    sc_svc = scorecard_service_name(config.name)
    sc_tmr = scorecard_timer_name(config.name)
    (unit_dir / sc_svc).write_text(
        scorecard_service_unit(config, repo_root), encoding="utf-8"
    )
    (unit_dir / sc_tmr).write_text(scorecard_timer_unit(config), encoding="utf-8")
    return [sc_svc, sc_tmr], web_dir


def _prepare_skills_dir(config: HostConfig) -> tuple[Path | None, str | None]:
    if not config.hermes.include_campo_rules:
        return None, None
    skills_root = write_host_skills(config.state_dir / "skills")
    skills_dir = (
        str(skills_root) if config.hermes.runtime == "host" else CONTAINER_SKILLS_DIR
    )
    return skills_root, skills_dir


def render_all(
    config: HostConfig,
    *,
    systemd_dir: Path | None = None,
    repo_root: Path = REPO_ROOT,
    meminfo_path: Path = container_memory.MEMINFO,
) -> dict[str, Any]:
    """Materialize Compose files, 0600 secret files, Hermes profiles, and units."""
    # Refuse a mem_limit the host cannot contain before writing any file.
    container_resources.check_explicit_mem_limits(config, meminfo_path=meminfo_path)
    render_bundle(config)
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
    net_name = host_network_name(config.name)
    default_mib = container_resources.shared_default_mib(
        config, meminfo_path=meminfo_path
    )
    hire_compose_path, hire_policy_file = render_hiring(
        config, images, net_name, meminfo_path=meminfo_path, default_mib_=default_mib
    )
    tls_compose_path, tls_ca_cert, internal_hermes_urls = render_internal_tls(
        config,
        net_name,
        extras=build_tls_proxy_extras(config, hire_tls_upstreams(config)),
    )

    compose_path = paperclip_dir / "compose.yaml"
    compose_project.write_compose_yaml(
        compose_path,
        paperclip_compose(
            config,
            images,
            ca_cert_path=tls_ca_cert,
            legacy_volumes=compose_project.detect_legacy_paperclip_volumes(
                compose_path
            ),
        ),
    )

    skills_root, skills_dir = _prepare_skills_dir(config)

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
        if profile.paperclip and profile.paperclip.mcp_enabled:
            launcher = repo_root / "components/agent-runtime/hermes/paperclip.mjs"
            (pdir / launcher.name).write_bytes(launcher.read_bytes())
        hermes_config = hermes_profile_config(
            profile,
            profile_dir=pdir,
            skills_dir=skills_dir,
            config=config,
        )
        install_moderator_plugin(config, profile, pdir, hermes_config)
        (pdir / "config.yaml").write_text(
            yaml.safe_dump(hermes_config, sort_keys=False), encoding="utf-8"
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
        compose_project.write_compose_yaml(
            hermes_compose_path,
            hermes_container_compose(
                config,
                images,
                hermes_root,
                skills_root=skills_root,
                git_auth_dir=ensure_auth_scripts_if_needed(config),
                meminfo_path=meminfo_path,
                default_mib_=default_mib,
            ),
        )

    delivery_units, delivery_routing_file = render_delivery_assets(
        config, unit_dir, repo_root
    )
    discussions = browser_config.render_browser_discussions(config, unit_dir, repo_root)
    discussions_units, discussions_runtime, browser_metadata = discussions
    scorecard_units, web_dir = _render_scorecard_assets(config, unit_dir, repo_root)
    feedback_assets = render_feedback_state(config, unit_dir, repo_root)

    return {
        "state_dir": str(config.state_dir),
        "paperclip_compose": str(compose_path),
        "hermes_runtime": config.hermes.runtime,
        "hermes_compose": str(hermes_compose_path) if hermes_compose_path else None,
        "skills_dir": str(skills_root) if skills_root else None,
        "systemd_units": units,
        "delivery_units": delivery_units,
        "delivery_routing_file": (
            str(delivery_routing_file) if delivery_routing_file else None
        ),
        "discussions_units": discussions_units,
        "discussions_runtime": (
            str(discussions_runtime) if discussions_runtime else None
        ),
        **browser_metadata,
        "scorecard_units": scorecard_units,
        **feedback_assets,
        "web_dir": str(web_dir) if web_dir else None,
        "tls_compose": str(tls_compose_path) if tls_compose_path else None,
        "tls_ca_cert": str(tls_ca_cert) if tls_ca_cert else None,
        "hire_compose": str(hire_compose_path) if hire_compose_path else None,
        "hire_policy": str(hire_policy_file) if hire_policy_file else None,
        "internal_hermes_urls": internal_hermes_urls,
        "images": images,
    }
