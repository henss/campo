"""Tests for connected Linux host deployment (`control_plane.host`)."""

import json
import os
import shutil
import stat
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from control_plane.host import cli, config, render
from tests.host_mem_limit import patch_mem_limit

REPO_ROOT = Path(__file__).resolve().parents[1]


def _write_yaml(path: Path, data: dict[str, Any]) -> Path:
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return path


def _sample_host_dict(tmp_path: Path, *, runtime: str = "host") -> dict[str, Any]:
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
                    "model": {
                        "provider": "openai-codex",
                        "name": "gpt-5.4",
                        "reasoning_effort": "high",
                    },
                    "instructions": "Coordinate tasks and review pull requests.",
                    "env_file": "lead.env",
                },
                {
                    "id": "reviewer",
                    "name": "Reviewer",
                    "role": "reviewer",
                    "port": 8643,
                    "model": {
                        "provider": "claude-subscription",
                        "name": "claude-opus-4-6",
                    },
                },
            ],
        },
        "zulip": {
            "enabled": True,
            "ingress": "hermes",
            "url": "https://zulip.internal.example/",
        },
        "git_provider": {
            "kind": "github",
            "repository": "acme/platform",
            "token_env": "GITHUB_TOKEN",
        },
    }


def test_load_valid_host_config_resolves_paths(tmp_path: Path) -> None:
    cfg_path = _write_yaml(tmp_path / "host.yml", _sample_host_dict(tmp_path))
    loaded = config.load(cfg_path)
    assert loaded.name == "dev-vm"
    assert loaded.hermes.runtime == "host"
    assert loaded.hermes.listen_host == "127.0.0.1"
    assert len(loaded.hermes.profiles) == 2
    assert loaded.hermes.profiles[0].env_file == (tmp_path / "lead.env").resolve()
    assert loaded.zulip.enabled is True
    assert loaded.zulip.url == "https://zulip.internal.example"
    assert loaded.git_provider.kind == "github"
    assert loaded.git_provider.url == "https://api.github.com"


@pytest.mark.parametrize(
    ("mutator", "match"),
    [
        (lambda d: d.update(extra_key=1), "unknown keys"),
        (lambda d: d.update(name="Bad Name"), "name must match"),
        (
            lambda d: d["hermes"].update(runtime="vm"),
            "hermes.runtime must be one of",
        ),
        (
            lambda d: d["hermes"]["profiles"][1].update(id="lead"),
            "duplicate hermes profile id",
        ),
        (
            lambda d: d["hermes"]["profiles"][1].update(port=8642),
            "duplicate hermes profile port",
        ),
        (
            lambda d: d["hermes"]["profiles"][0].update(port=3100),
            "cannot collide with paperclip.port",
        ),
        (
            lambda d: d["paperclip"].update(port=True),
            "paperclip.port must be an integer",
        ),
        (
            lambda d: d["paperclip"].update(port=80),
            "paperclip.port must be an integer",
        ),
        (
            lambda d: d["paperclip"].update(public_url="ftp://example.com"),
            "paperclip.public_url must start with",
        ),
        (
            lambda d: d["hermes"].update(listen_host="127.0.0.1 --bad"),
            "hermes.listen_host must not contain whitespace",
        ),
        (
            lambda d: d["hermes"].update(executable="hermes\nExecStartPost=/bin/id"),
            "must be a single line",
        ),
        (
            lambda d: d["zulip"].update(url="zulip.internal"),
            "zulip.url must start with",
        ),
        (
            lambda d: d["git_provider"].update(repository="missing-slash"),
            "owner/repo format",
        ),
    ],
)
def test_load_rejects_invalid_configs(tmp_path: Path, mutator: Any, match: str) -> None:
    raw = _sample_host_dict(tmp_path)
    mutator(raw)
    cfg_path = _write_yaml(tmp_path / "bad.yml", raw)
    with pytest.raises(ValueError, match=match):
        config.load(cfg_path)


def test_render_host_mode_writes_units_and_preserves_secrets(tmp_path: Path) -> None:
    cfg = config.load(_write_yaml(tmp_path / "host.yml", _sample_host_dict(tmp_path)))
    unit_dir = tmp_path / "systemd-user"
    first = render.render_all(cfg, systemd_dir=unit_dir, repo_root=REPO_ROOT)

    assert first["hermes_runtime"] == "host"
    assert first["hermes_compose"] is None
    assert first["systemd_units"] == [
        "campo-hermes-dev-vm-lead.service",
        "campo-hermes-dev-vm-reviewer.service",
    ]

    state_mode = stat.S_IMODE(os.stat(cfg.state_dir).st_mode)
    assert state_mode == 0o700

    pc_env = cfg.state_dir / "paperclip" / ".env"
    assert stat.S_IMODE(os.stat(pc_env).st_mode) == 0o600
    pc_env_first = pc_env.read_text(encoding="utf-8")
    assert "BETTER_AUTH_SECRET=" in pc_env_first
    assert "PAPERCLIP_DB_PASSWORD=" in pc_env_first
    assert "PAPERCLIP_DATABASE_URL=postgresql://paperclip:" in pc_env_first

    pc_compose = yaml.safe_load(
        (cfg.state_dir / "paperclip" / "compose.yaml").read_text(encoding="utf-8")
    )
    server = pc_compose["services"]["server"]
    assert "ghcr.io/henss/campo/paperclip-reporting-line@sha256:" in server["image"]
    assert "host.docker.internal:host-gateway" in server["extra_hosts"]
    assert "paperclip:/paperclip" in server["volumes"]

    lead_dir = cfg.state_dir / "hermes" / "lead"
    assert stat.S_IMODE(os.stat(lead_dir).st_mode) == 0o700
    lead_env = lead_dir / "gateway.env"
    assert stat.S_IMODE(os.stat(lead_env).st_mode) == 0o600
    lead_env_first = lead_env.read_text(encoding="utf-8")
    assert lead_env_first.startswith("API_SERVER_KEY=")

    lead_cfg = yaml.safe_load((lead_dir / "config.yaml").read_text(encoding="utf-8"))
    assert lead_cfg["model"]["provider"] == "openai-codex"
    assert lead_cfg["gateway"]["standalone"] is True
    assert (lead_dir / "SOUL.md").read_text(encoding="utf-8").startswith("Coordinate")

    unit_text = (unit_dir / "campo-hermes-dev-vm-lead.service").read_text(
        encoding="utf-8"
    )
    assert "ExecStart=/usr/bin/env hermes gateway run" in unit_text
    assert f"Environment=HERMES_HOME={lead_dir}" in unit_text
    assert "Environment=API_SERVER_HOST=127.0.0.1" in unit_text
    assert "Environment=API_SERVER_PORT=8642" in unit_text
    assert "Environment=ZULIP_SITE=https://zulip.internal.example" in unit_text
    assert f"EnvironmentFile=-{(tmp_path / 'lead.env').resolve()}" in unit_text

    # Re-applying must never rotate or clobber existing 0600 secrets.
    render.render_all(cfg, systemd_dir=unit_dir, repo_root=REPO_ROOT)
    assert pc_env.read_text(encoding="utf-8") == pc_env_first
    assert lead_env.read_text(encoding="utf-8") == lead_env_first


def test_render_container_mode_writes_hermes_compose(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw = _sample_host_dict(tmp_path, runtime="container")
    raw["hermes"]["executable"] = "/opt/hermes/bin/hermes"
    raw["hermes"]["profiles"][0]["git"] = {
        "name": "Lead Bot",
        "email": "lead-bot@example.com",
    }
    raw["zulip"] = {"enabled": False}
    cfg = config.load(_write_yaml(tmp_path / "container.yml", raw))
    # Two standing profiles, no hiring slots: the limit is derived from
    # host RAM for exactly those two containers, not a fixed 1536m.
    counts = patch_mem_limit(monkeypatch)
    rendered = render.render_all(cfg, repo_root=REPO_ROOT)
    assert counts == [2]

    assert rendered["hermes_runtime"] == "container"
    assert rendered["systemd_units"] == []
    assert rendered["hermes_compose"] is not None

    pc_compose = yaml.safe_load(
        Path(rendered["paperclip_compose"]).read_text(encoding="utf-8")
    )
    assert pc_compose["services"]["db"]["networks"] == ["default"]
    assert (
        pc_compose["services"]["server"]["environment"]["PAPERCLIP_ALLOWED_HOSTNAMES"]
        == "paperclip"
    )
    assert pc_compose["services"]["server"]["networks"] == {
        "default": {},
        "campo_host": {"aliases": ["paperclip"]},
    }
    assert pc_compose["networks"] == {
        "default": {},
        "campo_host": {"name": "campo-host-dev-vm"},
    }

    h_compose = yaml.safe_load(
        Path(rendered["hermes_compose"]).read_text(encoding="utf-8")
    )
    assert h_compose["networks"] == {
        "campo_host": {"name": "campo-host-dev-vm", "external": True}
    }
    lead_svc = h_compose["services"]["hermes-lead"]
    assert "ghcr.io/henss/campo/hermes-managed@sha256:" in lead_svc["image"]
    assert lead_svc["command"] == ["gateway", "run"]
    assert lead_svc["ports"] == ["127.0.0.1:8642:8642"]
    assert lead_svc["networks"] == ["campo_host"]
    assert lead_svc["mem_limit"] == "3072m"
    assert lead_svc["pids_limit"] == 512
    assert lead_svc["security_opt"] == ["no-new-privileges:true"]
    assert lead_svc["environment"]["PAPERCLIP_API_URL"] == "http://paperclip:3100"
    assert lead_svc["environment"]["GIT_AUTHOR_NAME"] == "Lead Bot"
    assert lead_svc["environment"]["GIT_COMMITTER_NAME"] == "Lead Bot"
    assert lead_svc["environment"]["GIT_AUTHOR_EMAIL"] == "lead-bot@example.com"
    assert lead_svc["environment"]["GIT_COMMITTER_EMAIL"] == "lead-bot@example.com"
    lead_stat = (cfg.state_dir / "hermes" / "lead").stat()
    assert lead_svc["environment"]["HERMES_UID"] == str(lead_stat.st_uid)
    assert lead_svc["environment"]["HERMES_GID"] == str(lead_stat.st_gid)
    assert lead_svc["environment"]["API_SERVER_HOST"] == "0.0.0.0"  # noqa: S104 -- container-internal bind
    assert "ZULIP_SITE" not in lead_svc["environment"]
    assert "healthcheck" in lead_svc
    assert lead_svc["healthcheck"]["test"][0:2] == ["CMD", "curl"]
    assert lead_svc["healthcheck"]["start_interval"] == "5s"
    assert int(lead_svc["healthcheck"]["interval"].removesuffix("s")) >= 30

    plan = cli._plan_payload(cfg)  # pylint: disable=protected-access
    assert plan["hermes"]["network"] == "campo-host-dev-vm"


def test_render_absolute_hermes_executable_skips_env_wrapper(tmp_path: Path) -> None:
    raw = _sample_host_dict(tmp_path, runtime="host")
    raw["hermes"]["executable"] = "/usr/local/bin/hermes"
    cfg = config.load(_write_yaml(tmp_path / "abs.yml", raw))
    unit_dir = tmp_path / "units"
    render.render_all(cfg, systemd_dir=unit_dir, repo_root=REPO_ROOT)
    unit = (unit_dir / "campo-hermes-dev-vm-lead.service").read_text(encoding="utf-8")
    assert "ExecStart=/usr/local/bin/hermes gateway run" in unit


def test_doctor_reports_status_without_leaking_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixture_token = "ghp_fixture_value_must_not_appear"  # noqa: S105 -- test fixture value
    token_file = tmp_path / "gh.token"
    token_file.write_text(fixture_token + "\n", encoding="utf-8")
    raw = _sample_host_dict(tmp_path)
    raw["git_provider"] = {
        "kind": "github",
        "repository": "acme/platform",
        "token_file": str(token_file),
    }
    cfg = config.load(_write_yaml(tmp_path / "host.yml", raw))

    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(cli, "_http_health", lambda _url: (True, "HTTP 200 (ok)"))
    monkeypatch.setattr(
        cli, "zulip_server_health", lambda _url, timeout=3.0: (True, "HTTP 200 (ok)")
    )
    monkeypatch.setattr(cli, "_tcp_open", lambda _host, port: port == 8642)

    results = cli.run_doctor(cfg)
    by_comp = {r.component: r for r in results}
    assert by_comp["host"].ok is True
    assert by_comp["hermes"].ok is True
    assert by_comp["paperclip"].ok is True
    assert by_comp["hermes:lead"].ok is True
    assert by_comp["hermes:reviewer"].ok is False
    assert by_comp["zulip"].ok is True
    assert by_comp["git_provider:github"].ok is True
    serialized = json.dumps([r.detail for r in results])
    assert fixture_token not in serialized


def test_cli_plan_and_apply_render_only_via_campo_launcher(tmp_path: Path) -> None:
    cfg_path = _write_yaml(tmp_path / "host.yml", _sample_host_dict(tmp_path))
    xdg_dir = tmp_path / "xdg"
    env = {**os.environ, "XDG_CONFIG_HOME": str(xdg_dir)}

    plan = subprocess.run(  # noqa: S603 -- repo launcher smoke test
        [str(REPO_ROOT / "campo"), "host", "plan", "--format", "json", str(cfg_path)],
        check=True,
        capture_output=True,
        text=True,
        env=env,
    )
    plan_data = json.loads(plan.stdout)
    assert plan_data["name"] == "dev-vm"
    assert plan_data["hermes"]["runtime"] == "host"
    assert len(plan_data["hermes"]["profiles"]) == 2

    plan_text = subprocess.run(  # noqa: S603 -- repo launcher smoke test
        [str(REPO_ROOT / "campo"), "host", "plan", str(cfg_path)],
        check=True,
        capture_output=True,
        text=True,
        env=env,
    )
    assert "Host: dev-vm" in plan_text.stdout
    assert "Hermes: runtime=host" in plan_text.stdout

    applied = subprocess.run(  # noqa: S603 -- repo launcher smoke test
        [
            str(REPO_ROOT / "campo"),
            "host",
            "apply",
            "--render-only",
            str(cfg_path),
        ],
        check=True,
        capture_output=True,
        text=True,
        env=env,
    )
    applied_data = json.loads(applied.stdout)
    assert Path(applied_data["paperclip_compose"]).is_file()
    assert (xdg_dir / "systemd" / "user" / "campo-hermes-dev-vm-lead.service").is_file()


def test_apply_live_invokes_compose_and_systemd_for_host_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = config.load(_write_yaml(tmp_path / "host.yml", _sample_host_dict(tmp_path)))
    rendered = render.render_all(
        cfg, systemd_dir=tmp_path / "units", repo_root=REPO_ROOT
    )
    calls: list[list[str]] = []

    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(cli, "_systemd_user_linger", lambda: (True, "Linger=yes"))
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, check=False: calls.append(list(cmd)),
    )

    cli._apply_live(cfg, rendered)  # pylint: disable=protected-access
    assert calls == [
        [
            "/usr/bin/docker",
            "compose",
            "-f",
            rendered["paperclip_compose"],
            "up",
            "-d",
            "--wait",
        ],
        ["/usr/bin/systemctl", "--user", "daemon-reload"],
        [
            "/usr/bin/systemctl",
            "--user",
            "enable",
            "--now",
            "campo-hermes-dev-vm-lead.service",
        ],
        [
            "/usr/bin/systemctl",
            "--user",
            "enable",
            "--now",
            "campo-hermes-dev-vm-reviewer.service",
        ],
    ]


def test_apply_live_invokes_hermes_compose_for_container_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw = _sample_host_dict(tmp_path, runtime="container")
    raw["hiring"] = {"enabled": True}
    cfg = config.load(_write_yaml(tmp_path / "container.yml", raw))
    # Two standing profiles plus two hiring slots share one calculation.
    counts = patch_mem_limit(monkeypatch)
    rendered = render.render_all(cfg, repo_root=REPO_ROOT)
    assert counts == [4]
    calls: list[list[str]] = []

    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(cli, "_systemd_user_linger", lambda: (True, "Linger=yes"))
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, check=False: calls.append(list(cmd)),
    )

    cli._apply_live(cfg, rendered)  # pylint: disable=protected-access
    assert calls == [
        [
            "/usr/bin/docker",
            "compose",
            "-f",
            rendered["paperclip_compose"],
            "up",
            "-d",
            "--wait",
        ],
        [
            "/usr/bin/docker",
            "compose",
            "-f",
            rendered["hermes_compose"],
            "up",
            "-d",
            "--wait",
        ],
        [
            "/usr/bin/docker",
            "compose",
            "-f",
            rendered["hire_compose"],
            "up",
            "-d",
            "--wait",
        ],
        [
            "/usr/bin/docker",
            "compose",
            "-f",
            rendered["tls_compose"],
            "up",
            "-d",
            "--wait",
        ],
    ]

    monkeypatch.setattr(shutil, "which", lambda _name: None)
    with pytest.raises(RuntimeError, match="not found on PATH"):
        cli._apply_live(cfg, rendered)  # pylint: disable=protected-access


def test_host_config_rejects_duplicate_keys_invalid_effort_and_uses_xdg_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dup_yaml = tmp_path / "dup.yml"
    dup_yaml.write_text(
        "name: dev-vm\nname: other-vm\nhermes:\n  profiles: []\n", encoding="utf-8"
    )
    with pytest.raises(ValueError, match="duplicate"):
        config.load(dup_yaml)

    bad_effort = _sample_host_dict(tmp_path)
    bad_effort["hermes"]["profiles"][0]["model"]["reasoning_effort"] = "turbo"
    with pytest.raises(ValueError, match="reasoning_effort must be one of"):
        config.load(_write_yaml(tmp_path / "effort.yml", bad_effort))

    no_state = _sample_host_dict(tmp_path)
    del no_state["state_dir"]
    xdg_state = tmp_path / "xdg-state"
    monkeypatch.setenv("XDG_STATE_HOME", str(xdg_state))
    loaded = config.load(_write_yaml(tmp_path / "xdg.yml", no_state))
    assert loaded.state_dir == xdg_state / "campo" / "hosts" / "dev-vm"
