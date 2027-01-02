"""Slot port math and HAProxy routes for dynamic hiring slots.

Kept out of ``hiring.py`` so the hiring parser/renderer stays under the
module line cap: these helpers only depend on the hiring config shape
and on fixed in-slot loopback ports.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from control_plane.host.config import HostConfig
    from control_plane.host.hiring import HiringConfig


def slot_ports(cfg: HiringConfig, index: int) -> tuple[int, int]:
    """Return `(gateway_port, dashboard_port)` for 1-based slot `index`."""
    offset = index - 1
    return cfg.base_gateway_port + offset, cfg.base_dashboard_port + offset


def hire_tls_upstreams(config: HostConfig) -> list[tuple[int, str, int]]:
    """Return `(listen_port, upstream_host, upstream_port)` for TLS termination."""
    if not config.hiring.enabled:
        return []
    upstreams: list[tuple[int, str, int]] = []
    for idx in range(1, config.hiring.slots + 1):
        gw_port, dash_port = slot_ports(config.hiring, idx)
        # Target `hire-slot-<idx>` because `hire-slot-<idx>-routes` shares its
        # network namespace via `network_mode: service:` and has no Docker DNS entry.
        host = f"hire-slot-{idx}"
        upstreams.append((gw_port, host, gw_port))
        upstreams.append((dash_port, host, dash_port))
    return upstreams


def render_slot_routes_cfg(
    gateway_port: int,
    dashboard_port: int,
    *,
    internal_dashboard_port: int,
    internal_gateway_port: int,
) -> str:
    """Render per-slot HAProxy routing with Hermes Dashboard Host rewrite."""
    return (
        "defaults\n"
        "    mode http\n"
        "    timeout connect 3s\n"
        # Match nginx INTERNAL_TLS_PROXY_TIMEOUT (300s) so long synchronous
        # Hermes gateway turns are not cut off early by HAProxy.
        "    timeout client 300s\n"
        "    timeout server 300s\n\n"
        "frontend slot_gateway\n"
        f"    bind 0.0.0.0:{gateway_port}\n"
        "    default_backend gateway\n\n"
        "frontend slot_dashboard\n"
        f"    bind 0.0.0.0:{dashboard_port}\n"
        "    default_backend management\n\n"
        "backend management\n"
        "    # Hermes Dashboard rejects non-loopback Host headers with HTTP 400.\n"
        f"    http-request set-header Host 127.0.0.1:{internal_dashboard_port}\n"
        f"    server dashboard 127.0.0.1:{internal_dashboard_port}\n\n"
        "backend gateway\n"
        f"    server profile 127.0.0.1:{internal_gateway_port}\n"
    )
