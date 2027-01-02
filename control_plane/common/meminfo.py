"""Parse /proc/meminfo once, in bytes, for host and sandbox checks.

Three callers used to carry near-copies of this parser. The host render
and doctor paths need MiB, preflight needs bytes, and the sandbox guest
doctor needs only four counters in bytes. Keeping the byte parse here
leaves each caller with only its unit or key selection.

This reads the host's /proc/meminfo, not a cgroup limit: inside a
container, MemTotal still reports the host total even when
/sys/fs/cgroup/memory.max caps the container. Render and doctor must
therefore run on the target host itself, not inside a container.
"""

from pathlib import Path


def parse_meminfo(path: Path) -> dict[str, int]:
    """Return /proc/meminfo counters in bytes; empty when unreadable."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return {}
    table: dict[str, int] = {}
    for line in lines:
        name, _, value = line.partition(":")
        parts = value.split()
        if parts and parts[0].isdigit():
            table[name] = int(parts[0]) * 1024
    return table
