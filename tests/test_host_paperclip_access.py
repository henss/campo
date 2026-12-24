"""Tests for connected-host Paperclip chat access, role presets, and guardrails."""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

import pytest
import yaml

from control_plane.host import cli, config, paperclip_tools, render

REPO_ROOT = Path(__file__).resolve().parents[1]


def _write_yaml(path: Path, data: dict[str, Any]) -> Path:
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return path


def _host_with_paperclip_chat(
    tmp_path: Path,
    *,
    runtime: str = "host",
    with_env_file: bool = True,
) -> dict[str, Any]:
    lead: dict[str, Any] = {
        "id": "lead",
        "name": "Lead Engineer",
        "role": "lead",
        "port": 8642,
        "model": {"provider": "openai-codex", "name": "gpt-5.4"},
        "paperclip": {
            "agent_id": "agent-lead-1",
            "mcp_enabled": True,
        },
        "zulip": {"email": "lead-bot@zulip.example.internal"},
    }
    reviewer: dict[str, Any] = {
        "id": "reviewer",
        "name": "Reviewer",
        "role": "reviewer",
        "port": 8643,
        "model": {"provider": "claude-subscription", "name": "claude-opus-4-6"},
        "paperclip": {
            "agent_id": "agent-rev-1",
            "mcp_enabled": True,
        },
        "zulip": {"email": "rev-bot@zulip.example.internal"},
    }
    observer: dict[str, Any] = {
        "id": "observer",
        "name": "Custom Observer",
        "role": "observer",
        "port": 8644,
        "model": {"provider": "openai-codex", "name": "gpt-5.4"},
        "paperclip": {"mcp_enabled": True},
    }
    if with_env_file:
        lead["env_file"] = "lead.env"
        reviewer["env_file"] = "reviewer.env"
        observer["env_file"] = "observer.env"
    return {
        "name": "dev-vm",
        "state_dir": str(tmp_path / "state"),
        "paperclip": {
            "port": 3100,
            "public_url": "http://127.0.0.1:3100",
            "company_id": "company-1",
            "project_id": "project-1",
        },
        "zulip": {
            "enabled": True,
            "url": "https://zulip.example.internal",
        },
        "hermes": {
            "runtime": runtime,
            "executable": "hermes",
            "profiles": [lead, reviewer, observer],
        },
    }


def test_presets_exclude_escape_hatches_and_scope_mutations() -> None:
    mutating_prefixes = (
        "paperclipCreate",
        "paperclipUpdate",
        "paperclipCheckout",
        "paperclipRelease",
        "paperclipAdd",
        "paperclipUpsert",
        "paperclipRestore",
        "paperclipControl",
        "paperclipSuggest",
        "paperclipAsk",
        "paperclipRequest",
        "paperclipApproval",
        "paperclipLink",
        "paperclipUnlink",
    )
    for preset_name, tools in paperclip_tools.PAPERCLIP_TOOL_PRESETS.items():
        assert "paperclipApiRequest" not in tools, preset_name
        assert "paperclipApprovalDecision" not in tools, preset_name

    readonly = paperclip_tools.PAPERCLIP_TOOL_PRESETS["readonly"]
    assert not any(tool.startswith(mutating_prefixes) for tool in readonly)

    assert "paperclipCreateIssue" in paperclip_tools.PAPERCLIP_TOOL_PRESETS["lead"]
    for role in ("engineer", "reviewer", "secretary", "readonly"):
        assert (
            "paperclipCreateIssue" not in paperclip_tools.PAPERCLIP_TOOL_PRESETS[role]
        )


def test_validation_rejects_inline_secrets_shells_and_mcp_collisions(
    tmp_path: Path,
) -> None:
    base = _host_with_paperclip_chat(tmp_path)

    bad_host_secret = _host_with_paperclip_chat(tmp_path)
    bad_host_secret["paperclip"]["api_key"] = "secret-token"
    with pytest.raises(ValueError, match=r"paperclip\.api_key"):
        config.load(_write_yaml(tmp_path / "bad_host.yml", bad_host_secret))

    bad_prof_secret = _host_with_paperclip_chat(tmp_path)
    bad_prof_secret["hermes"]["profiles"][0]["paperclip"]["api_key"] = "secret-token"
    with pytest.raises(ValueError, match="api_key is not allowed"):
        config.load(_write_yaml(tmp_path / "bad_prof.yml", bad_prof_secret))

    bad_shell = _host_with_paperclip_chat(tmp_path)
    bad_shell["hermes"]["profiles"][0]["paperclip"]["mcp_command"] = "/bin/bash"
    with pytest.raises(ValueError, match="shell"):
        config.load(_write_yaml(tmp_path / "bad_shell.yml", bad_shell))

    bad_preset = _host_with_paperclip_chat(tmp_path)
    bad_preset["hermes"]["profiles"][0]["paperclip"]["tool_preset"] = "admin"
    with pytest.raises(ValueError, match="tool_preset"):
        config.load(_write_yaml(tmp_path / "bad_preset.yml", bad_preset))

    collision = _host_with_paperclip_chat(tmp_path)
    collision["hermes"]["profiles"][0]["mcp_servers"] = {
        "paperclip": {"url": "http://127.0.0.1:3100/mcp"}
    }
    with pytest.raises(ValueError, match="conflicts"):
        config.load(_write_yaml(tmp_path / "collision.yml", collision))

    # Preserves valid host configs even with profile extra MCP servers cleanly.
    base["hermes"]["profiles"][0]["mcp_servers"] = {
        "priors": {"url": "https://mypriors.com/mcp", "tools": {"include": ["get_mix"]}}
    }
    loaded = config.load(_write_yaml(tmp_path / "ok.yml", base))
    assert loaded.paperclip.company_id == "company-1"
    assert loaded.paperclip.project_id == "project-1"


@pytest.mark.parametrize("runtime", ["host", "container"])
def test_render_wires_role_scoped_paperclip_mcp_and_env(
    tmp_path: Path, runtime: str
) -> None:
    raw = _host_with_paperclip_chat(tmp_path, runtime=runtime)
    raw["hermes"]["profiles"][0]["mcp_servers"] = {
        "priors": {"url": "https://mypriors.com/mcp", "tools": {"include": ["get_mix"]}}
    }
    cfg = config.load(_write_yaml(tmp_path / "host.yml", raw))
    rendered = render.render_all(
        cfg, systemd_dir=tmp_path / "systemd", repo_root=REPO_ROOT
    )

    state = Path(rendered["state_dir"])
    lead_cfg = yaml.safe_load((state / "hermes/lead/config.yaml").read_text("utf-8"))
    reviewer_cfg = yaml.safe_load(
        (state / "hermes/reviewer/config.yaml").read_text("utf-8")
    )
    observer_cfg = yaml.safe_load(
        (state / "hermes/observer/config.yaml").read_text("utf-8")
    )

    expected_url = (
        "http://127.0.0.1:3100"
        if runtime == "host"
        else "http://host.docker.internal:3100"
    )
    lead_pc = lead_cfg["mcp_servers"]["paperclip"]
    assert lead_pc["command"] == "paperclip-mcp-server"
    assert lead_pc["env"] == {
        "PAPERCLIP_API_URL": expected_url,
        "PAPERCLIP_API_KEY": "${PAPERCLIP_API_KEY}",
        "PAPERCLIP_COMPANY_ID": "company-1",
        "PAPERCLIP_PROJECT_ID": "project-1",
        "PAPERCLIP_AGENT_ID": "agent-lead-1",
    }
    assert lead_pc["tools"]["resources"] is False
    assert lead_pc["tools"]["prompts"] is False
    assert "paperclipCreateIssue" in lead_pc["tools"]["include"]
    assert "paperclipApiRequest" not in lead_pc["tools"]["include"]
    assert "priors" in lead_cfg["mcp_servers"]
    assert "plugins" not in lead_cfg

    rev_tools = reviewer_cfg["mcp_servers"]["paperclip"]["tools"]["include"]
    assert "paperclipAddApprovalComment" in rev_tools
    assert "paperclipCreateIssue" not in rev_tools

    # Unrecognized custom roles fail closed to readonly tools.
    obs_tools = observer_cfg["mcp_servers"]["paperclip"]["tools"]["include"]
    assert obs_tools == list(paperclip_tools.PAPERCLIP_TOOL_PRESETS["readonly"])

    if runtime == "host":
        unit = (tmp_path / "systemd/campo-hermes-dev-vm-lead.service").read_text(
            "utf-8"
        )
        assert "Environment=PAPERCLIP_COMPANY_ID=company-1" in unit
        assert "Environment=PAPERCLIP_AGENT_ID=agent-lead-1" in unit
        assert "PAPERCLIP_API_KEY=" not in unit
    else:
        compose = yaml.safe_load(Path(rendered["hermes_compose"]).read_text("utf-8"))
        lead_env = compose["services"]["hermes-lead"]["environment"]
        assert lead_env["PAPERCLIP_COMPANY_ID"] == "company-1"
        assert lead_env["PAPERCLIP_PROJECT_ID"] == "project-1"
        assert lead_env["PAPERCLIP_AGENT_ID"] == "agent-lead-1"
        assert "PAPERCLIP_API_KEY" not in lead_env

    soul = (state / "hermes/lead/SOUL.md").read_text("utf-8")
    assert "Brainstorming vs. action" in soul
    assert "Origin: Zulip" in soul
    assert "Reply-loop and authority" in soul
    assert "runId" in soul

    skill = (state / "skills/campo-paperclip/SKILL.md").read_text("utf-8")
    assert "Origin: Zulip" in skill
    assert "runId" in skill
    assert "X-Paperclip-Run-Id" in skill
    assert "HTTP 403" in skill


def test_doctor_and_plan_report_paperclip_mcp_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw = _host_with_paperclip_chat(tmp_path, runtime="host", with_env_file=True)
    # Use a single profile to keep doctor check assertions concise.
    raw["hermes"]["profiles"] = [raw["hermes"]["profiles"][0]]
    cfg = config.load(_write_yaml(tmp_path / "host.yml", raw))

    plan = cli._plan_payload(cfg)
    assert plan["paperclip"]["company_id"] == "company-1"
    assert plan["hermes"]["profiles"][0]["paperclip_mcp_preset"] == "lead"
    assert plan["hermes"]["profiles"][0]["paperclip_agent_id"] == "agent-lead-1"

    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/tool" if name else None)
    missing_env = cli._doctor_paperclip_profiles(cfg)
    assert [c.ok for c in missing_env] == [True, False]
    assert "PAPERCLIP_API_KEY" in missing_env[1].fix

    env_path = tmp_path / "lead.env"
    env_path.write_text("PAPERCLIP_API_KEY=secret-test-value\n", encoding="utf-8")
    env_path.chmod(0o644)
    insecure = cli._doctor_paperclip_profiles(cfg)
    assert [c.ok for c in insecure] == [True, False]
    assert "insecure mode" in insecure[1].detail
    assert "chmod 0600" in insecure[1].fix
    assert "secret-test-value" not in insecure[1].detail

    env_path.chmod(0o600)
    env_path.write_text(
        "# PAPERCLIP_API_KEY=commented\nPAPERCLIP_API_KEY=\n", encoding="utf-8"
    )
    empty_key = cli._doctor_paperclip_profiles(cfg)
    assert [c.ok for c in empty_key] == [True, False]
    assert "missing or empty" in empty_key[1].detail

    env_path.write_text(
        'export PAPERCLIP_API_KEY="secret-test-value"\n', encoding="utf-8"
    )
    present_env = cli._doctor_paperclip_profiles(cfg)
    assert [c.ok for c in present_env] == [True, True]
    assert "0600 with PAPERCLIP_API_KEY set" in present_env[1].detail
    assert "secret-test-value" not in present_env[1].detail

    # Without env_file, falls back to checking PAPERCLIP_API_KEY in process env.
    raw_no_env = _host_with_paperclip_chat(
        tmp_path, runtime="host", with_env_file=False
    )
    raw_no_env["hermes"]["profiles"] = [raw_no_env["hermes"]["profiles"][0]]
    cfg_no_env = config.load(_write_yaml(tmp_path / "host_no_env.yml", raw_no_env))
    monkeypatch.delenv("PAPERCLIP_API_KEY", raising=False)
    assert [c.ok for c in cli._doctor_paperclip_profiles(cfg_no_env)] == [True, False]
    monkeypatch.setenv("PAPERCLIP_API_KEY", "test-key")
    assert [c.ok for c in cli._doctor_paperclip_profiles(cfg_no_env)] == [True, True]


def test_mcp_enabled_defaults_true_and_supports_explicit_opt_out(
    tmp_path: Path,
) -> None:
    raw = _host_with_paperclip_chat(tmp_path)
    lead = raw["hermes"]["profiles"][0]
    lead["paperclip"] = {"agent_id": "agent-lead-1"}
    reviewer = raw["hermes"]["profiles"][1]
    reviewer["paperclip"] = {"agent_id": "agent-rev-1", "mcp_enabled": False}
    observer = raw["hermes"]["profiles"][2]
    observer["paperclip"] = {"mcp_enabled": False}
    observer["mcp_servers"] = {"paperclip": {"url": "http://127.0.0.1:3100/mcp"}}

    cfg = config.load(_write_yaml(tmp_path / "host.yml", raw))
    assert cfg.hermes.profiles[0].paperclip is not None
    assert cfg.hermes.profiles[0].paperclip.mcp_enabled is True
    assert cfg.hermes.profiles[1].paperclip is not None
    assert cfg.hermes.profiles[1].paperclip.mcp_enabled is False
    assert cfg.hermes.profiles[2].paperclip is not None
    assert cfg.hermes.profiles[2].paperclip.mcp_enabled is False

    rendered = render.render_all(
        cfg, systemd_dir=tmp_path / "systemd", repo_root=REPO_ROOT
    )
    state = Path(rendered["state_dir"])
    lead_cfg = yaml.safe_load((state / "hermes/lead/config.yaml").read_text("utf-8"))
    reviewer_cfg = yaml.safe_load(
        (state / "hermes/reviewer/config.yaml").read_text("utf-8")
    )
    observer_cfg = yaml.safe_load(
        (state / "hermes/observer/config.yaml").read_text("utf-8")
    )

    assert "paperclip" in lead_cfg["mcp_servers"]
    assert "mcp_servers" not in reviewer_cfg
    assert observer_cfg["mcp_servers"]["paperclip"] == {
        "url": "http://127.0.0.1:3100/mcp"
    }

    # Verify default dataclass value too.
    assert paperclip_tools.ProfilePaperclipConfig().mcp_enabled is True
