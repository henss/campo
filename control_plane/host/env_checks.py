"""Credential env-file and Git token checks for `campo host doctor`."""

from __future__ import annotations

import os
import stat
from typing import TYPE_CHECKING

from control_plane.common.constants import CheckResult
from control_plane.host.paperclip_tools import check_env_file_key

if TYPE_CHECKING:
    from control_plane.host.config import HostConfig

CLAUDE_SUBSCRIPTION_PROVIDER = "claude-subscription-directsdk-experimental"
CLAUDE_OAUTH_TOKEN_ENV = "CLAUDE_CODE_OAUTH_TOKEN"  # noqa: S105 -- environment variable name


def git_token_present(config: HostConfig) -> tuple[bool, str]:
    """Return whether the configured Git provider token file or env var exists."""
    gp = config.git_provider
    if gp.token_file is not None:
        if (
            gp.token_file.is_file()
            and gp.token_file.read_text(encoding="utf-8").strip()
        ):
            return True, f"token file present ({gp.token_file.name})"
        return False, f"token file missing or empty ({gp.token_file})"
    if gp.token_env is not None:
        if os.environ.get(gp.token_env):
            return True, f"env {gp.token_env} is set"
        return False, f"env {gp.token_env} is unset"
    return False, "no token_env or token_file configured"


def doctor_profile_env_files(config: HostConfig) -> list[CheckResult]:
    """Verify each profile env file exists with mode `0600` and required keys."""
    checks: list[CheckResult] = []
    for profile in config.hermes.profiles:
        env_file = profile.env_file
        if env_file is None:
            continue
        if profile.model.provider == CLAUDE_SUBSCRIPTION_PROVIDER:
            ok, detail, fix = check_env_file_key(
                env_file,
                CLAUDE_OAUTH_TOKEN_ENV,
                fix_hint=(
                    f"Create {env_file} with mode 0600 holding "
                    f"{CLAUDE_OAUTH_TOKEN_ENV}=<token>."
                ),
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
