"""Tests for connected-host git identity and profile credential doctor checks."""

import json
import os
import shutil
from pathlib import Path
from typing import Any

import pytest
import yaml

from control_plane.host import cli, config, render

REPO_ROOT = Path(__file__).resolve().parents[1]


def _write_yaml(path: Path, data: dict[str, Any]) -> Path:
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return path


def _host_dict(tmp_path: Path, *, runtime: str = "host") -> dict[str, Any]:
    return {
        "name": "dev-vm",
        "state_dir": str(tmp_path / "state"),
        "paperclip": {"port": 3100, "public_url": "http://127.0.0.1:3100"},
        "hermes": {
            "runtime": runtime,
            "executable": "hermes",
            "profiles": [
                {
                    "id": "lead",
                    "name": "Lead Engineer",
                    "role": "lead",
                    "port": 8642,
                    "model": {"provider": "openai-codex", "name": "gpt-5.4"},
                },
                {
                    "id": "reviewer",
                    "name": "Reviewer",
                    "role": "reviewer",
                    "port": 8643,
                    "model": {
                        "provider": "claude-subscription-directsdk-experimental",
                        "name": "claude-opus-4-6",
                    },
                },
            ],
        },
    }


def test_profile_git_identity_validation_and_host_unit_env(tmp_path: Path) -> None:
    raw = _host_dict(tmp_path, runtime="host")
    raw["hermes"]["profiles"][0]["git"] = {
        "name": "Lead Bot",
        "email": "lead-bot@example.com",
    }
    cfg = config.load(_write_yaml(tmp_path / "git.yml", raw))
    unit_dir = tmp_path / "units"
    render.render_all(cfg, systemd_dir=unit_dir, repo_root=REPO_ROOT)
    unit_text = (unit_dir / "campo-hermes-dev-vm-lead.service").read_text(
        encoding="utf-8"
    )
    assert "Environment=GIT_AUTHOR_NAME=Lead Bot" in unit_text
    assert "Environment=GIT_COMMITTER_NAME=Lead Bot" in unit_text
    assert "Environment=GIT_AUTHOR_EMAIL=lead-bot@example.com" in unit_text
    assert "Environment=GIT_COMMITTER_EMAIL=lead-bot@example.com" in unit_text

    bad = _host_dict(tmp_path, runtime="host")
    bad["hermes"]["profiles"][0]["git"] = {"name": "Lead Bot", "extra": "x"}
    with pytest.raises(ValueError, match="unknown keys"):
        config.load(_write_yaml(tmp_path / "bad-git.yml", bad))

    bad_nl = _host_dict(tmp_path, runtime="host")
    bad_nl["hermes"]["profiles"][0]["git"] = {
        "name": "Lead\nBot",
        "email": "lead@example.com",
    }
    with pytest.raises(ValueError, match="must be a single line"):
        config.load(_write_yaml(tmp_path / "bad-git-nl.yml", bad_nl))


def test_doctor_checks_profile_env_and_claude_oauth_token_without_leaking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret_value = "sk-ant-oat01-fixture-secret-value"  # noqa: S105 -- test fixture value
    lead_env = tmp_path / "lead.env"
    lead_env.write_text("OTHER=1\n", encoding="utf-8")
    os.chmod(lead_env, 0o644)

    claude_env = tmp_path / "claude.env"
    claude_env.write_text(f"CLAUDE_CODE_OAUTH_TOKEN={secret_value}\n", encoding="utf-8")
    os.chmod(claude_env, 0o600)

    raw = _host_dict(tmp_path, runtime="container")
    raw["hermes"]["profiles"][0]["env_file"] = str(lead_env)
    raw["hermes"]["profiles"][1]["env_file"] = str(claude_env)
    cfg = config.load(_write_yaml(tmp_path / "doc.yml", raw))

    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(cli, "_http_health", lambda _url: (True, "HTTP 200 (ok)"))
    monkeypatch.setattr(cli, "_tcp_open", lambda _host, _port: True)

    results = cli.run_doctor(cfg)
    by_comp = {r.component: r for r in results}
    assert by_comp["hermes:lead:env"].ok is False
    assert "insecure mode" in by_comp["hermes:lead:env"].detail
    assert by_comp["hermes:reviewer:env"].ok is True
    assert "CLAUDE_CODE_OAUTH_TOKEN" in by_comp["hermes:reviewer:env"].detail
    assert secret_value not in json.dumps([r.detail for r in results])

    # Missing token key fails without exposing file contents.
    claude_env.write_text("WRONG_KEY=1\n", encoding="utf-8")
    results_missing = {r.component: r for r in cli.run_doctor(cfg)}
    assert results_missing["hermes:reviewer:env"].ok is False
    assert (
        "CLAUDE_CODE_OAUTH_TOKEN missing"
        in results_missing["hermes:reviewer:env"].detail
    )


def test_profile_host_ids_never_emits_root_or_out_of_range(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    missing = tmp_path / "absent"
    monkeypatch.setattr(os, "getuid", lambda: 0)
    monkeypatch.setattr(os, "getgid", lambda: 0)
    assert render._profile_host_ids(missing) is None  # pylint: disable=protected-access
    monkeypatch.setattr(os, "getuid", lambda: 1000)
    monkeypatch.setattr(os, "getgid", lambda: 1000)
    assert render._profile_host_ids(missing) == (1000, 1000)  # pylint: disable=protected-access
    monkeypatch.setattr(os, "getuid", lambda: 70000)
    monkeypatch.setattr(os, "getgid", lambda: 1000)
    assert render._profile_host_ids(missing) is None  # pylint: disable=protected-access
