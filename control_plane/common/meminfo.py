"""Parse /proc/meminfo into bytes.

Only connected-host memory sizing (`control_plane/host/container_memory.py`)
uses this parser today; keeping the raw byte parse here leaves unit and key
selection with each caller so other host or sandbox checks can reuse it later.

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
