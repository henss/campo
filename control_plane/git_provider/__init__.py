"""Pluggable Git host provider package (Forgejo and GitHub built in)."""

from control_plane.git_provider.forgejo import ForgejoProvider
from control_plane.git_provider.github import DEFAULT_ORIGIN as GITHUB_DEFAULT_ORIGIN
from control_plane.git_provider.github import GitHubProvider
from control_plane.git_provider.protocol import (
    GitProvider,
    ProviderFactory,
    create_provider,
    register_provider,
    supported_providers,
)

register_provider("forgejo", ForgejoProvider)
register_provider("github", GitHubProvider)

__all__ = [
    "GITHUB_DEFAULT_ORIGIN",
    "ForgejoProvider",
    "GitHubProvider",
    "GitProvider",
    "ProviderFactory",
    "create_provider",
    "register_provider",
    "supported_providers",
]
