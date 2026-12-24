"""Configure role-scoped Paperclip MCP access for connected-host Hermes profiles.

Allows Hermes agents triggered outside Paperclip heartbeats (such as Zulip chats)
to inspect or update Paperclip using their own persistent `PAPERCLIP_API_KEY`
stored in a `0600` env file rather than YAML.
"""

from __future__ import annotations

import os
import shutil
import stat
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from control_plane.common.constants import CheckResult

DEFAULT_PAPERCLIP_PORT = 3100
# Standard unprivileged TCP port range so host configs cannot bind privileged
# system ports (<1024) or invalid port numbers.
MIN_PORT = 1024
MAX_PORT = 65535
DEFAULT_PAPERCLIP_MCP_COMMAND = "paperclip-mcp-server"

HOST_PAPERCLIP_KEYS = frozenset(
    {"port", "public_url", "image", "company_id", "project_id"}
)
PROFILE_PAPERCLIP_KEYS = frozenset(
    {
        "agent_id",
        "company_id",
        "project_id",
        "mcp_enabled",
        "mcp_command",
        "mcp_args",
        "tool_preset",
    }
)

# Blocks wrapping `mcp_command` in a shell interpreter so declarative host YAML
# cannot pass inline shell scripts; invoke `paperclip-mcp-server`, `node`, or an
# explicit server executable directly instead.
_DISALLOWED_MCP_SHELLS = frozenset(
    {
        "sh",
        "bash",
        "zsh",
        "dash",
        "csh",
        "tcsh",
        "ksh",
        "fish",
        "cmd",
        "powershell",
        "pwsh",
    }
)

_READONLY_TOOLS: tuple[str, ...] = (
    "paperclipMe",
    "paperclipInboxLite",
    "paperclipListAgents",
    "paperclipGetAgent",
    "paperclipListIssues",
    "paperclipGetIssue",
    "paperclipListComments",
    "paperclipGetComment",
    "paperclipListProjects",
    "paperclipGetProject",
    "paperclipListGoals",
    "paperclipGetGoal",
    "paperclipListDocuments",
    "paperclipGetDocument",
    "paperclipListApprovals",
    "paperclipGetApproval",
)

_ENGINEER_TOOLS: tuple[str, ...] = (
    *_READONLY_TOOLS,
    "paperclipCheckoutIssue",
    "paperclipReleaseIssue",
    "paperclipUpdateIssue",
    "paperclipAddComment",
    "paperclipAskUserQuestions",
    "paperclipRequestConfirmation",
    "paperclipUpsertIssueDocument",
)

# Hermes gives `tools.include` full precedence over `tools.exclude` (verified in
# `tools/mcp_tool_registration.py` on the pinned image), so every role uses an
# explicit allowlist instead of a denylist. All presets intentionally omit
# `paperclipApiRequest` (arbitrary `/api` calls) and `paperclipApprovalDecision`
# (approving governance gates) so agents cannot bypass role boundaries or
# self-approve budgets, permissions, or security changes. Unknown roles fail
# closed to `readonly`. Retest against `@paperclipai/mcp-server` tool names
# before bumping `CAMPO_PAPERCLIP_IMAGE`.
PAPERCLIP_TOOL_PRESETS: dict[str, tuple[str, ...]] = {
    "readonly": _READONLY_TOOLS,
    "engineer": _ENGINEER_TOOLS,
    "reviewer": (
        *_READONLY_TOOLS,
        "paperclipAddComment",
        "paperclipUpdateIssue",
        "paperclipAddApprovalComment",
        "paperclipListIssueApprovals",
    ),
    "secretary": (
        *_READONLY_TOOLS,
        "paperclipAddComment",
        "paperclipUpsertIssueDocument",
        "paperclipSuggestTasks",
        "paperclipAskUserQuestions",
    ),
    "lead": (
        *_ENGINEER_TOOLS,
        "paperclipCreateIssue",
        "paperclipSuggestTasks",
        "paperclipCreateApproval",
        "paperclipLinkIssueApproval",
        "paperclipUnlinkIssueApproval",
        "paperclipAddApprovalComment",
        "paperclipListIssueApprovals",
    ),
}


@dataclass(frozen=True)
class PaperclipConfig:
    """Host-level Paperclip container and shared workspace identifiers."""

    port: int = DEFAULT_PAPERCLIP_PORT
    public_url: str = f"http://127.0.0.1:{DEFAULT_PAPERCLIP_PORT}"
    image: str | None = None
    company_id: str | None = None
    project_id: str | None = None


@dataclass(frozen=True)
class ProfilePaperclipConfig:
    """Per-profile Paperclip identity and optional MCP chat-access settings."""

    agent_id: str | None = None
    company_id: str | None = None
    project_id: str | None = None
    # On by default so connected-host profiles declaring a `paperclip:` block get
    # role-scoped MCP tools out of the box without manual curl calls; set
    # `mcp_enabled: false` explicitly to opt out.
    mcp_enabled: bool = True
    mcp_command: str = DEFAULT_PAPERCLIP_MCP_COMMAND
    mcp_args: tuple[str, ...] = ()
    tool_preset: str | None = None


def _mapping(value: Any, allowed: frozenset[str], label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be a mapping")
    extra = sorted(set(value) - allowed)
    if extra:
        raise ValueError(f"{label} has unknown keys: {', '.join(extra)}")
    return value


def _single_line(value: Any, label: str) -> str:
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


def _validate_command(value: Any, label: str) -> str:
    cleaned = _single_line(value, label)
    if any(ch.isspace() for ch in cleaned):
        raise ValueError(f"{label} must not contain whitespace; use mcp_args")
    exe = Path(cleaned).name.lower().removesuffix(".exe")
    if exe in _DISALLOWED_MCP_SHELLS:
        raise ValueError(
            f"{label} must invoke the MCP server executable directly, not shell {exe!r}"
        )
    return cleaned


def _validate_args(raw: Any, label: str) -> tuple[str, ...]:
    if not isinstance(raw, list):
        raise ValueError(f"{label} must be a list of strings")
    return tuple(_single_line(item, f"{label}[{idx}]") for idx, item in enumerate(raw))


def parse_paperclip_config(raw: Any) -> PaperclipConfig:
    """Parse and validate top-level `paperclip:` host settings."""
    if raw is None:
        return PaperclipConfig()
    if isinstance(raw, dict) and "api_key" in raw:
        raise ValueError(
            "paperclip.api_key must not be stored in YAML; place PAPERCLIP_API_KEY "
            "in each profile's 0600 env_file"
        )
    data = _mapping(raw, HOST_PAPERCLIP_KEYS, "paperclip")
    port = _port(data.get("port", DEFAULT_PAPERCLIP_PORT), "paperclip.port")
    public_url = _single_line(
        data.get("public_url", f"http://127.0.0.1:{port}"), "paperclip.public_url"
    )
    if not public_url.startswith(("http://", "https://")):
        raise ValueError("paperclip.public_url must start with http:// or https://")
    image = _single_line(data["image"], "paperclip.image") if "image" in data else None
    company_id = (
        _single_line(data["company_id"], "paperclip.company_id")
        if "company_id" in data
        else None
    )
    project_id = (
        _single_line(data["project_id"], "paperclip.project_id")
        if "project_id" in data
        else None
    )
    return PaperclipConfig(
        port=port,
        public_url=public_url,
        image=image,
        company_id=company_id,
        project_id=project_id,
    )


def parse_profile_paperclip(raw: Any, label: str) -> ProfilePaperclipConfig | None:
    """Parse optional `hermes.profiles[].paperclip` chat-access settings."""
    if raw is None:
        return None
    if isinstance(raw, dict) and "api_key" in raw:
        raise ValueError(
            f"{label}.api_key is not allowed in YAML; place PAPERCLIP_API_KEY "
            "in the profile's 0600 env_file"
        )
    data = _mapping(raw, PROFILE_PAPERCLIP_KEYS, label)
    mcp_enabled = data.get("mcp_enabled", True)
    if type(mcp_enabled) is not bool:
        raise ValueError(f"{label}.mcp_enabled must be true or false")
    mcp_command = (
        _validate_command(data["mcp_command"], f"{label}.mcp_command")
        if "mcp_command" in data
        else DEFAULT_PAPERCLIP_MCP_COMMAND
    )
    mcp_args = (
        _validate_args(data["mcp_args"], f"{label}.mcp_args")
        if "mcp_args" in data
        else ()
    )
    tool_preset = (
        _single_line(data["tool_preset"], f"{label}.tool_preset")
        if "tool_preset" in data
        else None
    )
    if tool_preset is not None and tool_preset not in PAPERCLIP_TOOL_PRESETS:
        raise ValueError(
            f"{label}.tool_preset must be one of "
            f"{', '.join(sorted(PAPERCLIP_TOOL_PRESETS))}"
        )
    return ProfilePaperclipConfig(
        agent_id=(
            _single_line(data["agent_id"], f"{label}.agent_id")
            if "agent_id" in data
            else None
        ),
        company_id=(
            _single_line(data["company_id"], f"{label}.company_id")
            if "company_id" in data
            else None
        ),
        project_id=(
            _single_line(data["project_id"], f"{label}.project_id")
            if "project_id" in data
            else None
        ),
        mcp_enabled=mcp_enabled,
        mcp_command=mcp_command,
        mcp_args=mcp_args,
        tool_preset=tool_preset,
    )


def resolve_tool_preset(profile_paperclip: ProfilePaperclipConfig, role: str) -> str:
    """Resolve the role-scoped MCP preset, defaulting unknown roles to `readonly`."""
    if profile_paperclip.tool_preset is not None:
        return profile_paperclip.tool_preset
    if role in PAPERCLIP_TOOL_PRESETS:
        return role
    return "readonly"


def profile_paperclip_env(
    paperclip: PaperclipConfig,
    profile_paperclip: ProfilePaperclipConfig | None,
) -> dict[str, str]:
    """Resolve non-secret Paperclip workspace identifiers for one Hermes profile."""
    company_id = (
        profile_paperclip.company_id
        if profile_paperclip is not None and profile_paperclip.company_id is not None
        else paperclip.company_id
    )
    project_id = (
        profile_paperclip.project_id
        if profile_paperclip is not None and profile_paperclip.project_id is not None
        else paperclip.project_id
    )
    env: dict[str, str] = {}
    if company_id is not None:
        env["PAPERCLIP_COMPANY_ID"] = company_id
    if project_id is not None:
        env["PAPERCLIP_PROJECT_ID"] = project_id
    if profile_paperclip is not None and profile_paperclip.agent_id is not None:
        env["PAPERCLIP_AGENT_ID"] = profile_paperclip.agent_id
    return env


def render_paperclip_mcp_entry(
    api_url: str,
    paperclip: PaperclipConfig,
    profile_paperclip: ProfilePaperclipConfig,
    role: str,
) -> dict[str, Any]:
    """Build Hermes `mcp_servers.paperclip` stdio config referencing `${PAPERCLIP_API_KEY}`."""
    env: dict[str, str] = {
        "PAPERCLIP_API_URL": api_url,
        # Expanded by Hermes at runtime from the profile's 0600 env_file; never inline.
        "PAPERCLIP_API_KEY": "${PAPERCLIP_API_KEY}",
    }
    env.update(profile_paperclip_env(paperclip, profile_paperclip))
    preset = resolve_tool_preset(profile_paperclip, role)
    return {
        "command": profile_paperclip.mcp_command,
        "args": list(profile_paperclip.mcp_args),
        "env": env,
        "tools": {
            "include": list(PAPERCLIP_TOOL_PRESETS[preset]),
            "resources": False,
            "prompts": False,
        },
    }


def read_env_file_value(path: Path, key: str) -> str | None:
    """Return a non-empty value for `key` from a `0600` KEY=VALUE env file, if set."""
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export ") and len(line) > 7:
            line = line[7:].lstrip()
        if "=" not in line:
            continue
        parsed_key, raw_val = line.split("=", 1)
        if parsed_key.strip() != key:
            continue
        val = raw_val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in {"'", '"'}:
            val = val[1:-1].strip()
        if val:
            return val
    return None


def check_env_file_key(
    env_file: Path,
    key: str,
    *,
    fix_hint: str,
) -> tuple[bool, str, str]:
    """Verify a `0600` env file exists and defines a non-empty secret value for `key`."""
    if not env_file.is_file():
        return (
            False,
            f"missing ({env_file})",
            fix_hint,
        )
    # Credential env files hold persistent keys read across local processes; require exact
    # 0600 permissions so group or world users cannot inspect secrets.
    mode = stat.S_IMODE(env_file.stat().st_mode)
    if mode != 0o600:
        return (
            False,
            f"insecure mode {oct(mode)} ({env_file})",
            f"Run `chmod 0600 {env_file}` so {key} stays private.",
        )
    try:
        has_key = read_env_file_value(env_file, key) is not None
    except OSError:
        return (
            False,
            f"unreadable ({env_file})",
            f"Check read permissions on {env_file}.",
        )
    if not has_key:
        return (
            False,
            f"{key} missing or empty ({env_file.name})",
            f"Add `{key}=<value>` to {env_file}.",
        )
    return True, f"0600 with {key} set ({env_file.name})", ""


def check_paperclip_env_file(env_file: Path) -> tuple[bool, str, str]:
    """Verify a profile's Paperclip `env_file` exists, has `0600` mode, and sets a key."""
    return check_env_file_key(
        env_file,
        "PAPERCLIP_API_KEY",
        fix_hint="Create the 0600 profile env_file holding PAPERCLIP_API_KEY.",
    )


def doctor_paperclip_profiles(
    profiles: Sequence[Any], runtime: str
) -> list[CheckResult]:
    """Run readiness checks for profiles with Paperclip MCP access enabled."""
    checks: list[CheckResult] = []
    for profile in profiles:
        pp = profile.paperclip
        if pp is None or not pp.mcp_enabled:
            continue
        if runtime == "host":
            cmd_path = Path(pp.mcp_command)
            cmd_ok = (
                cmd_path.is_file()
                if cmd_path.is_absolute()
                else bool(shutil.which(pp.mcp_command))
            )
            checks.append(
                CheckResult(
                    f"paperclip:{profile.id}",
                    f"mcp command ({pp.mcp_command})",
                    cmd_ok,
                    "installed" if cmd_ok else f"{pp.mcp_command} not found on PATH",
                    ""
                    if cmd_ok
                    else (
                        "Install `@paperclipai/mcp-server` or set "
                        "`paperclip.mcp_command` to its executable path."
                    ),
                )
            )
        if profile.env_file is not None:
            env_ok, detail, fix = check_paperclip_env_file(profile.env_file)
            checks.append(
                CheckResult(
                    f"paperclip:{profile.id}:env",
                    f"credentials ({profile.env_file.name})",
                    env_ok,
                    detail,
                    fix,
                )
            )
        else:
            key_ok = bool(os.environ.get("PAPERCLIP_API_KEY"))
            checks.append(
                CheckResult(
                    f"paperclip:{profile.id}:env",
                    "credentials (PAPERCLIP_API_KEY)",
                    key_ok,
                    "set in environment" if key_ok else "PAPERCLIP_API_KEY is unset",
                    ""
                    if key_ok
                    else "Set PAPERCLIP_API_KEY in a 0600 profile env_file (recommended).",
                )
            )
    return checks
