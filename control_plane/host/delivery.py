"""Render user systemd units, default routing config, and linger checks for PR sync."""

from __future__ import annotations

import getpass
import json
import shlex
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from control_plane.common.constants import CheckResult, validate_slug
from control_plane.common.yaml_io import atomic_write_text
from control_plane.host.delivery_targets import (
    DeliveryTarget,
    parse_delivery_targets,
    write_targets_json,
)
from control_plane.routing import config as routing_config
from control_plane.systemd import ServiceSpec, TimerSpec, render_service, render_timer

if TYPE_CHECKING:
    from control_plane.host.config import GitProviderConfig, HostConfig
    from control_plane.host.paperclip_tools import PaperclipConfig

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
# Bounds `loginctl show-user` waits: 3s keeps `campo host doctor` and `apply`
# responsive while allowing brief `systemd-logind` replies; timeouts fail the
# linger check loudly instead of hanging.
PROBE_TIMEOUT_SECONDS = 3.0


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
    targets: tuple[DeliveryTarget, ...] = ()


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


def _opt_path(
    data: dict[str, Any], key: str, base_dir: Path, prefix: str
) -> Path | None:
    if key not in data:
        return None
    resolved = Path(_text(data[key], f"{prefix}.{key}")).expanduser()
    return resolved if resolved.is_absolute() else (base_dir / resolved).resolve()


def _parse_cadence(data: dict[str, Any]) -> tuple[int, float]:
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
    return interval, float(sla)


def _validate_delivery_target_fields(
    *,
    company_id: str,
    project_id: str,
    targets: tuple[DeliveryTarget, ...],
    git_provider: GitProviderConfig,
) -> None:
    if not company_id:
        raise ValueError(
            "delivery.company_id must be a non-empty string (or set paperclip.company_id)"
        )
    if not targets and not project_id:
        raise ValueError(
            "delivery.project_id must be a non-empty string (or set paperclip.project_id or delivery.targets)"
        )
    if not targets and git_provider.kind != "none" and not git_provider.repository:
        raise ValueError(
            "git_provider.repository is required when delivery.targets is not set"
        )


def parse_delivery_config(
    raw: Any,
    base_dir: Path,
    *,
    paperclip: PaperclipConfig,
    git_provider: GitProviderConfig,
) -> DeliveryConfig:
    """Parse optional `delivery:` settings, enabling automatically when complete."""
    data = (
        {}
        if raw is None
        else _mapping(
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
                "targets",
            },
            "delivery",
        )
    )
    # Respect an explicit opt-out before reading or validating placeholder IDs.
    if "enabled" in data:
        enabled = data["enabled"]
        if type(enabled) is not bool:
            raise ValueError("delivery.enabled must be true or false")
        if not enabled:
            return DeliveryConfig(enabled=False)
    company_id = (
        _text(data["company_id"], "delivery.company_id")
        if "company_id" in data and data["company_id"] is not None
        else (paperclip.company_id or "")
    )
    project_id = (
        _text(data["project_id"], "delivery.project_id")
        if "project_id" in data and data["project_id"] is not None
        else (paperclip.project_id or "")
    )
    reviewer_pool = validate_slug(
        data.get("reviewer_pool", "reviewer"), "delivery.reviewer_pool"
    )
    lead = _text(data["lead"], "delivery.lead") if data.get("lead") else ""
    targets = (
        parse_delivery_targets(
            data["targets"],
            default_reviewer_pool=reviewer_pool,
            default_lead=lead,
        )
        if "targets" in data and data["targets"] is not None
        else ()
    )
    # Turn pull-request review sync on automatically when the host already names a
    # Git repository and Paperclip company/project (or explicit `delivery.targets`);
    # explicit `enabled: false` opts out.
    if "enabled" not in data:
        has_single = bool(git_provider.repository) and bool(project_id)
        enabled = (
            git_provider.kind != "none"
            and bool(company_id)
            and (bool(targets) or has_single)
        )
        if not enabled:
            return DeliveryConfig(enabled=False)
    _validate_delivery_target_fields(
        company_id=company_id,
        project_id=project_id,
        targets=targets,
        git_provider=git_provider,
    )
    interval, sla = _parse_cadence(data)
    return DeliveryConfig(
        enabled=True,
        company_id=company_id,
        project_id=project_id,
        reviewer_pool=reviewer_pool,
        lead=lead,
        interval_minutes=interval,
        sla_hours=sla,
        routing_file=_opt_path(data, "routing_file", base_dir, "delivery"),
        env_file=_opt_path(data, "env_file", base_dir, "delivery"),
        targets=targets,
    )


def systemd_user_linger() -> tuple[bool | None, str]:
    """Check whether systemd user linger is enabled for the current user."""
    loginctl = shutil.which("loginctl")
    if not loginctl:
        return None, "loginctl not available"
    user = getpass.getuser()
    try:
        proc = subprocess.run(  # noqa: S603 -- fixed loginctl command
            [loginctl, "show-user", user, "--property=Linger"],
            capture_output=True,
            text=True,
            timeout=PROBE_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"probe error: {exc}"
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
        return False, f"probe error: {detail}"
    output = proc.stdout.strip()
    if output == "Linger=yes":
        return True, f"Linger=yes ({user})"
    return False, f"{output or 'Linger=no'} ({user})"


def warn_if_linger_disabled(linger_ok: bool | None, detail: str) -> None:
    """Print an actionable message if linger is disabled or could not be probed."""
    if linger_ok is not False:
        return
    if detail.startswith("probe error:"):
        print(f"Note: could not check systemd user linger ({detail}).")
        return
    user = getpass.getuser()
    print(
        f"Note: systemd user linger is disabled for {user}. "
        f"Run `sudo loginctl enable-linger {user}` so user timers and "
        "services stay running after SSH disconnects."
    )


def check_systemd_linger() -> CheckResult | None:
    """Return a doctor check for systemd user linger, or None without `loginctl`."""
    linger_ok, detail = systemd_user_linger()
    if linger_ok is None:
        return None
    user = getpass.getuser()
    return CheckResult(
        "systemd",
        "user linger",
        linger_ok,
        detail,
        ""
        if linger_ok
        else (
            f"Run `sudo loginctl enable-linger {user}` so user timers and "
            "services keep running after SSH disconnects."
        ),
    )


def delivery_service_name(host_name: str) -> str:
    return f"campo-delivery-{host_name}.service"


def delivery_timer_name(host_name: str) -> str:
    return f"campo-delivery-{host_name}.timer"


def default_routing_path(config: HostConfig) -> Path:
    """Return the path where generated default routing settings are stored."""
    return config.state_dir / "delivery" / "routing.json"


def delivery_targets_path(config: HostConfig) -> Path:
    """Return the path where rendered multi-target PR sync entries are stored."""
    return config.state_dir / "delivery" / "targets.json"


def write_delivery_targets(config: HostConfig) -> Path:
    """Write `<state_dir>/delivery/targets.json` atomically with mode 0600."""
    return write_targets_json(delivery_targets_path(config), config.delivery.targets)


def effective_delivery_targets(config: HostConfig) -> tuple[DeliveryTarget, ...]:
    """Resolve explicit `delivery.targets` or the single legacy repo/project pair."""
    delivery = config.delivery
    if delivery.targets:
        return delivery.targets
    if config.git_provider.repository and delivery.project_id:
        return (
            DeliveryTarget(
                project_id=delivery.project_id,
                repository=config.git_provider.repository,
                reviewer_pool=delivery.reviewer_pool,
                lead=delivery.lead,
            ),
        )
    return ()


def default_routing_config(config: HostConfig) -> dict[str, Any]:
    """Build a minimal routing JSON config from configured host Hermes profiles.

    Keeps the schema accepted by `control_plane.delivery.reconcile.load_routing`
    and `control_plane.routing.router.gather` so `--reviewer-pool` works out of
    the box without hand-writing a separate `routing.json`. Pool membership at
    runtime comes from Paperclip agent metadata (`campoRole`, `campoIdentity`,
    `campoSeniority`).
    """
    models_by_role: dict[str, list[str]] = {}
    groups: dict[str, str] = {}
    all_aliases: list[str] = []
    for profile in config.hermes.profiles:
        alias = profile.model_key or profile.model.name
        if alias not in all_aliases:
            all_aliases.append(alias)
        groups[alias] = f"{profile.model.provider}/{profile.model.name}"
        role_models = models_by_role.setdefault(profile.role, [])
        if alias not in role_models:
            role_models.append(alias)

    pools: dict[str, dict[str, Any]] = {}
    for role, aliases in sorted(models_by_role.items()):
        pools[role] = {
            "models": aliases,
            "standby": "",
            "default_tier": routing_config.DEFAULT_TIER,
            "max_open": dict(routing_config.DEFAULT_MAX_OPEN),
        }
    # Always declare the configured reviewer pool so `delivery.pool.build` accepts
    # the generated file even if profile roles use custom names.
    reviewer_pool = config.delivery.reviewer_pool
    if reviewer_pool not in pools:
        pools[reviewer_pool] = {
            "models": list(all_aliases),
            "standby": "",
            "default_tier": routing_config.DEFAULT_TIER,
            "max_open": dict(routing_config.DEFAULT_MAX_OPEN),
        }
    return {
        "enabled": True,
        "pools": pools,
        "cooldown": {
            "default_minutes": routing_config.DEFAULT_COOLDOWN_MINUTES,
            "max_hours": routing_config.DEFAULT_MAX_HOURS,
        },
        "escalate_after_hours": routing_config.DEFAULT_ESCALATE_AFTER_HOURS,
        "groups": groups,
        "local": {},
        "labels": routing_config.labels(pools),
    }


def write_default_routing(config: HostConfig) -> Path:
    """Write `<state_dir>/delivery/routing.json` atomically with mode 0600."""
    path = default_routing_path(config)
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(
        path,
        json.dumps(default_routing_config(config), indent=2, sort_keys=True) + "\n",
        mode=0o600,
    )
    return path


def _python_executable(repo_root: Path) -> str:
    venv_python = repo_root / ".venv" / "bin" / "python"
    if venv_python.is_file():
        return str(venv_python)
    return sys.executable or "/usr/bin/python3"


def delivery_service_unit(
    config: HostConfig,
    repo_root: Path,
    *,
    routing_file: Path | None = None,
) -> str:
    """Render a oneshot user systemd service running PR sync for one or more targets."""
    delivery: DeliveryConfig = config.delivery
    gp = config.git_provider
    python_bin = _python_executable(repo_root)
    targets = effective_delivery_targets(config)
    effective_routing = (
        routing_file if routing_file is not None else delivery.routing_file
    )
    if len(targets) > 1:
        argv = [
            python_bin,
            "-m",
            "control_plane.host.delivery_targets",
            "--targets-json",
            str(delivery_targets_path(config)),
            "--git-provider",
            gp.kind,
            "--git-url",
            gp.url,
            "--company-id",
            delivery.company_id,
            "--sla-hours",
            str(delivery.sla_hours),
        ]
    else:
        single = targets[0] if targets else None
        argv = [
            python_bin,
            "-m",
            "control_plane.delivery.reconcile",
            "--git-provider",
            gp.kind,
            "--git-url",
            gp.url,
            "--repository",
            single.repository if single else gp.repository,
            "--company-id",
            delivery.company_id,
            "--project-id",
            single.project_id if single else delivery.project_id,
            "--reviewer-pool",
            single.reviewer_pool if single else delivery.reviewer_pool,
            "--sla-hours",
            str(delivery.sla_hours),
        ]
        if single is not None and single.lead:
            argv.extend(["--lead", single.lead])
        elif delivery.lead:
            argv.extend(["--lead", delivery.lead])
    if gp.token_file is not None:
        argv.extend(["--git-token-file", str(gp.token_file)])
    if effective_routing is not None:
        argv.extend(["--routing", str(effective_routing)])

    env_files = (f"-{delivery.env_file}",) if delivery.env_file is not None else ()
    return render_service(
        ServiceSpec(
            description=f"Campo pull-request review sync and routing ({config.name})",
            after=("network-online.target",),
            working_directory=repo_root,
            environment=(
                ("PAPERCLIP_API_URL", f"http://127.0.0.1:{config.paperclip.port}"),
                ("PAPERCLIP_PUBLIC_URL", config.paperclip.public_url),
            ),
            environment_files=env_files,
            exec_start=shlex.join(argv),
        )
    )


def delivery_timer_unit(config: HostConfig) -> str:
    """Render a user systemd timer triggering the delivery reconciler service."""
    interval = config.delivery.interval_minutes
    # Wait one minute after boot so Paperclip and Hermes finish starting before
    # the first sync tick; OnUnitActiveSec prevents overlapping runs.
    return render_timer(
        TimerSpec(
            description=f"Run Campo pull-request sync every {interval} min ({config.name})",
            unit=delivery_service_name(config.name),
            on_boot_sec="1min",
            on_unit_active_sec=f"{interval}min",
            persistent=True,
        )
    )


def render_delivery_assets(
    config: HostConfig, unit_dir: Path, repo_root: Path
) -> tuple[list[str], Path | None]:
    """Write routing, multi-target manifest (when needed), and systemd PR sync units."""
    if not config.delivery.enabled:
        return [], None
    unit_dir.mkdir(parents=True, exist_ok=True)
    routing_file = config.delivery.routing_file or write_default_routing(config)
    if len(config.delivery.targets) > 1:
        write_targets_json(delivery_targets_path(config), config.delivery.targets)
    svc_name = delivery_service_name(config.name)
    tmr_name = delivery_timer_name(config.name)
    (unit_dir / svc_name).write_text(
        delivery_service_unit(config, repo_root, routing_file=routing_file),
        encoding="utf-8",
    )
    (unit_dir / tmr_name).write_text(delivery_timer_unit(config), encoding="utf-8")
    return [svc_name, tmr_name], routing_file
