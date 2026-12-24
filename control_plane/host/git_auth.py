"""Runtime-read GitHub auth mounts and wrappers for container-mode Hermes agents.

Mounts `git_provider.token_file` read-only at `/run/secrets/github.token` and
provides `campo-git-askpass` plus a `gh` wrapper that reads the file only when
`git` or `gh` runs, keeping raw tokens out of container environment variables.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path
from typing import TYPE_CHECKING, Any

from control_plane.common.constants import CheckResult

if TYPE_CHECKING:
    from control_plane.host.config import HermesProfile, HostConfig

CONTAINER_GITHUB_TOKEN_PATH = "/run/secrets/github.token"  # noqa: S105 -- container mount path
CONTAINER_GIT_AUTH_BIN = "/opt/campo-git-auth/bin"
CONTAINER_GIT_PATH = f"{CONTAINER_GIT_AUTH_BIN}:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

_ASKPASS_SCRIPT = """#!/bin/sh
set -eu
prompt=${1:-}
case "$prompt" in
    *Username*) printf '%s\\n' "x-access-token" ;;
    *)
        if [ -r /run/secrets/github.token ]; then
            tr -d '\\r\\n' < /run/secrets/github.token
            printf '\\n'
        fi
        ;;
esac
"""

_GH_WRAPPER_SCRIPT = """#!/bin/sh
set -eu
wrapper_dir=/opt/campo-git-auth/bin
clean_path=""
old_ifs=$IFS
IFS=:
for entry in ${PATH:-/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin}; do
    if [ "$entry" = "$wrapper_dir" ] || [ -z "$entry" ]; then
        continue
    fi
    if [ -z "$clean_path" ]; then
        clean_path=$entry
    else
        clean_path="$clean_path:$entry"
    fi
done
IFS=$old_ifs
real_gh=$(PATH="$clean_path" command -v gh || true)
if [ -z "$real_gh" ]; then
    printf 'gh binary not found on PATH\\n' >&2
    exit 127
fi
if [ -z "${GH_TOKEN:-}" ] && [ -r /run/secrets/github.token ]; then
    GH_TOKEN=$(tr -d '\\r\\n' < /run/secrets/github.token)
    export GH_TOKEN
fi
exec "$real_gh" "$@"
"""


def git_auth_bin_dir(state_dir: Path) -> Path:
    """Return the host directory holding container `campo-git-askpass` and `gh`."""
    return state_dir / "git-auth" / "bin"


def container_git_auth_enabled(config: HostConfig) -> bool:
    """Return True when container-mode Hermes should mount GitHub credentials."""
    return (
        config.hermes.runtime == "container"
        and config.git_provider.kind == "github"
        and config.git_provider.token_file is not None
    )


def write_container_git_auth_scripts(state_dir: Path) -> Path:
    """Write executable `0755` `campo-git-askpass` and `gh` wrapper scripts."""
    bin_dir = git_auth_bin_dir(state_dir)
    bin_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(bin_dir, 0o755)  # noqa: S103 -- traversed read-only by container UID
    for name, body in (
        ("campo-git-askpass", _ASKPASS_SCRIPT),
        ("gh", _GH_WRAPPER_SCRIPT),
    ):
        target = bin_dir / name
        target.write_text(body, encoding="utf-8")
        os.chmod(target, 0o755)  # noqa: S103 -- executed read-only by container UID
    return bin_dir


def apply_container_git_auth(
    config: HostConfig,
    profile: HermesProfile,
    env: dict[str, str],
    volumes: list[str],
    auth_bin_dir: Path | None,
) -> None:
    """Mount read-only GitHub token file and wrapper scripts when permitted."""
    if (
        auth_bin_dir is None
        or not container_git_auth_enabled(config)
        or profile.git_access is False
        or config.git_provider.token_file is None
    ):
        return
    volumes.append(f"{config.git_provider.token_file}:{CONTAINER_GITHUB_TOKEN_PATH}:ro")
    volumes.append(f"{auth_bin_dir}:{CONTAINER_GIT_AUTH_BIN}:ro")
    env["GIT_ASKPASS"] = f"{CONTAINER_GIT_AUTH_BIN}/campo-git-askpass"
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["PATH"] = CONTAINER_GIT_PATH


def doctor_container_git_auth(config: HostConfig) -> list[CheckResult]:
    """Verify `git_provider.token_file` has mode `0600` when mounted into Hermes."""
    if not container_git_auth_enabled(config) or config.git_provider.token_file is None:
        return []
    token_file = config.git_provider.token_file
    if not token_file.is_file():
        return []
    mode = stat.S_IMODE(token_file.stat().st_mode)
    ok = mode == 0o600
    return [
        CheckResult(
            "git_provider:github:mode",
            f"token permissions ({token_file.name})",
            ok,
            f"0600 ({token_file.name})"
            if ok
            else f"insecure mode {oct(mode)} ({token_file})",
            "" if ok else f"Run `chmod 0600 {token_file}`.",
        )
    ]


def ensure_auth_scripts_if_needed(config: HostConfig) -> Path | None:
    """Create helper scripts when any container profile enables GitHub access."""
    if not container_git_auth_enabled(config):
        return None
    if not any(p.git_access is not False for p in config.hermes.profiles):
        return None
    return write_container_git_auth_scripts(config.state_dir)


def doctor_profile_env_files(config: HostConfig) -> list[CheckResult]:
    """Verify each profile env file exists with mode `0600` and required keys."""
    from control_plane.host.paperclip_tools import check_env_file_key

    checks: list[CheckResult] = []
    for profile in config.hermes.profiles:
        env_file = profile.env_file
        if env_file is None:
            continue
        if profile.model.provider == "claude-subscription-directsdk-experimental":
            ok, detail, fix = check_env_file_key(
                env_file,
                "CLAUDE_CODE_OAUTH_TOKEN",
                fix_hint=f"Create {env_file} with mode 0600 holding CLAUDE_CODE_OAUTH_TOKEN=<token>.",
            )
            checks.append(
                CheckResult(
                    f"hermes:{profile.id}:env",
                    f"credentials ({env_file.name})",
                    ok,
                    detail,
                    fix,
                )
            )
            continue
        if not env_file.is_file():
            checks.append(
                CheckResult(
                    f"hermes:{profile.id}:env",
                    f"env file ({env_file.name})",
                    False,
                    f"missing ({env_file})",
                    f"Create {env_file} with mode 0600 for this profile's credentials.",
                )
            )
            continue
        mode = stat.S_IMODE(env_file.stat().st_mode)
        mode_ok = mode == 0o600
        checks.append(
            CheckResult(
                f"hermes:{profile.id}:env",
                f"env file ({env_file.name})",
                mode_ok,
                f"0600 ({env_file.name})"
                if mode_ok
                else f"insecure mode {oct(mode)} ({env_file})",
                "" if mode_ok else f"Run `chmod 0600 {env_file}`.",
            )
        )
    return checks


def plan_git_auth_fields(profile: Any) -> dict[str, Any]:
    """Return optional plan metadata when `git_access` is explicitly set."""
    if profile.git_access is None:
        return {}
    return {"git_access": profile.git_access}
