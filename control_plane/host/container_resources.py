"""Optional per-container resource limits for connected-host containers.

Operators may set ``resources: {mem_limit, pids_limit, shm_size}`` under
``hermes``, on a single ``hermes.profiles[]`` entry, or under ``hiring``.
Each field resolves on its own: a profile uses its own value, then the
``hermes`` value, then the host-sized default (memory sized from host RAM,
512 PIDs, no ``shm_size`` key). Hiring slots use ``hiring``, then
``hermes``, then the default. Omitted fields therefore render exactly as
before, and a default is always sized over the full container count
(standing profiles plus pre-warmed hiring slots), so one override never
changes the share of the other containers.

This module is the single resolver for every consumer: render, hiring,
plan and doctor all ask here for the effective limits, so they cannot
disagree. Sizes are strict strings of ASCII digits followed by ``m`` or
``g`` (``512m``, ``1g``); bare numbers, decimals, other units and null
are rejected because Compose would read a bare number as bytes. Values
are stored in MiB and rendered as ``<n>m``, so ``4g`` and ``4096m`` are
the same. ``pids_limit`` must be a real integer, not a boolean.

Validation at config load checks the merged values for each container:
``shm_size`` may be at most half of the effective ``mem_limit``, because
shared-memory pages count towards that limit. Without an explicit
``mem_limit`` the 1536 MiB floor is used, so ``shm_size`` may be at most
768 MiB. Refusing an explicit ``mem_limit`` a host cannot contain is a
separate render-time check (see ``check_explicit_mem_limits``), kept out
of ``config.load`` so a file's validity does not depend on the machine
reading it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from control_plane.common.constants import CheckResult
from control_plane.host import container_memory
from control_plane.host.container_memory import doctor_memory_checks

if TYPE_CHECKING:
    from control_plane.host.config import HermesProfile, HostConfig


def _mapping(
    value: Any, allowed: frozenset[str] | set[str], label: str
) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be a mapping")
    if extra := sorted(set(value) - allowed):
        raise ValueError(f"{label} has unknown keys: {', '.join(extra)}")
    return value


RESOURCE_KEYS = frozenset({"mem_limit", "pids_limit", "shm_size"})
# Explicit mem_limit floor: allows a deliberately small container, but
# below this the agent runtime OOM-kills on ordinary work. The
# host-sized default keeps its own higher floor (1536m). Test the
# 256m rejection and 512m acceptance in test_host_resources first.
MIN_MEM_LIMIT_MIB = 512
# Explicit cap, above the 4096m host-sized default cap: an operator on
# a large host may give one container more than the shared default,
# but past this the render-time host check refuses it anyway. Test the
# 65g rejection and 64g acceptance in test_host_resources first.
MAX_MEM_LIMIT_MIB = 64 * 1024
# Smallest shm_size worth setting: below this, shared-memory use by
# browser/IPC workloads still fails. Test the 32m rejection and 64m
# acceptance in test_host_resources before changing it.
MIN_SHM_SIZE_MIB = 64
# shm ceiling: shm pages count toward mem_limit, so above this the
# half-of-mem rule would demand >16g of memory and crowd the host.
# Test the 9g rejection and 8g acceptance in test_host_resources first.
MAX_SHM_SIZE_MIB = 8 * 1024
# PID floor: below this the agent hits the pids cgroup limit while
# spawning shells, tools and threads, and fork() fails. Test the 127
# rejection and 128 acceptance in test_host_resources first.
MIN_PIDS_LIMIT = 128
# PID ceiling: above this one container can exhaust the host PID
# space and starve the other containers. Test the 4097 rejection in
# test_host_resources before changing it.
MAX_PIDS_LIMIT = 4096
# Default when unset: headroom over the 128 floor for normal
# agent/tool workloads, without approaching the 4096 ceiling or
# starving neighbours. Test the rendered 512 default in
# test_host_resources before changing it.
DEFAULT_PIDS_LIMIT = 512
_SIZE_RE = re.compile(r"([0-9]+)([mg])")


@dataclass(frozen=True)
class ContainerResources:
    """Configured (not yet defaulted) limits; ``None`` means unset."""

    mem_limit_mib: int | None = None
    pids_limit: int | None = None
    shm_size_mib: int | None = None

    @property
    def mem_limit(self) -> str | None:
        return f"{self.mem_limit_mib}m" if self.mem_limit_mib is not None else None

    @property
    def shm_size(self) -> str | None:
        return f"{self.shm_size_mib}m" if self.shm_size_mib is not None else None

    def is_empty(self) -> bool:
        return (
            self.mem_limit_mib is None
            and self.pids_limit is None
            and self.shm_size_mib is None
        )


@dataclass(frozen=True)
class EffectiveResources:
    """Fully resolved limits for one container, defaults applied."""

    mem_limit_mib: int
    pids_limit: int
    shm_size_mib: int | None = None

    @property
    def mem_limit(self) -> str:
        return f"{self.mem_limit_mib}m"

    @property
    def shm_size(self) -> str | None:
        return f"{self.shm_size_mib}m" if self.shm_size_mib is not None else None

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "mem_limit": self.mem_limit,
            "pids_limit": self.pids_limit,
        }
        if self.shm_size_mib is not None:
            out["shm_size"] = self.shm_size
        return out


def parse_size_mib(value: Any, label: str) -> int:
    """Parse a strict ``<digits>m``/``<digits>g`` string to whole MiB."""
    if type(value) is not str:
        raise ValueError(f"{label} must be a size string such as '512m' or '1g'")
    match = _SIZE_RE.fullmatch(value)
    if match is None:
        raise ValueError(
            f"{label} must be a size string of digits followed by 'm' or 'g', "
            f"such as '512m' or '1g', got {value!r}"
        )
    count = int(match.group(1))
    if count <= 0:
        raise ValueError(f"{label} must be positive, got {value!r}")
    return count * (1024 if match.group(2) == "g" else 1)


def _parse_size_field(
    data: dict[str, Any], key: str, label: str, minimum: int, maximum: int
) -> int | None:
    if key not in data:
        return None
    mib = parse_size_mib(data[key], f"{label}.{key}")
    if not minimum <= mib <= maximum:
        raise ValueError(
            f"{label}.{key} must be between {minimum}m and {maximum}m, "
            f"got {data[key]!r}"
        )
    return mib


def parse_resources(raw: Any, label: str) -> ContainerResources:
    """Parse an optional ``resources:`` block, or return empty for None."""
    if raw is None:
        return ContainerResources()
    data = _mapping(raw, RESOURCE_KEYS, label)
    pids_limit: int | None = None
    if "pids_limit" in data:
        pids_limit = data["pids_limit"]
        if (
            type(pids_limit) is not int
            or not MIN_PIDS_LIMIT <= pids_limit <= MAX_PIDS_LIMIT
        ):
            raise ValueError(
                f"{label}.pids_limit must be an integer between "
                f"{MIN_PIDS_LIMIT} and {MAX_PIDS_LIMIT}"
            )
    return ContainerResources(
        mem_limit_mib=_parse_size_field(
            data, "mem_limit", label, MIN_MEM_LIMIT_MIB, MAX_MEM_LIMIT_MIB
        ),
        pids_limit=pids_limit,
        shm_size_mib=_parse_size_field(
            data, "shm_size", label, MIN_SHM_SIZE_MIB, MAX_SHM_SIZE_MIB
        ),
    )


def parse_resources_checked(
    raw: Any, label: str, *, runtime: str
) -> ContainerResources:
    """Parse ``resources`` and reject it for the host runtime."""
    resources = parse_resources(raw, label)
    if runtime != "container" and not resources.is_empty():
        raise ValueError(
            f"{label} requires hermes.runtime: 'container'; "
            "nothing would apply the limits in host mode"
        )
    return resources


def parse_profile_resources(
    data: dict[str, Any],
    label: str,
    runtime: str,
    hermes_resources: ContainerResources,
) -> ContainerResources:
    """Parse a profile's ``resources`` and check the merged shm cap."""
    resources = parse_resources_checked(
        data.get("resources"), f"{label}.resources", runtime=runtime
    )
    validate_merged(merge_resources(resources, hermes_resources), f"{label}.resources")
    return resources


def merge_resources(*layers: ContainerResources | None) -> ContainerResources:
    """Merge layers from highest to lowest precedence, per field."""
    mem: int | None = None
    pids: int | None = None
    shm: int | None = None
    for layer in layers:
        if layer is None:
            continue
        if mem is None:
            mem = layer.mem_limit_mib
        if pids is None:
            pids = layer.pids_limit
        if shm is None:
            shm = layer.shm_size_mib
    return ContainerResources(mem_limit_mib=mem, pids_limit=pids, shm_size_mib=shm)


def validate_merged(resources: ContainerResources, label: str) -> None:
    """Reject ``shm_size`` above half the effective memory, at load time.

    With an explicit ``mem_limit`` the cap is half of it. Without one the
    1536 MiB floor is used (cap 768 MiB); the error tells the operator to
    set ``mem_limit`` to allow more shared memory.
    """
    if resources.shm_size_mib is None:
        return
    if resources.mem_limit_mib is not None:
        cap = resources.mem_limit_mib // 2
        if resources.shm_size_mib > cap:
            raise ValueError(
                f"{label}.shm_size ({resources.shm_size}) must not exceed half "
                f"of the effective mem_limit ({resources.mem_limit}); "
                f"the maximum is {cap}m"
            )
    elif resources.shm_size_mib > container_memory.MIN_MEM_LIMIT_MIB // 2:
        raise ValueError(
            f"{label}.shm_size ({resources.shm_size}) must not exceed 768m "
            f"without an explicit mem_limit; set mem_limit (at least "
            f"{resources.shm_size_mib * 2}m) to allow more shared memory"
        )


def validate_hiring_resources(
    hiring_resources: ContainerResources,
    hermes_resources: ContainerResources,
    *,
    enabled: bool = False,
) -> None:
    """Check merged hiring limits when hiring is enabled or sets any."""
    if enabled or not hiring_resources.is_empty():
        merged = merge_resources(hiring_resources, hermes_resources)
        validate_merged(merged, "hiring.resources")


def agent_count(config: HostConfig) -> int:
    """Standing profiles plus pre-warmed hiring slots on one host."""
    return len(config.hermes.profiles) + (
        config.hiring.slots if config.hiring.enabled else 0
    )


def default_mib(count: int, *, meminfo_path: Path = container_memory.MEMINFO) -> int:
    """Host-sized default memory limit in MiB for ``count`` containers."""
    return parse_size_mib(
        container_memory.default_mem_limit(count, meminfo_path=meminfo_path),
        "mem_limit",
    )


def shared_default_mib(
    config: HostConfig, *, meminfo_path: Path = container_memory.MEMINFO
) -> int | None:
    """The one host-sized default, or None when every container is explicit.

    Computed once, over the full container count, and handed to the
    resolver so render does not recalculate it per container.
    """
    if config.hermes.runtime != "container":
        return None
    layers = [p.resources for p in config.hermes.profiles]
    if config.hiring.enabled:
        layers.append(config.hiring.resources)
    if all(
        merge_resources(layer, config.hermes.resources).mem_limit_mib is not None
        for layer in layers
    ):
        return None
    return default_mib(agent_count(config), meminfo_path=meminfo_path)


def effective_resources(
    *layers: ContainerResources,
    count: int,  # keyword-only: after *layers
    meminfo_path: Path = container_memory.MEMINFO,
    default_mib_: int | None = None,
) -> EffectiveResources:
    """Resolve one container's effective limits from its layers.

    ``default_mib_`` is the shared host-sized default, precomputed over
    the full container count; it is calculated here only when the caller
    did not supply it. The shm cap is re-checked against the real
    effective memory, not just the load-time floor.
    """
    merged = merge_resources(*layers)
    if merged.mem_limit_mib is not None:
        mem = merged.mem_limit_mib
    else:
        mem = (
            default_mib_
            if default_mib_ is not None
            else default_mib(count, meminfo_path=meminfo_path)
        )
    if merged.shm_size_mib is not None and merged.shm_size_mib > mem // 2:
        raise ValueError(
            f"shm_size ({merged.shm_size}) must not exceed half of the "
            f"effective mem_limit ({mem}m); the maximum is {mem // 2}m"
        )
    return EffectiveResources(
        mem_limit_mib=mem,
        pids_limit=merged.pids_limit
        if merged.pids_limit is not None
        else DEFAULT_PIDS_LIMIT,
        shm_size_mib=merged.shm_size_mib,
    )


def profile_effective(
    config: HostConfig,
    profile: HermesProfile,
    *,
    meminfo_path: Path = container_memory.MEMINFO,
    default_mib_: int | None = None,
) -> EffectiveResources:
    return effective_resources(
        profile.resources,
        config.hermes.resources,
        count=agent_count(config),
        meminfo_path=meminfo_path,
        default_mib_=default_mib_,
    )


def hiring_effective(
    config: HostConfig,
    *,
    meminfo_path: Path = container_memory.MEMINFO,
    default_mib_: int | None = None,
) -> EffectiveResources:
    return effective_resources(
        config.hiring.resources,
        config.hermes.resources,
        count=agent_count(config),
        meminfo_path=meminfo_path,
        default_mib_=default_mib_,
    )


def effective_mem_limits(
    config: HostConfig, *, meminfo_path: Path = container_memory.MEMINFO
) -> list[int] | None:
    """Effective memory limits in MiB for every container, or None in host mode."""
    if config.hermes.runtime != "container":
        return None
    default = shared_default_mib(config, meminfo_path=meminfo_path)
    limits = [
        profile_effective(
            config, p, meminfo_path=meminfo_path, default_mib_=default
        ).mem_limit_mib
        for p in config.hermes.profiles
    ]
    if config.hiring.enabled:
        limits += [
            hiring_effective(
                config, meminfo_path=meminfo_path, default_mib_=default
            ).mem_limit_mib
            for _ in range(config.hiring.slots)
        ]
    return limits


def explicit_mem_max_mib(
    *, meminfo_path: Path = container_memory.MEMINFO
) -> int | None:
    """Largest explicit ``mem_limit`` this host can contain, or None if unknown."""
    total = container_memory.read_meminfo(meminfo_path).get("MemTotal")
    if not total:
        return None
    return max(
        container_memory.MIN_MEM_LIMIT_MIB, total - container_memory.reserve_mib(total)
    )


def _explicit_mem_limits(config: HostConfig) -> list[tuple[str, int]]:
    found: list[tuple[str, int]] = []
    if config.hermes.resources.mem_limit_mib is not None:
        found.append(
            ("hermes.resources.mem_limit", config.hermes.resources.mem_limit_mib)
        )
    for idx, profile in enumerate(config.hermes.profiles):
        if profile.resources.mem_limit_mib is not None:
            found.append(
                (
                    f"hermes.profiles[{idx}].resources.mem_limit",
                    profile.resources.mem_limit_mib,
                )
            )
    if config.hiring.resources.mem_limit_mib is not None:
        found.append(
            ("hiring.resources.mem_limit", config.hiring.resources.mem_limit_mib)
        )
    return found


def check_explicit_mem_limits(
    config: HostConfig, *, meminfo_path: Path = container_memory.MEMINFO
) -> None:
    """Refuse an explicit ``mem_limit`` above what the host can contain.

    Skipped when ``/proc/meminfo`` is unreadable. Call before
    ``render_all`` writes any file.
    """
    if config.hermes.runtime != "container":
        return
    maximum = explicit_mem_max_mib(meminfo_path=meminfo_path)
    if maximum is None:
        return
    for label, mib in _explicit_mem_limits(config):
        if mib > maximum:
            raise ValueError(
                f"{label} is {mib}m, above the {maximum}m this host can "
                f"contain; lower {label} to at most {maximum}m"
            )


def explicit_mem_warnings(
    config: HostConfig, *, meminfo_path: Path = container_memory.MEMINFO
) -> list[str]:
    """The host-size refusal as plan warnings, instead of an error."""
    if config.hermes.runtime != "container":
        return []
    maximum = explicit_mem_max_mib(meminfo_path=meminfo_path)
    if maximum is None:
        return []
    return [
        f"{label} is {mib}m, above the {maximum}m this host can contain; "
        f"apply will refuse it until lowered to at most {maximum}m"
        for label, mib in _explicit_mem_limits(config)
        if mib > maximum
    ]


def resources_as_dict(resources: ContainerResources) -> dict[str, Any]:
    """Set fields of a configured ``resources`` block as a plain mapping."""
    out: dict[str, Any] = {}
    if resources.mem_limit_mib is not None:
        out["mem_limit"] = resources.mem_limit
    if resources.pids_limit is not None:
        out["pids_limit"] = resources.pids_limit
    if resources.shm_size_mib is not None:
        out["shm_size"] = resources.shm_size
    return out


def doctor_memory_results(
    config: HostConfig, *, meminfo_path: Path = container_memory.MEMINFO
) -> list[CheckResult]:
    """Doctor memory checks using this module's effective limits."""
    agent_count = len(config.hermes.profiles) + (
        config.hiring.slots if config.hiring.enabled else 0
    )
    return doctor_memory_checks(
        runtime=config.hermes.runtime,
        agent_count=agent_count,
        mem_limits=effective_mem_limits(config, meminfo_path=meminfo_path),
        meminfo_path=meminfo_path,
    )
