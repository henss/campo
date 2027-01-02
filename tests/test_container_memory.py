"""Dynamic per-container memory limits for connected hosts (GH #344)."""

from pathlib import Path

import pytest

from control_plane.host import container_memory


@pytest.mark.parametrize(
    ("total_mib", "agents", "expected"),
    [
        (8192, 1, 4096),  # One agent on 8 GiB hits the cap, not 1536m.
        (8192, 2, 3072),  # (8192 - 2048 reserve) / 2.
        (8192, 4, 1536),  # Small host, many agents: old floor, enlarge the VM.
        (16384, 2, 4096),  # Capped so one container cannot take the host.
        (16384, 4, 3072),
        (4096, 1, 2048),  # 2 GiB reserve leaves 2048m.
        (8192, 0, 2048),  # Unknown count falls back, above the old limit.
        (None, 2, 2048),  # Unreadable /proc/meminfo falls back.
    ],
)
def test_mem_limit_mib_shares_host_memory(
    total_mib: int | None, agents: int, expected: int
) -> None:
    assert container_memory.mem_limit_mib(total_mib, agents) == expected


def test_read_meminfo_converts_kib_to_mib(tmp_path: Path) -> None:
    info = tmp_path / "meminfo"
    info.write_text(
        "MemTotal:       8388608 kB\nMemAvailable:    2097152 kB\nBad: x\n",
        encoding="utf-8",
    )
    assert container_memory.read_meminfo(info) == {
        "MemTotal": 8192,
        "MemAvailable": 2048,
    }
    assert container_memory.read_meminfo(tmp_path / "absent") == {}


def test_default_mem_limit_uses_host_meminfo(tmp_path: Path) -> None:
    info = tmp_path / "meminfo"
    info.write_text("MemTotal: 16777216 kB\n", encoding="utf-8")
    assert container_memory.default_mem_limit(2, meminfo_path=info) == "4096m"
    assert container_memory.default_mem_limit(2, meminfo_path=tmp_path / "x") == "2048m"


def test_doctor_memory_pressure_warns_below_a_fifth(tmp_path: Path) -> None:
    info = tmp_path / "meminfo"
    info.write_text(
        "MemTotal: 8388608 kB\nMemAvailable: 1048576 kB\n", encoding="utf-8"
    )
    check = container_memory.doctor_memory_pressure(meminfo_path=info)
    assert check is not None
    assert check.ok is False
    assert "enlarge the VM" in check.fix
    info.write_text(
        "MemTotal: 8388608 kB\nMemAvailable: 4194304 kB\n", encoding="utf-8"
    )
    pressure = container_memory.doctor_memory_pressure(meminfo_path=info)
    assert pressure is not None
    assert pressure.ok is True
    assert container_memory.doctor_memory_pressure(meminfo_path=tmp_path / "x") is None


def test_doctor_memory_overcommit_warns_when_floor_exceeds_usable(
    tmp_path: Path,
) -> None:
    info = tmp_path / "meminfo"
    # 8 GiB, 5 agents: each is floored at 1536, promising 7680 MiB
    # against 6144 MiB usable after the 2048 MiB reserve.
    info.write_text(
        "MemTotal: 8388608 kB\nMemAvailable: 4194304 kB\n", encoding="utf-8"
    )
    check = container_memory.doctor_memory_overcommit(5, meminfo_path=info)
    assert check is not None
    assert check.ok is False
    assert "7680 MiB" in check.detail
    # 2 agents at 3072 MiB each exactly fit the usable memory.
    overcommit = container_memory.doctor_memory_overcommit(2, meminfo_path=info)
    assert overcommit is not None
    assert overcommit.ok is True
    assert container_memory.doctor_memory_overcommit(0, meminfo_path=info) is None
    assert (
        container_memory.doctor_memory_overcommit(5, meminfo_path=tmp_path / "x")
        is None
    )
