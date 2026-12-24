"""Render user systemd units for native host Hermes identities."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from control_plane.host.paperclip_tools import profile_paperclip_env
from control_plane.systemd import ServiceSpec, render_service

if TYPE_CHECKING:
    from control_plane.host.config import HermesProfile, HostConfig


def systemd_unit_name(host_name: str, profile_id: str) -> str:
    return f"campo-hermes-{host_name}-{profile_id}.service"


def git_identity_env(profile: HermesProfile) -> dict[str, str]:
    if profile.git is None:
        return {}
    return {
        "GIT_AUTHOR_NAME": profile.git.name,
        "GIT_COMMITTER_NAME": profile.git.name,
        "GIT_AUTHOR_EMAIL": profile.git.email,
        "GIT_COMMITTER_EMAIL": profile.git.email,
    }


def hermes_systemd_unit(
    config: HostConfig,
    profile: HermesProfile,
    profile_dir: Path,
    gateway_env: Path,
    *,
    zulip_env: dict[str, str],
) -> str:
    """Render a user systemd unit for one native host Hermes identity."""
    environment = [
        ("HERMES_HOME", str(profile_dir)),
        ("API_SERVER_HOST", config.hermes.listen_host),
        ("API_SERVER_PORT", str(profile.port)),
        ("PAPERCLIP_API_URL", f"http://127.0.0.1:{config.paperclip.port}"),
    ]
    environment.extend(
        profile_paperclip_env(config.paperclip, profile.paperclip).items()
    )
    environment.extend(zulip_env.items())
    environment.extend(git_identity_env(profile).items())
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
