"""Hermes runtime settings kept separate from the host parser."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from control_plane.host.container_resources import ContainerResources

if TYPE_CHECKING:
    from control_plane.host.config import HermesProfile

DEFAULT_HERMES_LISTEN_HOST = "127.0.0.1"


@dataclass(frozen=True)
class HermesConfig:  # pylint: disable=too-many-instance-attributes
    runtime: str
    executable: str
    profiles: tuple[HermesProfile, ...]
    listen_host: str = DEFAULT_HERMES_LISTEN_HOST
    image: str | None = None
    # Fallback container resource limits; a profile's own ``resources``
    # wins per field. Only applied for ``runtime: container``.
    resources: ContainerResources = field(default_factory=ContainerResources)
    # On by default so connected hosts automatically inherit Campo's reuse-first,
    # plain-English, and four-lens review discipline plus native Hermes skills;
    # set false only when an operator supplies external rule files instead.
    include_campo_rules: bool = True
    # On by default for `runtime: container` so Paperclip verifies managed
    # `hermes_gateway` agents over strict TLS without manual proxy setup.
    internal_tls: bool = True
