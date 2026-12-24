"""HTTP health probe helper for connected-host Zulip endpoints behind SSO."""

from __future__ import annotations

import urllib.error
import urllib.request
from typing import Any

_SSO_REDIRECT_MARKERS = (
    "cloudflareaccess.com",
    "/cdn-cgi/access/login",
    "accounts.google.com",
)


def is_sso_gate(status: int, headers: Any) -> bool:
    """Return True when an HTTPS endpoint responds with an external SSO gate."""
    if headers is None:
        return False
    lower = {str(k).lower(): str(v).lower() for k, v in headers.items()}
    if status == 403 and (
        "cf-access-domain" in lower
        or "cf-mitigated" in lower
        or "cloudflareaccess" in lower.get("www-authenticate", "")
        or "cloudflareaccess.com" in lower.get("location", "")
    ):
        return True
    location = lower.get("location", "")
    return status in (301, 302, 303, 307, 308, 401) and any(
        marker in location for marker in _SSO_REDIRECT_MARKERS
    )


def zulip_server_health(url: str, *, timeout: float = 3.0) -> tuple[bool, str]:
    """Probe Zulip `/api/v1/server_settings`, treating external HTTPS SSO gates as OK."""
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:  # noqa: S310 -- configured Zulip health check
            body = resp.read().decode("utf-8", errors="replace")
            if resp.status == 200:
                return True, f"HTTP 200 ({body[:60].strip() or 'ok'})"
            return False, f"HTTP {resp.status}"
    except urllib.error.HTTPError as exc:
        if url.startswith("https://") and is_sso_gate(exc.code, exc.headers):
            return (
                True,
                f"HTTP {exc.code} behind external SSO (set zulip.internal_url to probe directly)",
            )
        return False, f"HTTP {exc.code}"
    except (urllib.error.URLError, OSError) as exc:
        return False, str(exc)
