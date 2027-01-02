"""Hiring inheritance validation and doctor memory checks for host resources."""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

import pytest
import yaml

from control_plane.host import browser, cli, config
from control_plane.host import container_resources as resources


def _host(
    tmp_path: Path,
    *,
    hermes_extra: dict[str, Any] | None = None,
    profile_extra: dict[str, Any] | None = None,
    hiring_cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    raw: dict[str, Any] = {
        "name": "cloud-vm",
        "state_dir": str(tmp_path / "state"),
        "paperclip": {"port": 3100, "public_url": "https://paperclip.example.com"},
        "hermes": {
            "runtime": "container",
            "profiles": [
                {
                    "id": "lead",
                    "name": "Lead",
                    "role": "lead",
                    "port": 8642,
                    "model": {"provider": "openai-codex", "name": "gpt-5.4"},
                    **(profile_extra or {}),
                }
            ],
            **(hermes_extra or {}),
        },
    }
    if hiring_cfg is not None:
        raw["hiring"] = {"enabled": True, **hiring_cfg}
    return raw


def _load(tmp_path: Path, raw: dict[str, Any]) -> config.HostConfig:
    path = tmp_path / "host.yml"
    path.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")
    return config.load(path)


def test_enabled_hiring_validates_inherited_hermes_shm_size(tmp_path: Path) -> None:
    raw = _host(
        tmp_path,
        hermes_extra={"resources": {"shm_size": "1g"}},
        profile_extra={"resources": {"mem_limit": "4g"}},
        hiring_cfg={"enabled": True},
    )
    with pytest.raises(ValueError, match=r"hiring\.resources\.shm_size"):
        _load(tmp_path, raw)

    # Disabled hiring with empty hiring.resources skips the check.
    raw["hiring"] = {"enabled": False}
    cfg = _load(tmp_path, raw)
    assert cfg.hiring.enabled is False


def test_doctor_memory_results_and_run_doctor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    info = tmp_path / "meminfo"
    # 8192 MiB total -> 2048 MiB reserve, 6144 MiB usable.
    info.write_text(
        "MemTotal: 8388608 kB\nMemAvailable: 4194304 kB\n", encoding="utf-8"
    )

    # Standing profile (2048m) + 2 enabled hiring slots (2048m each) = 6144m fits.
    ok_cfg = _load(
        tmp_path,
        _host(
            tmp_path,
            profile_extra={"resources": {"mem_limit": "2g"}},
            hiring_cfg={"enabled": True, "slots": 2, "resources": {"mem_limit": "2g"}},
        ),
    )
    assert resources.effective_mem_limits(ok_cfg, meminfo_path=info) == [
        2048,
        2048,
        2048,
    ]
    ok_checks = resources.doctor_memory_results(ok_cfg, meminfo_path=info)
    overcommit_ok = next(c for c in ok_checks if c.check == "memory overcommit")
    assert overcommit_ok.ok is True
    assert "3 containers with effective limits promise 6144 MiB" in overcommit_ok.detail

    # Override pushing total to 2048 + 2*3072 = 8192 > 6144 fails overcommit.
    bad_cfg = _load(
        tmp_path,
        _host(
            tmp_path,
            profile_extra={"resources": {"mem_limit": "2g"}},
            hiring_cfg={"enabled": True, "slots": 2, "resources": {"mem_limit": "3g"}},
        ),
    )
    assert resources.effective_mem_limits(bad_cfg, meminfo_path=info) == [
        2048,
        3072,
        3072,
    ]
    bad_checks = resources.doctor_memory_results(bad_cfg, meminfo_path=info)
    overcommit_bad = next(c for c in bad_checks if c.check == "memory overcommit")
    assert overcommit_bad.ok is False
    assert "8192 MiB of 6144 MiB usable" in overcommit_bad.detail

    # Isolate run_doctor from unrelated external host checks.
    monkeypatch.setattr(cli, "check_systemd_linger", lambda: None)
    monkeypatch.setattr(cli, "doctor_discussions", lambda _cfg: [])
    monkeypatch.setattr(cli, "doctor_scorecard", lambda _cfg: [])
    monkeypatch.setattr(cli, "doctor_internal_tls", lambda _cfg: [])
    monkeypatch.setattr(cli, "doctor_hiring", lambda _cfg: [])
    monkeypatch.setattr(cli, "doctor_storage", lambda _cfg: [])
    monkeypatch.setattr(cli, "doctor_delivery_token", lambda _cfg: [])
    monkeypatch.setattr(cli, "doctor_container_git_auth", lambda _cfg: [])
    monkeypatch.setattr(cli, "doctor_git_ca", lambda _cfg: [])
    monkeypatch.setattr(browser, "doctor", lambda _cfg: [])
    monkeypatch.setattr(shutil, "which", lambda _name: None)

    doc_results = cli.run_doctor(bad_cfg, meminfo_path=info)
    doc_overcommit = [c for c in doc_results if c.check == "memory overcommit"]
    assert len(doc_overcommit) == 1
    assert doc_overcommit[0].ok is False
    assert "8192 MiB of 6144 MiB usable" in doc_overcommit[0].detail

    # Host runtime emits no container memory checks in either helper or run_doctor.
    host_raw = _host(tmp_path)
    host_raw["hermes"]["runtime"] = "host"
    host_raw["hermes"]["executable"] = "/opt/hermes/bin/hermes"
    host_cfg = _load(tmp_path, host_raw)
    assert resources.doctor_memory_results(host_cfg, meminfo_path=info) == []
    host_doc = cli.run_doctor(host_cfg, meminfo_path=info)
    assert [c for c in host_doc if c.check == "memory overcommit"] == []
    assert [c for c in host_doc if c.check == "memory pressure"] == []
