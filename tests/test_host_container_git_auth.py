"""Tests for container-mode read-only GitHub token mounts and wrapper scripts."""

from __future__ import annotations

import shutil
import stat
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from control_plane.host import cli, config, git_auth, render

REPO_ROOT = Path(__file__).resolve().parents[1]


def _write_yaml(path: Path, data: dict[str, Any]) -> Path:
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return path


def _host_with_github(tmp_path: Path, *, mode: int = 0o600) -> dict[str, Any]:
    token_file = tmp_path / "github.token"
    token_file.write_text("ghp_fixture_secret_must_stay_out\n", encoding="utf-8")
    token_file.chmod(mode)
    return {
        "name": "cloud-vm",
        "state_dir": str(tmp_path / "state"),
        "paperclip": {"port": 3100, "public_url": "http://127.0.0.1:3100"},
        "hermes": {
            "runtime": "container",
            "profiles": [
                {
                    "id": "engineer",
                    "name": "Engineer",
                    "role": "engineer",
                    "port": 8642,
                    "model": {"provider": "openai-codex", "name": "gpt-5.4"},
                },
                {
                    "id": "designer",
                    "name": "Designer",
                    "role": "designer",
                    "port": 8643,
                    "model": {"provider": "openai-codex", "name": "gpt-5.4"},
                    "git_access": False,
                },
            ],
        },
        "git_provider": {
            "kind": "github",
            "repository": "acme/private-repo",
            "token_file": str(token_file),
        },
    }


def test_render_mounts_github_token_ro_and_respects_git_access_opt_out(
    tmp_path: Path,
) -> None:
    cfg = config.load(_write_yaml(tmp_path / "host.yml", _host_with_github(tmp_path)))
    rendered = render.render_all(cfg, repo_root=REPO_ROOT)
    compose = yaml.safe_load(
        Path(rendered["hermes_compose"]).read_text(encoding="utf-8")
    )

    eng = compose["services"]["hermes-engineer"]
    token_mount = (
        f"{tmp_path / 'github.token'}:{git_auth.CONTAINER_GITHUB_TOKEN_PATH}:ro"
    )
    bin_mount = f"{git_auth.git_auth_bin_dir(cfg.state_dir)}:{git_auth.CONTAINER_GIT_AUTH_BIN}:ro"
    assert token_mount in eng["volumes"]
    assert bin_mount in eng["volumes"]
    assert eng["environment"]["GIT_ASKPASS"] == (
        f"{git_auth.CONTAINER_GIT_AUTH_BIN}/campo-git-askpass"
    )
    assert eng["environment"]["GIT_TERMINAL_PROMPT"] == "0"
    assert eng["environment"]["PATH"].startswith(git_auth.CONTAINER_GIT_AUTH_BIN)
    assert "GITHUB_TOKEN" not in eng["environment"]
    assert "GH_TOKEN" not in eng["environment"]
    assert "ghp_fixture_secret_must_stay_out" not in str(eng)

    # Non-coding roles can opt out explicitly.
    des = compose["services"]["hermes-designer"]
    assert token_mount not in des["volumes"]
    assert "GIT_ASKPASS" not in des["environment"]


def test_generated_scripts_are_executable_and_pass_shellcheck(tmp_path: Path) -> None:
    bin_dir = git_auth.write_container_git_auth_scripts(tmp_path / "state")
    for name in ("campo-git-askpass", "gh"):
        script = bin_dir / name
        assert script.is_file()
        assert stat.S_IMODE(script.stat().st_mode) == 0o755
        if shutil.which("shellcheck"):
            subprocess.run(  # noqa: S603 -- fixed shellcheck binary
                ["shellcheck", str(script)],  # noqa: S607 -- PATH lookup
                check=True,
                capture_output=True,
                text=True,
            )

    proc = subprocess.run(  # noqa: S603 -- generated askpass script
        [str(bin_dir / "campo-git-askpass"), "Username for 'https://github.com':"],
        check=True,
        capture_output=True,
        text=True,
    )
    assert proc.stdout.strip() == "x-access-token"


def test_doctor_checks_0600_mode_on_container_github_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(cli, "_http_health", lambda _url: (True, "HTTP 200"))
    monkeypatch.setattr(cli, "_tcp_open", lambda _host, _port: True)

    cfg_bad = config.load(
        _write_yaml(tmp_path / "bad.yml", _host_with_github(tmp_path, mode=0o644))
    )
    res_bad = {r.component: r for r in cli.run_doctor(cfg_bad)}
    assert res_bad["git_provider:github:mode"].ok is False

    cfg_ok = config.load(
        _write_yaml(tmp_path / "ok.yml", _host_with_github(tmp_path, mode=0o600))
    )
    res_ok = {r.component: r for r in cli.run_doctor(cfg_ok)}
    assert res_ok["git_provider:github:mode"].ok is True
