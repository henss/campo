"""CLI for connected Linux host deployments (`campo host plan|apply|doctor`)."""

import argparse
import json
import os
import shutil
import socket
import subprocess
import urllib.error
import urllib.request
from dataclasses import asdict
from pathlib import Path
from typing import Any

from control_plane.common.constants import CheckResult
from control_plane.host.config import HostConfig, load
from control_plane.host.paperclip_tools import (
    doctor_paperclip_profiles,
    resolve_tool_preset,
)
from control_plane.host.render import pinned_images, render_all
from control_plane.host.zulip_paperclip import (
    doctor_paperclip_zulip,
    sync_host_zulip_if_configured,
)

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


def _is_sso_gate(status: int, headers: Any) -> bool:
    """Return True when an HTTPS endpoint responds with an external SSO gate."""
    if status == 403 and headers is not None:
        lower = {str(k).lower(): str(v).lower() for k, v in headers.items()}
        if (
            "cf-access-domain" in lower
            or "cf-mitigated" in lower
            or "cloudflareaccess" in lower.get("www-authenticate", "")
            or "cloudflareaccess.com" in lower.get("location", "")
        ):
            return True
    if status in (301, 302, 303, 307, 308, 401) and headers is not None:
        location = str(headers.get("Location") or headers.get("location") or "").lower()
        if any(
            marker in location
            for marker in (
                "cloudflareaccess.com",
                "/cdn-cgi/access/login",
                "accounts.google.com",
            )
        ):
            return True
    return False


def _zulip_health(url: str, *, internal: bool) -> tuple[bool, str]:
    if internal:
        return _http_health(url)
    try:
        with urllib.request.urlopen(url, timeout=PROBE_TIMEOUT_SECONDS) as resp:  # noqa: S310 -- configured Zulip health check
            body = resp.read().decode("utf-8", errors="replace")
            if resp.status == 200:
                return True, f"HTTP 200 ({body[:60].strip() or 'ok'})"
            return False, f"HTTP {resp.status}"
    except urllib.error.HTTPError as exc:
        if url.startswith("https://") and _is_sso_gate(exc.code, exc.headers):
            return (
                True,
                f"HTTP {exc.code} behind external SSO (set zulip.internal_url to probe directly)",
            )
        return False, f"HTTP {exc.code}"
    except (urllib.error.URLError, OSError) as exc:
        return False, str(exc)


def _tcp_open(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=PROBE_TIMEOUT_SECONDS):
            return True
    except OSError:
        return False


def _git_token_present(config: HostConfig) -> tuple[bool, str]:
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


def _doctor_zulip_profiles(config: HostConfig) -> list[CheckResult]:
    if config.zulip.ingress == "paperclip":
        return doctor_paperclip_zulip(config)
    checks: list[CheckResult] = []
    shared_plugin = Path.home() / ".hermes" / "plugins" / "platforms" / "zulip"
    for profile in config.hermes.profiles:
        if profile.zulip is None or not profile.zulip.enabled:
            continue
        if config.hermes.runtime == "host":
            profile_plugin = (
                config.state_dir
                / "hermes"
                / profile.id
                / "plugins"
                / "platforms"
                / "zulip"
            )
            plugin_ok = profile_plugin.is_dir() or shared_plugin.is_dir()
            checks.append(
                CheckResult(
                    f"zulip:{profile.id}",
                    f"plugin ({profile.zulip.email})",
                    plugin_ok,
                    "installed" if plugin_ok else f"missing ({profile_plugin})",
                    ""
                    if plugin_ok
                    else (
                        "Install niyazmft/zulip-hermes-integration into "
                        "plugins/platforms/zulip or switch to hermes.runtime: container."
                    ),
                )
            )
        if profile.env_file is not None:
            env_ok = profile.env_file.is_file()
            checks.append(
                CheckResult(
                    f"zulip:{profile.id}:env",
                    f"credentials ({profile.env_file.name})",
                    env_ok,
                    "present" if env_ok else f"missing ({profile.env_file})",
                    ""
                    if env_ok
                    else "Create the 0600 profile env_file holding ZULIP_API_KEY.",
                )
            )
    return checks


def _doctor_paperclip_profiles(config: HostConfig) -> list[CheckResult]:
    return doctor_paperclip_profiles(config.hermes.profiles, config.hermes.runtime)


def run_doctor(config: HostConfig) -> list[CheckResult]:
    """Check Docker, Paperclip, each Hermes identity, and optional Git provider auth."""
    results: list[CheckResult] = []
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
    results.extend(_doctor_paperclip_profiles(config))
    if config.zulip.enabled:
        base_url = config.zulip.internal_url or config.zulip.url
        z_url = f"{base_url}/api/v1/server_settings"
        z_ok, z_detail = _http_health(z_url)
        if (
            not z_ok
            and config.zulip.internal_url is None
            and z_url.startswith("https://")
            and z_detail.startswith(("HTTP 403", "HTTP 401", "HTTP 30"))
        ):
            z_ok, z_detail = _zulip_health(z_url, internal=False)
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
        results.extend(_doctor_zulip_profiles(config))
    if config.git_provider.kind != "none":
        tok_ok, tok_detail = _git_token_present(config)
        results.append(
            CheckResult(
                f"git_provider:{config.git_provider.kind}",
                f"credentials ({config.git_provider.repository})",
                tok_ok,
                tok_detail,
                ""
                if tok_ok
                else "Set the configured token_env or create the 0600 token_file.",
            )
        )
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
        if config.delivery.routing_file is not None:
            rt_ok = config.delivery.routing_file.is_file()
            results.append(
                CheckResult(
                    "delivery",
                    f"routing file ({config.delivery.routing_file.name})",
                    rt_ok,
                    "present" if rt_ok else f"missing ({config.delivery.routing_file})",
                    ""
                    if rt_ok
                    else "Create the routing JSON file referenced by delivery.routing_file.",
                )
            )
    return results


def _plan_payload(config: HostConfig) -> dict[str, Any]:
    images = pinned_images()
    return {
        "name": config.name,
        "state_dir": str(config.state_dir),
        "models": {
            key: f"{binding.provider}/{binding.name}"
            for key, binding in sorted(config.models.items())
        },
        "default_model": config.default_model,
        "paperclip": {
            "port": config.paperclip.port,
            "public_url": config.paperclip.public_url,
            "image": config.paperclip.image or images["paperclip"],
            **(
                {"company_id": config.paperclip.company_id}
                if config.paperclip.company_id is not None
                else {}
            ),
            **(
                {"project_id": config.paperclip.project_id}
                if config.paperclip.project_id is not None
                else {}
            ),
        },
        "hermes": {
            "runtime": config.hermes.runtime,
            "executable": config.hermes.executable,
            "listen_host": config.hermes.listen_host,
            "include_campo_rules": config.hermes.include_campo_rules,
            "image": (
                config.hermes.image or images["hermes_managed"]
                if config.hermes.runtime == "container"
                else None
            ),
            "profiles": [
                {
                    "id": p.id,
                    "name": p.name,
                    "role": p.role,
                    "port": p.port,
                    "model": f"{p.model.provider}/{p.model.name}",
                    **({"model_key": p.model_key} if p.model_key is not None else {}),
                    **(
                        {
                            "paperclip_mcp_preset": resolve_tool_preset(
                                p.paperclip, p.role
                            )
                        }
                        if p.paperclip is not None and p.paperclip.mcp_enabled
                        else {}
                    ),
                    **(
                        {"paperclip_agent_id": p.paperclip.agent_id}
                        if p.paperclip is not None and p.paperclip.agent_id is not None
                        else {}
                    ),
                }
                for p in config.hermes.profiles
            ],
        },
        "zulip": {
            "enabled": config.zulip.enabled,
            "ingress": config.zulip.ingress,
            "url": config.zulip.url,
            **(
                {"internal_url": config.zulip.internal_url}
                if config.zulip.internal_url is not None
                else {}
            ),
        },
        "git_provider": {
            "kind": config.git_provider.kind,
            "repository": config.git_provider.repository,
        },
        "delivery": {
            "enabled": config.delivery.enabled,
            "interval_minutes": config.delivery.interval_minutes,
            "reviewer_pool": config.delivery.reviewer_pool,
        },
    }


def _require_bin(name: str) -> str:
    found = shutil.which(name)
    if not found:
        raise RuntimeError(f"Required executable `{name}` was not found on PATH.")
    return found


def _apply_live(config: HostConfig, rendered: dict[str, Any]) -> None:
    docker = _require_bin("docker")
    subprocess.run(  # noqa: S603 -- fixed docker compose command
        [
            docker,
            "compose",
            "-f",
            rendered["paperclip_compose"],
            "up",
            "-d",
            "--wait",
        ],
        check=True,
    )
    units_to_enable: list[str] = []
    if config.hermes.runtime == "host":
        units_to_enable.extend(rendered["systemd_units"])
    elif rendered["hermes_compose"]:
        subprocess.run(  # noqa: S603 -- fixed docker compose command
            [
                docker,
                "compose",
                "-f",
                rendered["hermes_compose"],
                "up",
                "-d",
                "--wait",
            ],
            check=True,
        )
    delivery_timers = [
        unit for unit in rendered.get("delivery_units", []) if unit.endswith(".timer")
    ]
    units_to_enable.extend(delivery_timers)
    if units_to_enable:
        systemctl = _require_bin("systemctl")
        subprocess.run(  # noqa: S603 -- fixed systemctl command
            [systemctl, "--user", "daemon-reload"], check=True
        )
        for unit in units_to_enable:
            subprocess.run(  # noqa: S603 -- fixed systemctl command
                [systemctl, "--user", "enable", "--now", unit], check=True
            )
    if config.zulip.enabled and config.zulip.ingress == "paperclip":
        sync_host_zulip_if_configured(config)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="campo host",
        description="Deploy and check Campo directly on a connected Linux host.",
    )
    sub = parser.add_subparsers(dest="action", required=True)
    for name, help_text in (
        ("plan", "Validate host YAML and print the deployment plan"),
        ("apply", "Render configs/units and start Paperclip and Hermes"),
        ("doctor", "Check host binaries, Paperclip health, and Hermes gateways"),
    ):
        cmd = sub.add_parser(name, help=help_text)
        cmd.add_argument("config", type=Path, help="Path to host YAML configuration")
        if name == "apply":
            cmd.add_argument(
                "--render-only",
                action="store_true",
                help="Write files and systemd units without starting services",
            )
        if name in ("plan", "doctor"):
            cmd.add_argument(
                "--format",
                choices=("text", "json"),
                default="text",
                help="Output format (default: text)",
            )
            cmd.add_argument("--json", action="store_true", help="Emit JSON output")
    return parser


def _print_plan(payload: dict[str, Any], *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
        return
    print(f"Host: {payload['name']} ({payload['state_dir']})")
    pc = payload["paperclip"]
    print(f"Paperclip: {pc['public_url']} (port {pc['port']}, image {pc['image']})")
    hm = payload["hermes"]
    print(
        f"Hermes: runtime={hm['runtime']} listen_host={hm['listen_host']} "
        f"campo_rules={hm['include_campo_rules']}"
    )
    for prof in hm["profiles"]:
        model_label = (
            f"{prof['model_key']} ({prof['model']})"
            if prof.get("model_key")
            else prof["model"]
        )
        print(f"  - {prof['id']} ({prof['role']}, port {prof['port']}): {model_label}")
    if payload["zulip"]["enabled"]:
        print(
            f"Zulip: {payload['zulip']['url']} (ingress={payload['zulip']['ingress']})"
        )
    if payload["git_provider"]["kind"] != "none":
        gp = payload["git_provider"]
        print(f"Git provider: {gp['kind']} ({gp['repository']})")
    if payload["delivery"]["enabled"]:
        dl = payload["delivery"]
        print(
            f"Delivery: pool={dl['reviewer_pool']} every {dl['interval_minutes']} min"
        )


def _print_doctor(results: list[CheckResult], *, as_json: bool) -> None:
    if as_json:
        print(json.dumps([asdict(r) for r in results], indent=2, sort_keys=True))
        return
    for r in results:
        mark = "OK" if r.ok else "FAIL"
        print(f"[{mark}] {r.component} | {r.check}: {r.detail}")
        if not r.ok and r.fix:
            print(f"       fix: {r.fix}")


def main(argv: list[str] | None = None) -> None:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        config = load(args.config)
    except (OSError, ValueError) as exc:
        parser.exit(2, f"campo host: {exc}\n")

    as_json = bool(getattr(args, "json", False)) or (
        getattr(args, "format", "text") == "json"
    )
    if args.action == "plan":
        _print_plan(_plan_payload(config), as_json=as_json)
        return
    if args.action == "apply":
        rendered = render_all(config)
        if not args.render_only:
            _apply_live(config, rendered)
        print(json.dumps(rendered, indent=2, sort_keys=True))
        return
    results = run_doctor(config)
    _print_doctor(results, as_json=as_json)
    if any(not r.ok for r in results):
        raise SystemExit(1)
