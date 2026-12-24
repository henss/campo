"""Tests for container-mode dynamic hiring slots, HAProxy Host rewrite, and policy."""

from __future__ import annotations

import json
import shutil
import stat
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from control_plane.host import cli, config, hiring, internal_tls, render

REPO_ROOT = Path(__file__).resolve().parents[1]


def _write_yaml(path: Path, data: dict[str, Any]) -> Path:
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return path


def _container_host(
    tmp_path: Path, *, hiring_cfg: dict[str, Any] | None = None
) -> dict[str, Any]:
    raw: dict[str, Any] = {
        "name": "cloud-vm",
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
    }
    if hiring_cfg is not None:
        raw["hiring"] = hiring_cfg
    return raw


def test_hiring_defaults_two_slots_and_checks_collisions(tmp_path: Path) -> None:
    cfg = config.load(_write_yaml(tmp_path / "host.yml", _container_host(tmp_path)))
    assert cfg.hiring.enabled is True
    assert cfg.hiring.slots == 2

    off = config.load(
        _write_yaml(
            tmp_path / "off.yml",
            _container_host(tmp_path, hiring_cfg={"enabled": False}),
        )
    )
    assert off.hiring.enabled is False

    collide = _container_host(tmp_path, hiring_cfg={"base_gateway_port": 8642})
    with pytest.raises(ValueError, match="collide"):
        config.load(_write_yaml(tmp_path / "collide.yml", collide))

    host_mode = _container_host(tmp_path, hiring_cfg={"enabled": True})
    host_mode["hermes"]["runtime"] = "host"
    with pytest.raises(ValueError, match="runtime: 'container'"):
        config.load(_write_yaml(tmp_path / "host-mode.yml", host_mode))


def test_render_wires_slots_haproxy_host_rewrite_tls_and_least_privilege(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    model_env = tmp_path / "model.env"
    model_env.write_text("CLAUDE_CODE_OAUTH_TOKEN=tok\n", encoding="utf-8")
    model_env.chmod(0o600)
    raw = _container_host(tmp_path, hiring_cfg={"model_env_file": str(model_env)})
    cfg = config.load(_write_yaml(tmp_path / "host.yml", raw))
    rendered = render.render_all(cfg, repo_root=REPO_ROOT)

    hire_compose = yaml.safe_load(
        Path(rendered["hire_compose"]).read_text(encoding="utf-8")
    )
    slot1 = hire_compose["services"]["hire-slot-1"]
    assert slot1["environment"]["HERMES_UID"] == "1011"
    assert "PAPERCLIP_API_KEY" not in slot1["environment"]
    assert "GITHUB_TOKEN" not in slot1["environment"]
    assert "github.token" not in str(slot1)
    assert slot1["volumes"][0]["volume"]["subpath"] == "active"

    routes_cfg = (hiring.hire_dir(cfg.state_dir) / "hire-slot-1-routes.cfg").read_text(
        encoding="utf-8"
    )
    assert "http-request set-header Host 127.0.0.1:9119" in routes_cfg

    shared_routes = (
        REPO_ROOT / "components/agent-runtime/hermes/hire/routes.cfg"
    ).read_text(encoding="utf-8")
    assert "http-request set-header Host 127.0.0.1:9119" in shared_routes

    tok1 = hiring.hire_dir(cfg.state_dir) / "hire-slot-1-admin.token"
    assert stat.S_IMODE(tok1.stat().st_mode) == 0o600

    policy = json.loads(Path(rendered["hire_policy"]).read_text(encoding="utf-8"))
    assert policy["allowReportingLineHires"] is True
    assert policy["gatewayHost"] == "https://hermes-tls-proxy"
    assert len(policy["slots"]) == 2
    assert policy["slots"][0]["adminUrl"] == "https://hermes-tls-proxy:9150"
    assert policy["slots"][1]["adminUrl"] == "https://hermes-tls-proxy:9151"

    pc_compose = yaml.safe_load(
        Path(rendered["paperclip_compose"]).read_text(encoding="utf-8")
    )
    assert (
        pc_compose["services"]["server"]["environment"][
            "PAPERCLIP_HERMES_PROFILE_POLICY_FILE"
        ]
        == hiring.POLICY_MOUNT_PATH
    )

    nginx_conf = (
        internal_tls.internal_tls_dir(cfg.state_dir) / "nginx.conf"
    ).read_text(encoding="utf-8")
    assert "proxy_pass http://hire-slot-1-routes:8650;" in nginx_conf
    assert "proxy_pass http://hire-slot-1-routes:9150;" in nginx_conf
    assert "proxy_pass http://hire-slot-2-routes:9151;" in nginx_conf

    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(cli, "_http_health", lambda _url: (True, "HTTP 200"))
    monkeypatch.setattr(cli, "_tcp_open", lambda _host, _port: True)
    results = {r.component: r for r in cli.run_doctor(cfg)}
    assert results["hiring:policy"].ok is True
    assert results["hiring:slot-1"].ok is True
    assert results["hiring:slot-2"].ok is True
    assert results["hiring:model_env"].ok is True

    calls: list[list[str]] = []
    monkeypatch.setattr(
        subprocess, "run", lambda cmd, check=False: calls.append(list(cmd))
    )
    cli._apply_live(cfg, rendered)  # pylint: disable=protected-access
    assert [
        "/usr/bin/docker",
        "compose",
        "-f",
        rendered["hire_compose"],
        "up",
        "-d",
        "--wait",
    ] in calls
