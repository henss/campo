"""Fake host-RAM mem_limit sizing for render tests."""

import pytest

from control_plane.host import container_memory


def patch_mem_limit(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Fake default_mem_limit; return the counts it was asked for."""
    counts: list[int] = []

    def _limit(count: int, *args: object, **kwargs: object) -> str:
        counts.append(count)
        return "3072m"

    monkeypatch.setattr(container_memory, "default_mem_limit", _limit)
    return counts
