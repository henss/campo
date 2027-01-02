"""Human-readable and JSON printers for `campo host plan` and `doctor`."""

from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path
from typing import Any

from control_plane.common.constants import CheckResult
from control_plane.host import approvals, container_memory, readonly_mounts
from control_plane.host.config import HostConfig
from control_plane.host.container_resources import (
    explicit_mem_warnings,
    hiring_effective,
    profile_effective,
    shared_default_mib,
)
from control_plane.host.delivery_targets import build_plan_sections
from control_plane.host.discussions.health import build_discussions_plan
from control_plane.host.forgejo_auth import agent_warnings
from control_plane.host.internal_tls import INTERNAL_TLS_PROXY_HOST
from control_plane.host.paperclip_tools import resolve_tool_preset
from control_plane.host.render import host_network_name, pinned_images


def hermes_plan(
    config: HostConfig,
    images: dict[str, str],
    *,
    meminfo_path: Path = container_memory.MEMINFO,
    default_mib_: int | None = None,
) -> dict[str, Any]:
    if config.hermes.runtime == "container" and default_mib_ is None:
        default_mib_ = shared_default_mib(config, meminfo_path=meminfo_path)
    return {
        "runtime": config.hermes.runtime,
        "executable": config.hermes.executable,
        "listen_host": config.hermes.listen_host,
        "include_campo_rules": config.hermes.include_campo_rules,
        "image": (
            config.hermes.image or images["hermes_managed"]
            if config.hermes.runtime == "container"
            else None
        ),
        **(
            {
                "network": host_network_name(config.name),
                "internal_tls": config.hermes.internal_tls,
            }
            if config.hermes.runtime == "container"
            else {}
        ),
        "profiles": [
            {
                "id": p.id,
                "approvals": p.approvals or "Hermes default",
                "name": p.name,
                "role": p.role,
                "port": p.port,
                "model": f"{p.model.provider}/{p.model.name}",
                **(
                    {"internal_url": f"https://{INTERNAL_TLS_PROXY_HOST}:{p.port}"}
                    if config.hermes.runtime == "container"
                    and config.hermes.internal_tls
                    else {}
                ),
                **({"model_key": p.model_key} if p.model_key is not None else {}),
                **(
                    {"paperclip_mcp_preset": resolve_tool_preset(p.paperclip, p.role)}
                    if p.paperclip is not None and p.paperclip.mcp_enabled
                    else {}
                ),
                **(
                    {"paperclip_agent_id": p.paperclip.agent_id}
                    if p.paperclip is not None and p.paperclip.agent_id is not None
                    else {}
                ),
                **(
                    {
                        "resources": profile_effective(
                            config,
                            p,
                            meminfo_path=meminfo_path,
                            default_mib_=default_mib_,
                        ).as_dict()
                    }
                    if config.hermes.runtime == "container"
                    else {}
                ),
            }
            for p in config.hermes.profiles
        ],
    }


def plan_payload(
    config: HostConfig, *, meminfo_path: Path = container_memory.MEMINFO
) -> dict[str, Any]:
    images = pinned_images()
    shared_default = (
        shared_default_mib(config, meminfo_path=meminfo_path)
        if config.hermes.runtime == "container"
        else None
    )
    warnings = agent_warnings(config)
    warnings.extend(explicit_mem_warnings(config, meminfo_path=meminfo_path))
    warnings.extend(
        f"{check.component} approvals: {check.detail}"
        for check in approvals.approval_checks(config)
        if check.warning
    )
    return {
        **readonly_mounts.plan(config),
        **({"warnings": warnings} if warnings else {}),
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
            "browser_access": config.paperclip.browser_access,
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
        "browser_access": {
            "enabled": config.paperclip.browser_access,
            "access": config.browser_access,
            "warning": (
                "Changing the public URL recreates Paperclip and may end sessions."
                if config.paperclip.browser_access
                else ""
            ),
        },
        "hermes": hermes_plan(
            config, images, meminfo_path=meminfo_path, default_mib_=shared_default
        ),
        "feedback": {
            "enabled": config.feedback.enabled,
            "mode": config.feedback.mode,
            "repository": config.feedback.repository,
            "port": config.feedback.port,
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
            **(
                {"proxy_upstream": config.zulip.proxy_upstream}
                if config.zulip.proxy_upstream is not None
                else {}
            ),
        },
        "discussions": build_discussions_plan(config),
        **build_plan_sections(config.git_provider, config.delivery),
        "scorecard": {
            "enabled": config.scorecard.enabled,
            "interval_minutes": config.scorecard.interval_minutes,
        },
        "hiring": {
            "enabled": config.hiring.enabled,
            "slots": config.hiring.slots if config.hiring.enabled else 0,
            **(
                {
                    "resources": hiring_effective(
                        config, meminfo_path=meminfo_path, default_mib_=shared_default
                    ).as_dict()
                }
                if config.hiring.enabled and config.hermes.runtime == "container"
                else {}
            ),
        },
    }


def _print_browser_access(payload: dict[str, Any]) -> None:
    if not payload.get("browser_access", {}).get("enabled"):
        return
    print("Private HTTPS routes: enabled (opt-in)")
    print("Warning: changing the public URL recreates Paperclip and may end sessions.")


def print_plan(payload: dict[str, Any], *, as_json: bool) -> None:
    _show_plan(payload, as_json=as_json)
    if any(not entry["ok"] for entry in payload.get("readonly_mounts", [])):
        raise SystemExit(1)


def _show_host(payload: dict[str, Any]) -> None:
    print(f"Host: {payload['name']} ({payload['state_dir']})")
    for mount in payload.get("readonly_mounts", []):
        print(mount["detail"])


def _print_profile_plan(prof: dict[str, Any]) -> None:
    model_label = (
        f"{prof['model_key']} ({prof['model']})"
        if prof.get("model_key")
        else prof["model"]
    )
    print(
        f"  - {prof['id']} ({prof['role']}, port {prof['port']}): {model_label} "
        f"approvals={prof['approvals']}"
    )
    if prof.get("resources"):
        res = prof["resources"]
        print(
            f"    resources: mem_limit={res.get('mem_limit')} "
            f"pids_limit={res.get('pids_limit')}"
            + (f" shm_size={res['shm_size']}" if res.get("shm_size") else "")
        )


def _show_plan(payload: dict[str, Any], *, as_json: bool) -> None:
    """Print `campo host plan` output in JSON or plain-text format."""
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
        return
    _show_host(payload)
    pc = payload["paperclip"]
    print(f"Paperclip: {pc['public_url']} (port {pc['port']}, image {pc['image']})")
    _print_browser_access(payload)
    hm = payload["hermes"]
    print(
        f"Hermes: runtime={hm['runtime']} listen_host={hm['listen_host']} "
        f"campo_rules={hm['include_campo_rules']}"
    )
    for warning in payload.get("warnings", []):
        print(f"WARNING: {warning}")
    for prof in hm["profiles"]:
        _print_profile_plan(prof)
    if payload.get("hiring", {}).get("resources"):
        print(f"  Hiring slots resources: {payload['hiring']['resources']}")
    if payload["zulip"]["enabled"]:
        print(
            f"Zulip: {payload['zulip']['url']} (ingress={payload['zulip']['ingress']})"
        )
    disc = payload.get("discussions", {})
    if disc.get("enabled"):
        print(
            f"Discussions: moderator={disc['moderator']} ({disc['moderator_model']}) "
            f"min_rounds={disc['default_min_rounds']} max_turns={disc['default_max_turns']}"
        )
    if payload["git_provider"]["kind"] != "none":
        gp = payload["git_provider"]
        print(f"Git provider: {gp['kind']} ({gp['repository']})")
    if payload["delivery"]["enabled"]:
        dl = payload["delivery"]
        print(
            f"Delivery: pool={dl['reviewer_pool']} every {dl['interval_minutes']} min"
        )
    if payload["scorecard"]["enabled"]:
        sc = payload["scorecard"]
        print(f"Scorecard: every {sc['interval_minutes']} min")


def print_doctor(results: list[CheckResult], *, as_json: bool) -> None:
    """Print `campo host doctor` check results in JSON or plain-text format."""
    if as_json:
        print(json.dumps([asdict(r) for r in results], indent=2, sort_keys=True))
        return
    for r in results:
        mark = "FAIL" if not r.ok else "WARN" if r.warning else "OK"
        print(f"[{mark}] {r.component} | {r.check}: {r.detail}")
        if not r.ok and r.fix:
            print(f"       fix: {r.fix}")
