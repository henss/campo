"""Configurable mem/PID//dev/shm limits for container profiles and hiring."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from control_plane.host import config, container_memory, render
from control_plane.host import container_resources as resources
from tests.host_mem_limit import patch_mem_limit

REPO_ROOT = Path(__file__).resolve().parents[1]


def _write(path: Path, data: dict[str, Any]) -> Path:
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return path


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
    return config.load(_write(tmp_path / "host.yml", raw))


def test_default_render_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _load(tmp_path, _host(tmp_path))
    patch_mem_limit(monkeypatch)
    out = render.render_all(cfg, repo_root=REPO_ROOT)
    svc = yaml.safe_load(Path(out["hermes_compose"]).read_text())["services"][
        "hermes-lead"
    ]
    assert svc["mem_limit"] == "3072m"
    assert svc["pids_limit"] == 512
    assert "shm_size" not in svc
    assert cfg.hermes.profiles[0].resources.is_empty()


def test_profile_override_wins_per_field(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _load(
        tmp_path,
        _host(
            tmp_path,
            hermes_extra={
                "resources": {"mem_limit": "2g", "pids_limit": 1024, "shm_size": "256m"}
            },
            profile_extra={"resources": {"pids_limit": 2048}},
        ),
    )
    patch_mem_limit(monkeypatch)
    out = render.render_all(cfg, repo_root=REPO_ROOT)
    svc = yaml.safe_load(Path(out["hermes_compose"]).read_text())["services"][
        "hermes-lead"
    ]
    assert svc["mem_limit"] == "2048m"  # hermes fallback, profile silent
    assert svc["pids_limit"] == 2048  # profile wins
    assert svc["shm_size"] == "256m"  # hermes fallback
    assert "ipc" not in svc
    assert "privileged" not in svc


def test_hermes_resources_apply_to_all_profiles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _load(
        tmp_path,
        _host(
            tmp_path, hermes_extra={"resources": {"shm_size": "1g", "mem_limit": "4g"}}
        ),
    )
    patch_mem_limit(monkeypatch)
    out = render.render_all(cfg, repo_root=REPO_ROOT)
    svc = yaml.safe_load(Path(out["hermes_compose"]).read_text())["services"][
        "hermes-lead"
    ]
    assert (svc["mem_limit"], svc["shm_size"], svc["pids_limit"]) == (
        "4096m",
        "1024m",
        512,
    )


def test_hiring_slots_use_hiring_then_hermes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _load(
        tmp_path,
        _host(
            tmp_path,
            hermes_extra={"resources": {"mem_limit": "2g", "pids_limit": 1024}},
            hiring_cfg={"resources": {"shm_size": "1g", "pids_limit": 256}},
        ),
    )
    patch_mem_limit(monkeypatch)
    out = render.render_all(cfg, repo_root=REPO_ROOT)
    slot = yaml.safe_load(Path(out["hire_compose"]).read_text())["services"][
        "hire-slot-1"
    ]
    assert (slot["mem_limit"], slot["pids_limit"], slot["shm_size"]) == (
        "2048m",
        256,
        "1024m",
    )
    svc = yaml.safe_load(Path(out["hermes_compose"]).read_text())["services"][
        "hermes-lead"
    ]
    assert svc["pids_limit"] == 1024
    assert "shm_size" not in svc


def test_hiring_default_unchanged_when_no_resources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _load(tmp_path, _host(tmp_path, hiring_cfg={}))
    patch_mem_limit(monkeypatch)
    out = render.render_all(cfg, repo_root=REPO_ROOT)
    slot = yaml.safe_load(Path(out["hire_compose"]).read_text())["services"][
        "hire-slot-1"
    ]
    assert slot["mem_limit"] == "3072m"
    assert slot["pids_limit"] == 512
    assert "shm_size" not in slot


@pytest.mark.parametrize(
    "bad",
    [
        {"mem_limit": "256m"},
        {"mem_limit": "65g"},
        {"mem_limit": "0"},
        {"mem_limit": "-1"},
        {"mem_limit": "0m"},
        {"mem_limit": "abc"},
        {"mem_limit": "512x"},
        {"mem_limit": 2048},
        {"mem_limit": "1Gi"},
        {"mem_limit": "1G"},
        {"mem_limit": "512"},
        {"mem_limit": " 1g"},
        {"mem_limit": "1g "},
        {"mem_limit": True},
        {"mem_limit": "1.5g"},
        {"shm_size": "32m"},
        {"shm_size": "9g"},
        {"shm_size": "0"},
        {"shm_size": "-64m"},
        {"shm_size": 1024},
        {"pids_limit": 127},
        {"pids_limit": 4097},
        {"pids_limit": 0},
        {"pids_limit": -1},
        {"pids_limit": True},
        {"pids_limit": "512"},
        {"pids_limit": 512.0},
        {"unknown": 1},
        {"mem": "1g"},
    ],
)
def test_each_rejected_value(tmp_path: Path, bad: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="resources"):
        _load(tmp_path, _host(tmp_path, profile_extra={"resources": bad}))


@pytest.mark.parametrize(
    "bad",
    [{"resources": {"mem_limit": "1g"}}, {"resources": {"pids_limit": 256}}],
)
def test_resources_rejected_in_host_mode(tmp_path: Path, bad: dict[str, Any]) -> None:
    raw = _host(tmp_path)
    raw["hermes"]["runtime"] = "host"
    raw["hermes"].update(bad)
    with pytest.raises(ValueError, match="runtime"):
        _load(tmp_path, raw)
    raw2 = _host(tmp_path)
    raw2["hermes"]["runtime"] = "host"
    raw2["hermes"]["profiles"][0].update(bad)
    with pytest.raises(ValueError, match="runtime"):
        _load(tmp_path, raw2)


def test_shm_at_most_half_of_explicit_mem(tmp_path: Path) -> None:
    # shm larger than half of an explicit mem_limit is rejected.
    with pytest.raises(ValueError, match=r"shm_size.*must not exceed half"):
        _load(
            tmp_path,
            _host(
                tmp_path,
                profile_extra={"resources": {"mem_limit": "512m", "shm_size": "1g"}},
            ),
        )
    # Profile shm vs hermes mem (per-field resolution) is also caught.
    with pytest.raises(ValueError, match="must not exceed half"):
        _load(
            tmp_path,
            _host(
                tmp_path,
                hermes_extra={"resources": {"mem_limit": "512m"}},
                profile_extra={"resources": {"shm_size": "1g"}},
            ),
        )
    # A profile lowering memory to 1g while inheriting 1g of shm is rejected.
    with pytest.raises(ValueError, match="must not exceed half"):
        _load(
            tmp_path,
            _host(
                tmp_path,
                hermes_extra={"resources": {"shm_size": "1g"}},
                profile_extra={"resources": {"mem_limit": "1g"}},
            ),
        )
    # Profile mem override rescues a large shm from hermes (half of 4g is 2g).
    cfg = _load(
        tmp_path,
        _host(
            tmp_path,
            hermes_extra={"resources": {"mem_limit": "512m", "shm_size": "1g"}},
            profile_extra={"resources": {"mem_limit": "4g"}},
        ),
    )
    assert cfg.hermes.profiles[0].resources.mem_limit_mib == 4096


def test_shm_without_explicit_mem_capped_at_768m(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="without an explicit mem_limit"):
        _load(
            tmp_path, _host(tmp_path, profile_extra={"resources": {"shm_size": "1g"}})
        )
    cfg = _load(
        tmp_path, _host(tmp_path, profile_extra={"resources": {"shm_size": "768m"}})
    )
    assert cfg.hermes.profiles[0].resources.shm_size_mib == 768
    # Hiring merged the same way: hermes mem 1g inherited by a slot with 1g shm.
    with pytest.raises(ValueError, match="must not exceed half"):
        _load(
            tmp_path,
            _host(
                tmp_path,
                hermes_extra={"resources": {"mem_limit": "1g"}},
                hiring_cfg={"resources": {"shm_size": "1g"}},
            ),
        )


def test_parse_bounds_and_normalisation() -> None:
    assert resources.parse_resources({"mem_limit": "1g"}, "x").mem_limit_mib == 1024
    assert resources.parse_resources({"mem_limit": "64g"}, "x").mem_limit_mib == 65536
    assert resources.parse_resources({"shm_size": "8g"}, "x").shm_size_mib == 8192
    assert resources.parse_resources({"pids_limit": 128}, "x").pids_limit == 128
    # 4g and 4096m are the same stored MiB value.
    assert resources.parse_resources(
        {"mem_limit": "4g"}, "x"
    ) == resources.parse_resources({"mem_limit": "4096m"}, "x")
    assert resources.parse_resources(None, "x").is_empty()
    assert resources.parse_resources({}, "x").is_empty()
    with pytest.raises(ValueError, match="mem_limit"):
        resources.parse_resources({"mem_limit": None}, "x")


def test_doctor_overcommit_sums_effective_limits(tmp_path: Path) -> None:
    info = tmp_path / "meminfo"
    info.write_text(
        "MemTotal: 8388608 kB\nMemAvailable: 4194304 kB\n", encoding="utf-8"
    )
    # 2 x 2048 = 4096 <= 6144 usable: ok, even though count*default(3072) would warn.
    check = container_memory.doctor_memory_overcommit(
        2, meminfo_path=info, mem_limits=[2048, 2048]
    )
    assert check is not None
    assert check.ok is True
    assert "4096 MiB" in check.detail
    # Overrides pushing the sum over usable warn, naming the real sum.
    check = container_memory.doctor_memory_overcommit(
        2, meminfo_path=info, mem_limits=[4096, 4096]
    )
    assert check is not None
    assert check.ok is False
    assert "8192 MiB" in check.detail
    assert (
        container_memory.doctor_memory_overcommit(0, meminfo_path=info, mem_limits=[])
        is None
    )


def test_plan_shows_effective_limits(tmp_path: Path) -> None:
    from control_plane.host import cli_output

    info = tmp_path / "meminfo"
    info.write_text(
        "MemTotal: 8388608 kB\nMemAvailable: 4194304 kB\n", encoding="utf-8"
    )
    cfg = _load(
        tmp_path,
        _host(
            tmp_path,
            hermes_extra={"resources": {"mem_limit": "2g"}},
            profile_extra={"resources": {"shm_size": "1g", "pids_limit": 1024}},
            hiring_cfg={"resources": {"pids_limit": 256}},
        ),
    )
    # 1 profile + 2 slots: host-sized default would be (8192-2048)//3 = 2048m,
    # but hermes mem 2g is explicit, so every container is 2048m.
    plan = cli_output.hermes_plan(cfg, {"hermes_managed": "img"}, meminfo_path=info)
    assert plan["profiles"][0]["resources"] == {
        "mem_limit": "2048m",
        "pids_limit": 1024,
        "shm_size": "1024m",
    }
    payload = cli_output.plan_payload(cfg, meminfo_path=info)
    assert payload["hiring"]["resources"] == {"mem_limit": "2048m", "pids_limit": 256}


def test_plan_shows_host_sized_default(tmp_path: Path) -> None:
    from control_plane.host import cli_output

    info = tmp_path / "meminfo"
    info.write_text(
        "MemTotal: 8388608 kB\nMemAvailable: 4194304 kB\n", encoding="utf-8"
    )
    cfg = _load(tmp_path, _host(tmp_path))
    plan = cli_output.hermes_plan(cfg, {"hermes_managed": "img"}, meminfo_path=info)
    # One container on 8 GiB: capped at 4096m, 512 PIDs, no shm key.
    assert plan["profiles"][0]["resources"] == {
        "mem_limit": "4096m",
        "pids_limit": 512,
    }


def test_invalid_hiring_resources_rejected_when_disabled(tmp_path: Path) -> None:
    raw = _host(tmp_path)
    raw["hiring"] = {"enabled": False, "resources": {"mem_limit": "512"}}
    with pytest.raises(ValueError, match="mem_limit"):
        _load(tmp_path, raw)
    raw2 = _host(tmp_path)
    raw2["hermes"]["runtime"] = "host"
    raw2["hiring"] = {"enabled": False, "resources": {"pids_limit": 256}}
    with pytest.raises(ValueError, match="runtime"):
        _load(tmp_path, raw2)


def test_render_refuses_mem_limit_host_cannot_contain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    info = tmp_path / "meminfo"
    info.write_text(
        "MemTotal: 8388608 kB\nMemAvailable: 4194304 kB\n", encoding="utf-8"
    )
    cfg = _load(
        tmp_path, _host(tmp_path, profile_extra={"resources": {"mem_limit": "8g"}})
    )
    patch_mem_limit(monkeypatch)
    with pytest.raises(
        ValueError, match=r"hermes\.profiles\[0\]\.resources\.mem_limit.*6144m"
    ):
        render.render_all(cfg, repo_root=REPO_ROOT, meminfo_path=info)
    assert not (tmp_path / "state").exists()


def test_render_skips_host_size_check_when_meminfo_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _load(
        tmp_path, _host(tmp_path, profile_extra={"resources": {"mem_limit": "8g"}})
    )
    patch_mem_limit(monkeypatch)
    out = render.render_all(cfg, repo_root=REPO_ROOT, meminfo_path=tmp_path / "missing")
    svc = yaml.safe_load(Path(out["hermes_compose"]).read_text())["services"][
        "hermes-lead"
    ]
    assert svc["mem_limit"] == "8192m"


def test_plan_warns_about_mem_limit_host_cannot_contain(tmp_path: Path) -> None:
    from control_plane.host import cli_output

    info = tmp_path / "meminfo"
    info.write_text(
        "MemTotal: 8388608 kB\nMemAvailable: 4194304 kB\n", encoding="utf-8"
    )
    cfg = _load(
        tmp_path, _host(tmp_path, profile_extra={"resources": {"mem_limit": "8g"}})
    )
    payload = cli_output.plan_payload(cfg, meminfo_path=info)
    assert any("6144m" in w and "hermes.profiles[0]" in w for w in payload["warnings"])


def test_one_override_leaves_other_containers_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw = _host(
        tmp_path, profile_extra={"resources": {"mem_limit": "1g", "pids_limit": 128}}
    )
    # Add a second profile with no resources.
    raw["hermes"]["profiles"].append(
        {
            "id": "second",
            "name": "Second",
            "role": "general",
            "port": 8643,
            "model": {"provider": "openai-codex", "name": "gpt-5.4"},
        }
    )
    cfg = _load(tmp_path, raw)
    counts = patch_mem_limit(monkeypatch)
    out = render.render_all(cfg, repo_root=REPO_ROOT)
    assert counts == [2]  # default still sized over the full count
    services = yaml.safe_load(Path(out["hermes_compose"]).read_text())["services"]
    assert (
        services["hermes-lead"]["mem_limit"],
        services["hermes-lead"]["pids_limit"],
    ) == ("1024m", 128)
    assert services["hermes-second"]["mem_limit"] == "3072m"
    assert services["hermes-second"]["pids_limit"] == 512
    assert "shm_size" not in services["hermes-second"]


def test_plan_shares_one_host_sized_default_between_profiles_and_hiring(
    tmp_path: Path,
) -> None:
    from control_plane.host import cli_output

    info = tmp_path / "meminfo"
    # 7616 MiB host: reserve 2048 MiB, split 5568 MiB over 1 profile +
    # 2 hiring slots -> 1856 MiB, rounded down to 1792m for each.
    info.write_text(
        "MemTotal: 7798784 kB\nMemAvailable: 3899392 kB\n", encoding="utf-8"
    )
    cfg = _load(tmp_path, _host(tmp_path, hiring_cfg={}))
    # Without a precomputed shared default, the resolver must still
    # honour the caller's meminfo instead of reading /proc/meminfo.
    assert (
        resources.profile_effective(
            cfg, cfg.hermes.profiles[0], meminfo_path=info
        ).mem_limit_mib
        == 1792
    )
    assert resources.hiring_effective(cfg, meminfo_path=info).mem_limit_mib == 1792
    payload = cli_output.plan_payload(cfg, meminfo_path=info)
    assert payload["hermes"]["profiles"][0]["resources"]["mem_limit"] == "1792m"
    assert payload["hiring"]["resources"]["mem_limit"] == "1792m"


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
    import shutil

    from control_plane.host import browser, cli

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
