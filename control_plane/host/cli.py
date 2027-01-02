"""CLI for connected Linux host deployments (`campo host plan|apply|doctor`)."""

import argparse
import json
import shutil
import socket
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from control_plane.common.constants import CheckResult
from control_plane.host import (
    approvals,
    browser,
    cli_output,
    container_memory,
    readonly_mounts,
)
from control_plane.host.cli_output import print_doctor, print_plan
from control_plane.host.cli_parser import build_parser
from control_plane.host.compose_project import retire_legacy_containers_if_marked
from control_plane.host.config import HostConfig, load
from control_plane.host.container_resources import doctor_memory_results
from control_plane.host.delivery import (
    check_systemd_linger,
    default_routing_path,
    systemd_user_linger,
    warn_if_linger_disabled,
)
from control_plane.host.discussions.health import doctor_discussions
from control_plane.host.env_checks import (
    CLAUDE_OAUTH_TOKEN_ENV as CLAUDE_OAUTH_TOKEN_ENV,
)
from control_plane.host.env_checks import (
    CLAUDE_SUBSCRIPTION_PROVIDER as CLAUDE_SUBSCRIPTION_PROVIDER,
)
from control_plane.host.env_checks import (
    doctor_delivery_token,
)
from control_plane.host.env_checks import (
    doctor_profile_env_files as _doctor_profile_env_files,
)
from control_plane.host.feedback.bridge import (
    disable_feedback_assets as _disable_feedback_assets,
)
from control_plane.host.feedback.bridge import doctor_feedback as _doctor_feedback
from control_plane.host.feedback.reachability import doctor_feedback_reachability
from control_plane.host.forgejo_auth import agent_warnings
from control_plane.host.git_auth import doctor_container_git_auth
from control_plane.host.git_ca import doctor_git_ca
from control_plane.host.hiring import doctor_hiring
from control_plane.host.internal_tls import doctor_internal_tls
from control_plane.host.paperclip_agents import (
    doctor_routing_groups,
    sync_host_paperclip_agents_if_configured,
)
from control_plane.host.paperclip_tools import doctor_paperclip_profiles
from control_plane.host.render import render_all
from control_plane.host.scorecard import doctor_scorecard
from control_plane.host.storage import doctor_storage
from control_plane.host.storage.archives import prune_archives
from control_plane.host.storage.retention import prune_dumps
from control_plane.host.zulip_health import (
    doctor_zulip_profiles,
    resolve_doctor_origin,
    zulip_server_health,
)
from control_plane.host.zulip_paperclip import sync_host_zulip_if_configured

# Short loopback probe timeouts keep `campo host doctor` responsive even when a
# service is down or not started yet.
PROBE_TIMEOUT_SECONDS = 3.0


def _http_health(url: str) -> tuple[bool, str]:
    try:
        with urllib.request.urlopen(url, timeout=PROBE_TIMEOUT_SECONDS) as resp:  # noqa: S310 -- loopback health check
            body = resp.read().decode("utf-8", errors="replace")
            if resp.status == 200:
                return True, f"HTTP 200 ({body[:60].strip() or 'ok'})"
            return False, f"HTTP {resp.status}"
    except (urllib.error.URLError, OSError) as exc:
        return False, str(exc)


def _tcp_open(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=PROBE_TIMEOUT_SECONDS):
            return True
    except OSError:
        return False


_systemd_user_linger = systemd_user_linger
_print_plan = print_plan
_print_doctor = print_doctor


def _doctor_paperclip_profiles(config: HostConfig) -> list[CheckResult]:
    return doctor_paperclip_profiles(config.hermes.profiles, config.hermes.runtime)


def _probe_zulip_server(config: HostConfig) -> tuple[str, tuple[bool, str]]:
    origin, direct = resolve_doctor_origin(config.zulip)
    url = f"{origin}/api/v1/server_settings"
    if direct:
        return url, zulip_server_health(
            url, timeout=PROBE_TIMEOUT_SECONDS, public_url=config.zulip.url
        )
    if config.zulip.ingress == "paperclip":
        return url, zulip_server_health(url, timeout=PROBE_TIMEOUT_SECONDS)
    return url, _http_health(url)


def run_doctor(
    config: HostConfig, *, meminfo_path: Path = container_memory.MEMINFO
) -> list[CheckResult]:
    """Check Docker, Paperclip, each Hermes identity, and optional Git provider auth."""
    results = readonly_mounts.doctor(config) + approvals.approval_checks(config)
    docker_bin = shutil.which("docker")
    results.append(
        CheckResult(
            "host",
            "docker binary",
            bool(docker_bin),
            docker_bin or "not found on PATH",
            "" if docker_bin else "Install Docker Engine with the Compose plugin.",
        )
    )
    if config.hermes.runtime == "host":
        hermes_bin = shutil.which(config.hermes.executable)
        results.append(
            CheckResult(
                "hermes",
                "host executable",
                bool(hermes_bin),
                hermes_bin or f"{config.hermes.executable} not found on PATH",
                ""
                if hermes_bin
                else "Install Hermes or set hermes.executable in your host config.",
            )
        )
    pc_url = f"http://127.0.0.1:{config.paperclip.port}/api/health"
    ok, detail = _http_health(pc_url)
    results.append(
        CheckResult(
            "paperclip",
            f"health ({pc_url})",
            ok,
            detail,
            ""
            if ok
            else "Run `campo host apply` and inspect Paperclip container logs.",
        )
    )
    for profile in config.hermes.profiles:
        host = config.hermes.listen_host
        up = _tcp_open(host, profile.port)
        results.append(
            CheckResult(
                f"hermes:{profile.id}",
                f"gateway {host}:{profile.port}",
                up,
                "listening" if up else "not listening",
                ""
                if up
                else (
                    f"Check `systemctl --user status campo-hermes-{config.name}-{profile.id}.service`."
                    if config.hermes.runtime == "host"
                    else f"Check Docker Compose logs for hermes-{profile.id}."
                ),
            )
        )
    results.extend(_doctor_profile_env_files(config))
    results.extend(_doctor_paperclip_profiles(config))
    if config.zulip.enabled:
        z_url, (z_ok, z_detail) = _probe_zulip_server(config)
        results.append(
            CheckResult(
                "zulip",
                f"server ({z_url})",
                z_ok,
                z_detail,
                ""
                if z_ok
                else "Verify the Zulip server is running and reachable from this host.",
            )
        )
        results.extend(doctor_zulip_profiles(config))
    if config.feedback.enabled:
        results.append(_doctor_feedback(config))
        results.extend(doctor_feedback_reachability(config))
    results.extend(doctor_delivery_token(config))
    results.extend(doctor_container_git_auth(config))
    results.extend(doctor_git_ca(config))
    if config.delivery.enabled:
        if config.delivery.env_file is not None:
            env_ok = config.delivery.env_file.is_file()
            results.append(
                CheckResult(
                    "delivery",
                    f"env file ({config.delivery.env_file.name})",
                    env_ok,
                    "present" if env_ok else f"missing ({config.delivery.env_file})",
                    ""
                    if env_ok
                    else "Create the 0600 delivery env file with Paperclip and Git host tokens.",
                )
            )
        routing_path = config.delivery.routing_file or default_routing_path(config)
        rt_ok = routing_path.is_file()
        results.append(
            CheckResult(
                "delivery",
                f"routing file ({routing_path.name})",
                rt_ok,
                "present" if rt_ok else f"missing ({routing_path})",
                ""
                if rt_ok
                else (
                    "Create the routing JSON file referenced by delivery.routing_file."
                    if config.delivery.routing_file is not None
                    else "Run `campo host apply` to generate the default routing JSON file."
                ),
            )
        )
        results.extend(doctor_routing_groups(config))
    if (
        config.hermes.runtime == "host"
        or config.delivery.enabled
        or config.zulip.discussions.enabled
    ):
        linger_check = check_systemd_linger()
        if linger_check is not None:
            results.append(linger_check)
    results.extend(doctor_memory_results(config, meminfo_path=meminfo_path))
    results.extend(doctor_discussions(config))
    results.extend(doctor_scorecard(config))
    results.extend(doctor_internal_tls(config))
    results.extend(doctor_hiring(config))
    results.extend(doctor_storage(config))
    results.extend(browser.doctor(config))
    return results


def _plan_payload(config: HostConfig) -> dict[str, Any]:
    return cli_output.plan_payload(config)


def _require_bin(name: str) -> str:
    found = shutil.which(name)
    if not found:
        raise RuntimeError(f"Required executable `{name}` was not found on PATH.")
    return found


def _compose_up(docker: str, compose_file: str) -> None:
    retire_legacy_containers_if_marked(docker, compose_file)
    subprocess.run(  # noqa: S603 -- fixed docker compose command
        [docker, "compose", "-f", compose_file, "up", "-d", "--wait"], check=True
    )


def _restart_discussions_on_url_change(
    systemctl: str, rendered: dict[str, Any]
) -> None:
    if not rendered.get("paperclip_public_url_changed"):
        return
    for unit in rendered.get("discussions_units", []):
        subprocess.run(  # noqa: S603 -- fixed systemctl command
            [systemctl, "--user", "restart", unit], check=True
        )


def _record_applied_public_url(config: HostConfig, rendered: dict[str, Any]) -> None:
    if not rendered.get("discussions_units"):
        return
    path = config.state_dir / "paperclip" / "applied_public_url"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(config.paperclip.public_url + "\n", encoding="utf-8")
    except OSError as error:
        # A stale marker only causes a harmless extra watcher restart next time.
        print(f"Could not record the applied Paperclip URL: {error}", file=sys.stderr)


def _apply_live(config: HostConfig, rendered: dict[str, Any]) -> None:
    docker = _require_bin("docker")
    _compose_up(docker, rendered["paperclip_compose"])
    units_to_enable: list[str] = []
    if config.hermes.runtime == "host":
        units_to_enable.extend(rendered["systemd_units"])
    elif rendered["hermes_compose"]:
        _compose_up(docker, rendered["hermes_compose"])
    if rendered.get("hire_compose"):
        _compose_up(docker, rendered["hire_compose"])
    if rendered.get("tls_compose"):
        _compose_up(docker, rendered["tls_compose"])
    delivery_timers = [
        unit for unit in rendered.get("delivery_units", []) if unit.endswith(".timer")
    ]
    scorecard_timers = [
        unit for unit in rendered.get("scorecard_units", []) if unit.endswith(".timer")
    ]
    units_to_enable.extend(delivery_timers)
    units_to_enable.extend(scorecard_timers)
    units_to_enable.extend(rendered.get("discussions_units", []))
    feedback_units = rendered.get("feedback_units", [])
    units_to_enable.extend(feedback_units)
    feedback_systemctl = _disable_feedback_assets(rendered)
    if units_to_enable or feedback_systemctl is not None:
        systemctl = feedback_systemctl or _require_bin("systemctl")
        subprocess.run(  # noqa: S603 -- fixed systemctl command
            [systemctl, "--user", "daemon-reload"], check=True
        )
        for unit in units_to_enable:
            subprocess.run(  # noqa: S603 -- fixed systemctl command
                [systemctl, "--user", "enable", "--now", unit], check=True
            )
        for unit in feedback_units:
            # enable --now does not restart an active unit. The feedback service
            # loads runtime.json at startup, so apply must reload changed config.
            subprocess.run(  # noqa: S603 -- fixed systemctl command
                [systemctl, "--user", "restart", unit], check=True
            )
        _restart_discussions_on_url_change(systemctl, rendered)
        linger_ok, linger_detail = _systemd_user_linger()
        warn_if_linger_disabled(linger_ok, linger_detail)
    sync_host_paperclip_agents_if_configured(config)
    if config.zulip.enabled and config.zulip.ingress == "paperclip":
        sync_host_zulip_if_configured(config)
    _record_applied_public_url(config, rendered)


def _apply_host(
    config: HostConfig,
    *,
    render_only: bool,
    parser: argparse.ArgumentParser,
) -> None:
    # Rendering never stops services or removes a disabled feedback unit. A
    # later live apply can therefore still find and disable the running unit.
    if not render_only:
        try:
            browser.preflight(config)
        except (OSError, RuntimeError, ValueError) as error:
            parser.exit(2, f"campo host: {error}\n")
    rendered = render_all(config)
    if not render_only:
        # Keep the existing CLI exception behavior for service failures. Browser
        # route failures already carry recovery instructions in their messages.
        browser.apply_live(config, lambda: _apply_live(config, rendered))
    print(json.dumps(rendered, indent=2, sort_keys=True))


def storage_command(args: argparse.Namespace, config: HostConfig) -> None:
    if args.action == "prune-archives":
        return prune_archives(config, args.apply, args.duplicates)
    return prune_dumps(config, args.apply)


def main(argv: list[str] | None = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.action in ("prune-archives", "prune-dumps"):
            config = load(
                args.config,
                preserve_state_links=True,
                resolve_browser_access=False,
            )
            return storage_command(args, config)
        config = load(args.config, resolve_browser_access=args.action != "doctor")
    except (OSError, ValueError) as exc:
        parser.exit(2, f"campo host: {exc}\n")

    as_json = getattr(args, "json", False) or getattr(args, "format", None) == "json"
    if args.action == "plan":
        print_plan(_plan_payload(config), as_json=as_json)
        return
    if args.action == "apply":
        try:
            config = readonly_mounts.checked_config(config)
        except ValueError as exc:
            parser.exit(2, f"campo host: {exc}\n")
        for warning in agent_warnings(config):
            print(f"WARNING: {warning}", file=sys.stderr)
        _apply_host(config, render_only=args.render_only, parser=parser)
        return
    results = run_doctor(config)
    print_doctor(results, as_json=as_json)
    if any(not r.ok for r in results):
        raise SystemExit(1)
