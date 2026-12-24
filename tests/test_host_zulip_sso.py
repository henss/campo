"""Tests for host Zulip internal URL, default streams, API key fallback, and SSO doctor."""

from __future__ import annotations

import urllib.error
import urllib.request
from email.message import Message
from pathlib import Path
from typing import Any

import pytest
import yaml

from control_plane.host import cli, config, zulip_paperclip


def _write_yaml(path: Path, data: dict[str, Any]) -> Path:
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return path


def test_internal_url_default_streams_api_key_fallback_and_sso_doctor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lead_env = tmp_path / "lead.env"
    lead_env.write_text("PAPERCLIP_API_KEY=runtime-key\n", encoding="utf-8")
    lead_env.chmod(0o600)
    zulip_env = tmp_path / "lead-zulip.env"
    zulip_env.write_text("ZULIP_API_KEY=zulip-secret-value\n", encoding="utf-8")
    zulip_env.chmod(0o600)
    delivery_env = tmp_path / "delivery.env"
    delivery_env.write_text("PAPERCLIP_API_KEY=board-api-key\n", encoding="utf-8")
    delivery_env.chmod(0o600)
    raw: dict[str, Any] = {
        "name": "dev-vm",
        "state_dir": str(tmp_path / "state"),
        "paperclip": {"port": 3100, "company_id": "co-1", "project_id": "proj-1"},
        "zulip": {
            "enabled": True,
            "ingress": "paperclip",
            "url": "https://chat.example.com/",
            "internal_url": "https://zulip.internal.local/",
            "default_streams": ["general", "rental-management"],
        },
        "git_provider": {
            "kind": "github",
            "repository": "acme/repo",
            "token_env": "GITHUB_TOKEN",
        },
        "delivery": {
            "enabled": True,
            "company_id": "co-1",
            "project_id": "proj-1",
            "env_file": str(delivery_env),
        },
        "hermes": {
            "runtime": "container",
            "profiles": [
                {
                    "id": "lead",
                    "name": "Lead",
                    "role": "lead",
                    "port": 8642,
                    "model": {"provider": "openai-codex", "name": "gpt-5.4"},
                    "env_file": str(lead_env),
                    "paperclip": {"agent_id": "agent-lead"},
                    "zulip": {
                        "email": "lead-bot@chat.example.com",
                        "env_file": str(zulip_env),
                    },
                }
            ],
        },
    }
    cfg = config.load(_write_yaml(tmp_path / "sso.yml", raw))
    assert cfg.zulip.internal_url == "https://zulip.internal.local"
    assert cfg.zulip.default_streams == ("general", "rental-management")

    monkeypatch.delenv("PAPERCLIP_OWNER_EMAIL", raising=False)
    monkeypatch.delenv("PAPERCLIP_OWNER_PASSWORD", raising=False)
    monkeypatch.delenv("PAPERCLIP_API_KEY", raising=False)
    assert zulip_paperclip.resolve_owner_credentials(cfg) is None
    assert zulip_paperclip.resolve_paperclip_api_key(cfg) == "board-api-key"
    assert zulip_paperclip.resolve_paperclip_caller(cfg) is not None

    seen_site_urls: list[str] = []

    def fake_call(path: str, body: Any = None, method: str | None = None) -> Any:
        if path == "/api/instance/settings/experimental":
            return {"enableChatConnectors": True}
        if path == "/api/companies/co-1/chat-endpoints" and body is None:
            return []
        if path == "/api/companies/co-1/chat-endpoints" and body is not None:
            return {
                "id": "ep-1",
                "provider": "zulip",
                "assignedAgentId": "agent-lead",
                "status": "draft",
            }
        if path == "/api/chat-endpoints/ep-1" and method == "PATCH":
            return {
                "id": "ep-1",
                "provider": "zulip",
                "assignedAgentId": "agent-lead",
                "status": "draft",
            }
        if path == "/api/chat-endpoints/ep-1/setup":
            seen_site_urls.append(body["credentials"]["siteUrl"])
            return {"id": "ep-1", "status": "verifying", "setup": {"step": "test"}}
        raise AssertionError(f"Unexpected call: {method} {path}")

    zulip_paperclip.sync_zulip_endpoints(cfg, fake_call)
    assert seen_site_urls == ["https://zulip.internal.local"]

    headers = Message()
    headers["cf-access-domain"] = "team.cloudflareaccess.com"

    def raise_sso(_url: str, timeout: float = 3.0) -> Any:  # pylint: disable=unused-argument
        raise urllib.error.HTTPError(
            "https://chat.example.com/api/v1/server_settings",
            403,
            "Forbidden",
            headers,
            None,
        )

    monkeypatch.setattr(urllib.request, "urlopen", raise_sso)
    ok, detail = cli._zulip_health(  # pylint: disable=protected-access
        "https://chat.example.com/api/v1/server_settings", internal=False
    )
    assert ok is True
    assert "external SSO" in detail
