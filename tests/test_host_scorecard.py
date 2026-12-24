"""Tests for connected-host automated quality/cost scorecard timer and HTML view."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from control_plane.host import cli, config, render, scorecard

REPO_ROOT = Path(__file__).resolve().parents[1]


def _write_yaml(path: Path, data: dict[str, Any]) -> Path:
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return path


def _host_with_scorecard(tmp_path: Path) -> dict[str, Any]:
    token_file = tmp_path / "github.token"
    token_file.write_text("ghp_fixture\n", encoding="utf-8")
    token_file.chmod(0o600)
    return {
        "name": "team-vm",
        "state_dir": str(tmp_path / "state"),
        "paperclip": {
            "port": 3100,
            "public_url": "https://paperclip.example.com",
            "company_id": "co-1",
            "project_id": "proj-1",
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
                }
            ],
        },
        "zulip": {
            "enabled": True,
            "url": "https://chat.example.com",
        },
        "git_provider": {
            "kind": "github",
            "repository": "acme/service",
            "token_file": str(token_file),
        },
    }


def test_scorecard_auto_enables_and_respects_opt_out(tmp_path: Path) -> None:
    cfg = config.load(
        _write_yaml(tmp_path / "host.yml", _host_with_scorecard(tmp_path))
    )
    assert cfg.scorecard.enabled is True
    assert cfg.scorecard.company_id == "co-1"
    assert cfg.scorecard.interval_minutes == 15

    opt_out = _host_with_scorecard(tmp_path)
    opt_out["scorecard"] = {"enabled": False}
    cfg_off = config.load(_write_yaml(tmp_path / "off.yml", opt_out))
    assert cfg_off.scorecard.enabled is False

    bad = _host_with_scorecard(tmp_path)
    bad["scorecard"] = {"interval_minutes": 1}
    with pytest.raises(ValueError, match="interval_minutes"):
        config.load(_write_yaml(tmp_path / "bad.yml", bad))


def test_render_writes_scorecard_timer_and_web_assets(tmp_path: Path) -> None:
    cfg = config.load(
        _write_yaml(tmp_path / "host.yml", _host_with_scorecard(tmp_path))
    )
    unit_dir = tmp_path / "units"
    rendered = render.render_all(cfg, systemd_dir=unit_dir, repo_root=REPO_ROOT)

    assert rendered["scorecard_units"] == [
        "campo-scorecard-team-vm.service",
        "campo-scorecard-team-vm.timer",
    ]
    web_dir = Path(rendered["web_dir"])
    assert (web_dir / "index.html").is_file()
    assert (web_dir / "scorecard.html").is_file()
    assert (web_dir / "scorecard.json").is_file()
    assert (web_dir / "scorecard.txt").is_file()

    landing = (web_dir / "index.html").read_text(encoding="utf-8")
    assert "https://paperclip.example.com" in landing
    assert "https://chat.example.com" in landing
    assert 'href="/scorecard"' in landing
    assert 'href="/scorecard.json"' in landing

    svc = (unit_dir / "campo-scorecard-team-vm.service").read_text(encoding="utf-8")
    assert "control_plane.host.scorecard" in svc
    assert "--company-id co-1" in svc
    assert f"--git-token-file {tmp_path / 'github.token'}" in svc

    tmr = (unit_dir / "campo-scorecard-team-vm.timer").read_text(encoding="utf-8")
    assert "OnUnitActiveSec=15min" in tmr
    assert "Unit=campo-scorecard-team-vm.service" in tmr


def test_render_scorecard_html_escapes_untrusted_text(tmp_path: Path) -> None:
    data: dict[str, Any] = {
        "schema": "campo-scorecard/1",
        "as_of": "2026-12-24T12:00:00+00:00",
        "by_identity": [
            {
                "name": "<script>alert(1)</script>",
                "delivered": 2,
                "accepted": 1,
                "wilson_95": [0.1, 0.9],
                "review_rounds": {"tasks_measured": 2, "mean": 1.5, "median": 1.5},
                "runs_total": 3,
                "failure_or_timeout_rate": 0.0,
                "tokens": None,
                "marginal_cost_usd": "1.25",
                "cost_per_accepted_usd": "1.25",
            }
        ],
        "by_model": [],
    }
    scorecard.write_scorecard_outputs(
        tmp_path,
        data,
        host_name="team-<vm>",
        paperclip_url="javascript:alert(1)",
    )
    html_text = (tmp_path / "scorecard.html").read_text(encoding="utf-8")
    assert "<script>" not in html_text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html_text
    assert "team-&lt;vm&gt;" in html_text
    assert "javascript:" not in html_text
    assert json.loads((tmp_path / "scorecard.json").read_text(encoding="utf-8")) == data


def test_apply_live_and_doctor_include_scorecard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = config.load(
        _write_yaml(tmp_path / "host.yml", _host_with_scorecard(tmp_path))
    )
    rendered = render.render_all(
        cfg, systemd_dir=tmp_path / "units", repo_root=REPO_ROOT
    )
    calls: list[list[str]] = []
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(
        subprocess, "run", lambda cmd, check=False: calls.append(list(cmd))
    )
    cli._apply_live(cfg, rendered)  # pylint: disable=protected-access
    assert [
        "/usr/bin/systemctl",
        "--user",
        "enable",
        "--now",
        "campo-scorecard-team-vm.timer",
    ] in calls

    monkeypatch.setattr(cli, "_http_health", lambda _url: (True, "HTTP 200"))
    monkeypatch.setattr(cli, "_tcp_open", lambda _host, _port: True)
    results = {r.component: r for r in cli.run_doctor(cfg)}
    assert results["scorecard"].ok is True
