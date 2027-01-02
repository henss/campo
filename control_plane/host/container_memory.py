"""Pick per-container memory limits from the host's actual memory.

Why dynamic: a fixed 1536m limit was measured against a run plus a Git
clone (857 MiB peak, no browser). A headless browser and a local
desktop/office tool in the same container exceed that and get killed
mid-job, so the old default only fit single-tool work. A fixed higher
number would just move the same failure to smaller hosts. Instead, split
the host memory that is not reserved for the operating system, Paperclip
and its database between every agent container that will run at once
(standing profiles plus pre-warmed hiring slots), rounded down to a
quarter of a GiB. The 1536m floor preserves the old safety limit on
small hosts, where the honest fix is a larger VM; the 4096m cap keeps
one runaway container from starving the host and the other agents.

The floor can overcommit: with enough containers, `count * floor`
exceeds the memory left after the reserve, so the promised limits
together can exceed the host. That is deliberate -- dropping a
container below the old 1536m limit caused the original OOM kills --
and `campo host doctor` warns when it happens instead of pretending
the split always fits. Render and doctor must run on the target host:
`/proc/meminfo` reports the host total even inside a container with a
cgroup memory limit, so rendering elsewhere sizes limits for the
wrong machine.

Reading memory: this module uses the shared byte parser in
`control_plane/common/meminfo.py` (the same one preflight and the
sandbox guest doctor use), converted to MiB. `psutil.virtual_memory()`
and `os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")` were
considered and rejected: psutil is not a dependency and reports no
`MemAvailable` equivalent the doctor check can rely on, while sysconf
gives total pages only, with no available-memory figure. The kernel's
`MemAvailable` is what both the split and the doctor warning need,
and a third copy of the parser is no longer needed.
"""

from pathlib import Path

from control_plane.common import meminfo as meminfo_parser
from control_plane.common.constants import CheckResult

# The old fixed limit. Lowering it reintroduces the browser-plus-tool
# OOM kill (857 MiB peak was a clone-and-run workload with no
# browser); raising it makes small hosts hand every container a
# limit the host cannot honour at once. Test
# test_mem_limit_mib_shares_host_memory before changing it.
MIN_MEM_LIMIT_MIB = 1536
# One container must not be able to take the whole host; the reserve
# plus this cap is what leaves room for Paperclip and the database.
# Raising it starves the other containers; lowering it reintroduces
# the OOM kill. Test test_mem_limit_mib_shares_host_memory first.
MAX_MEM_LIMIT_MIB = 4096
# Use when /proc/meminfo cannot be read: above the old 1536m limit, so
# browser-plus-local-tool work fits, but still below the 4096m cap.
# This is the 8 GiB default VM's quarter; do not tie it to a host
# size that was never read. Test the None/zero cases in
# test_mem_limit_mib_shares_host_memory before changing it.
FALLBACK_MEM_LIMIT_MIB = 2048
# At least this much stays for the OS, Paperclip and PostgreSQL.
# Lowering it lets containers crowd out the database Paperclip
# depends on; raising it shrinks every container below the floor
# sooner. Test test_mem_limit_mib_shares_host_memory before
# changing it.
MIN_RESERVE_MIB = 2048
# Always reserve at least a quarter of the host, on top of
# MIN_RESERVE_MIB. A smaller fraction lets a large host promise
# nearly all of its RAM to containers; a larger one wastes memory
# on hosts that could safely run more. Test
# test_mem_limit_mib_shares_host_memory before changing it.
RESERVE_FRACTION = 4
MEMINFO = Path("/proc/meminfo")
# Warn when MemAvailable falls below a fifth of MemTotal. A higher
# fraction pages the operator while work is still fine; a lower one
# waits until the OS is already about to kill Paperclip or a
# gateway. This is host-wide pressure, not a per-container
# approaching-limit signal -- that needs container stats and stays a
# follow-up. Test test_doctor_memory_pressure_warns_below_a_fifth
# before changing it.
AVAILABLE_FRACTION = 5


def read_meminfo(path: Path = MEMINFO) -> dict[str, int]:
    """Return /proc/meminfo counters in MiB; empty when unreadable."""
    return {
        name: value // (1024 * 1024)
        for name, value in meminfo_parser.parse_meminfo(path).items()
    }


def reserve_mib(total_mib: int | None) -> int:
    """Memory kept for the OS, Paperclip and PostgreSQL on this host."""
    if not total_mib or total_mib <= 0:
        return MIN_RESERVE_MIB
    return max(MIN_RESERVE_MIB, total_mib // RESERVE_FRACTION)


def mem_limit_mib(total_mib: int | None, agent_count: int) -> int:
    """Share usable host memory between `agent_count` agent containers."""
    if not total_mib or total_mib <= 0 or agent_count <= 0:
        return FALLBACK_MEM_LIMIT_MIB
    share = (total_mib - reserve_mib(total_mib)) // agent_count
    share -= share % 256  # Keep Compose values in quarter-GiB steps.
    return min(MAX_MEM_LIMIT_MIB, max(MIN_MEM_LIMIT_MIB, share))


def default_mem_limit(agent_count: int, *, meminfo_path: Path = MEMINFO) -> str:
    """Render a Compose `mem_limit` for `agent_count` containers on this host."""
    total = read_meminfo(meminfo_path).get("MemTotal")
    return f"{mem_limit_mib(total, agent_count)}m"


def doctor_memory_pressure(*, meminfo_path: Path = MEMINFO) -> CheckResult | None:
    """Warn when less than a fifth of host memory is available.

    Containers hit their own limits first, but a host this close to
    exhaustion also risks the OS killing Paperclip or a gateway. This
    is a warning for the operator, not a block: work may still be fine
    while a browser and an office tool are both open. The sandbox
    guest doctor already has a PSI-based memory-pressure check, but
    PSI files are a guest signal and do not fit a host-wide MemAvailable
    warning here, so this stays MemAvailable-based.
    """
    table = read_meminfo(meminfo_path)
    total, available = table.get("MemTotal"), table.get("MemAvailable")
    if not total or available is None:
        return None
    ok = available * AVAILABLE_FRACTION >= total
    return CheckResult(
        "host",
        "memory pressure",
        ok,
        f"{available} MiB available of {total} MiB total",
        ""
        if ok
        else "Less than a fifth of host memory is available: stop idle "
        "containers or enlarge the VM before browser-plus-local-tool work.",
    )


def doctor_memory_overcommit(
    agent_count: int,
    *,
    meminfo_path: Path = MEMINFO,
    mem_limits: list[int] | None = None,
) -> CheckResult | None:
    """Warn when the promised container limits exceed usable RAM.

    Without ``mem_limits`` this warns when `agent_count` containers
    at the floor exceed usable RAM: the 1536m floor is applied even
    when the split cannot honour it, so on a small host with many
    agents the promised limits together exceed the memory left after
    the reserve. With ``mem_limits`` (the effective per-container
    limits, overrides included) the warning sums those instead of
    multiplying the default. Overcommit is allowed (dropping below
    the old limit caused the original OOM kills), but the operator
    should see it rather than assume the split fits.
    """
    if mem_limits is not None:
        if not mem_limits:
            return None
        agent_count = len(mem_limits)
    elif agent_count <= 0:
        return None
    total = read_meminfo(meminfo_path).get("MemTotal")
    if not total:
        return None
    usable = total - reserve_mib(total)
    if mem_limits is not None:
        promised = sum(mem_limits)
        ok = promised <= usable
        return CheckResult(
            "host",
            "memory overcommit",
            ok,
            f"{agent_count} containers with effective limits promise "
            f"{promised} MiB of {usable} MiB usable",
            ""
            if ok
            else "Container memory limits overcommit the host: reduce "
            "agent containers or their configured limits, or enlarge "
            "the VM.",
        )
    limit = mem_limit_mib(total, agent_count)
    promised = agent_count * limit
    ok = promised <= usable
    return CheckResult(
        "host",
        "memory overcommit",
        ok,
        f"{agent_count} containers at the host-sized default of {limit} MiB "
        f"promise {promised} MiB of {usable} MiB usable",
        ""
        if ok
        else "Container memory limits overcommit the host: reduce agent "
        "containers or their configured limits, or enlarge the VM.",
    )


def agent_count(profile_count: int, *, hiring_enabled: bool, hiring_slots: int) -> int:
    """Standing profiles plus pre-warmed hiring slots on one host."""
    return profile_count + (hiring_slots if hiring_enabled else 0)


def doctor_memory_checks(
    *,
    runtime: str,
    agent_count: int,
    mem_limits: list[int] | None = None,
    meminfo_path: Path = MEMINFO,
) -> list[CheckResult]:
    """Warn on host memory pressure and overcommit, container runtime only.

    Only container agents have a per-container cap to approach;
    host-mode gateways share host memory directly. Pass ``mem_limits``
    (effective per-container limits in MiB) when any ``resources``
    override is set so overcommit sums the real limits.
    """
    if runtime != "container":
        return []
    checks = []
    pressure = doctor_memory_pressure(meminfo_path=meminfo_path)
    if pressure is not None:
        checks.append(pressure)
    overcommit = doctor_memory_overcommit(
        agent_count, meminfo_path=meminfo_path, mem_limits=mem_limits
    )
    if overcommit is not None:
        checks.append(overcommit)
    return checks
