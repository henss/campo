"""Tests for multi-repository connected-host PR sync targets."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
import yaml

from control_plane.host import cli, config, delivery, delivery_targets, render

REPO_ROOT = Path(__file__).resolve().parents[1]


def _write_yaml(path: Path, data: dict[str, object]) -> Path:
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return path


def _base_host(tmp_path: Path) -> dict[str, object]:
    return {
        "name": "simien",
        "state_dir": str(tmp_path / "state"),
        "paperclip": {
            "port": 3100,
            "public_url": "https://paperclip.example.test",
            "company_id": "company-1",
        },
        "hermes": {
            "runtime": "host",
            "profiles": [
                {
                    "id": "lead",
                    "name": "Miriam",
                    "role": "lead",
                    "port": 8642,
                    "model": {"provider": "openai", "name": "gpt-test"},
                }
            ],
        },
        "git_provider": {"kind": "github"},
    }


def test_multi_target_auto_enables_delivery_without_single_repository(
    tmp_path: Path,
) -> None:
    raw = _base_host(tmp_path)
    raw["delivery"] = {
        "reviewer_pool": "reviewer",
        "lead": "lead-1",
        "targets": [
            {"project_id": "proj-a", "repository": "org/repo-a"},
            {
                "project_id": "proj-b",
                "repository": "org/repo-b",
                "reviewer_pool": "qa",
                "lead": "lead-2",
            },
        ],
    }
    cfg = config.load(_write_yaml(tmp_path / "host.yml", raw))

    assert cfg.delivery.enabled is True
    assert cfg.git_provider.repository == ""
    assert cfg.scorecard.enabled is False
    assert len(cfg.delivery.targets) == 2
    assert cfg.delivery.targets[0].lead == "lead-1"
    assert cfg.delivery.targets[1].reviewer_pool == "qa"
    assert cfg.delivery.targets[1].lead == "lead-2"

    plan = cli._plan_payload(cfg)
    assert plan["delivery"]["targets"] == ["org/repo-a", "org/repo-b"]

    rendered = render.render_all(
        cfg, systemd_dir=tmp_path / "systemd", repo_root=REPO_ROOT
    )
    targets_path = delivery.delivery_targets_path(cfg)
    assert targets_path.is_file()
    assert (targets_path.stat().st_mode & 0o777) == 0o600
    saved = json.loads(targets_path.read_text(encoding="utf-8"))
    assert [row["repository"] for row in saved] == ["org/repo-a", "org/repo-b"]

    unit = (tmp_path / "systemd" / rendered["delivery_units"][0]).read_text(
        encoding="utf-8"
    )
    assert "control_plane.host.delivery_targets" in unit
    assert "--targets-json" in unit
    assert str(targets_path) in unit


def test_single_target_in_list_keeps_direct_reconcile_unit(tmp_path: Path) -> None:
    raw = _base_host(tmp_path)
    raw["delivery"] = {
        "targets": [{"project_id": "proj-a", "repository": "org/repo-a"}],
    }
    cfg = config.load(_write_yaml(tmp_path / "host.yml", raw))

    unit = delivery.delivery_service_unit(cfg, REPO_ROOT)
    assert "control_plane.delivery.reconcile" in unit
    assert "--repository org/repo-a" in unit
    assert "--project-id proj-a" in unit
    assert "control_plane.host.delivery_targets" not in unit


@pytest.mark.parametrize(
    ("targets", "match"),
    [
        ([], "non-empty list"),
        ([{"project_id": "p", "repository": "bad"}], "owner/repo"),
        (
            [
                {"project_id": "p1", "repository": "org/r"},
                {"project_id": "p1", "repository": "org/r"},
            ],
            "duplicate delivery target",
        ),
        ([{"project_id": "p", "repository": "org/r", "extra": 1}], "unknown keys"),
    ],
)
def test_delivery_targets_validation_rejects_bad_entries(
    tmp_path: Path, targets: object, match: str
) -> None:
    raw = _base_host(tmp_path)
    raw["delivery"] = {"targets": targets}
    with pytest.raises(ValueError, match=match):
        config.load(_write_yaml(tmp_path / "host.yml", raw))


def test_delivery_enabled_requires_repository_when_targets_omitted(
    tmp_path: Path,
) -> None:
    raw = _base_host(tmp_path)
    raw["delivery"] = {"enabled": True, "project_id": "proj-a"}
    with pytest.raises(ValueError, match=r"git_provider\.repository is required"):
        config.load(_write_yaml(tmp_path / "host.yml", raw))


def test_scorecard_enabled_rejects_missing_single_repository(tmp_path: Path) -> None:
    raw = _base_host(tmp_path)
    raw["delivery"] = {
        "targets": [{"project_id": "proj-a", "repository": "org/repo-a"}],
    }
    raw["scorecard"] = {"enabled": True}
    with pytest.raises(ValueError, match=r"git_provider\.kind and repository"):
        config.load(_write_yaml(tmp_path / "host.yml", raw))


def test_run_targets_isolates_failures_and_returns_nonzero(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], *, check: bool) -> object:
        assert check is False
        calls.append(cmd)

        class _Proc:
            returncode = 2 if "org/broken" in cmd else 0

        return _Proc()

    monkeypatch.setattr(subprocess, "run", fake_run)
    opts = delivery_targets.RunOptions(
        git_provider="github",
        git_url="https://api.github.com",
        company_id="company-1",
        sla_hours=24.0,
    )
    code = delivery_targets.run_targets(
        (
            delivery_targets.DeliveryTarget("p1", "org/broken", "reviewer", "lead-1"),
            delivery_targets.DeliveryTarget("p2", "org/healthy", "qa", "lead-2"),
        ),
        opts,
    )
    assert code == 1
    assert len(calls) == 2
    assert "org/broken" in calls[0]
    assert "org/healthy" in calls[1]
    assert "org/broken" in capsys.readouterr().err
