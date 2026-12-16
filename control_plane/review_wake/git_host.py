"""Adapt any `GitProvider` to the read-only `Call` surface `review_wake` uses."""

import os
import re
from typing import Any
from urllib.parse import parse_qs, urlsplit

from control_plane.git_provider import (
    GITHUB_DEFAULT_ORIGIN,
    GitProvider,
    create_provider,
)
from control_plane.review_wake.auth import Call

_PULLS = re.compile(r"^/api/v1/repos/([^/]+)/([^/]+)/pulls$")
_PULL = re.compile(r"^/api/v1/repos/([^/]+)/([^/]+)/pulls/(\d+)$")
_REVIEWS = re.compile(r"^/api/v1/repos/([^/]+)/([^/]+)/pulls/(\d+)/reviews$")
_FILES = re.compile(r"^/api/v1/repos/([^/]+)/([^/]+)/pulls/(\d+)/files$")
_STATUSES = re.compile(r"^/api/v1/repos/([^/]+)/([^/]+)/commits/([^/]+)/statuses$")


def as_review_wake_call(provider: GitProvider) -> Call:
    """Wrap a `GitProvider` as a `review_wake` read callable.

    `GitProvider` already returns complete paginated lists, so list routes answer
    on `page=1` (or when `page` is omitted) and return `[]` for `page > 1` so
    `reconcile.pages()` terminates cleanly without duplicating items.
    """

    def call(
        path: str, body: dict[str, Any] | None = None, method: str | None = None
    ) -> Any:
        if body is not None or (method is not None and method.upper() != "GET"):
            raise RuntimeError("review_wake GitProvider adapter is read-only")
        parts = urlsplit(path)
        query = parse_qs(parts.query)
        page = int(query.get("page", ["1"])[0])
        route = parts.path

        if match := _PULLS.fullmatch(route):
            return (
                []
                if page > 1
                else provider.list_open_pulls(match.group(1), match.group(2))
            )
        if match := _PULL.fullmatch(route):
            return provider.get_pull(
                match.group(1), match.group(2), int(match.group(3))
            )
        if match := _REVIEWS.fullmatch(route):
            return (
                []
                if page > 1
                else provider.list_reviews(
                    match.group(1), match.group(2), int(match.group(3))
                )
            )
        if match := _FILES.fullmatch(route):
            return (
                []
                if page > 1
                else provider.list_files(
                    match.group(1), match.group(2), int(match.group(3))
                )
            )
        if match := _STATUSES.fullmatch(route):
            return (
                []
                if page > 1
                else provider.list_statuses(
                    match.group(1), match.group(2), match.group(3)
                )
            )
        raise ValueError(f"Unsupported review_wake Git host path: {route}")

    return call


def from_cli_args(
    git_provider: str, git_url: str | None, forgejo_url: str | None
) -> Call:
    """Resolve the Git host origin and token from CLI args + env and build a Call."""
    kind = git_provider.strip().lower()
    origin = (
        git_url or forgejo_url or (GITHUB_DEFAULT_ORIGIN if kind == "github" else "")
    )
    if not origin:
        raise ValueError(f"--git-url (or --forgejo) is required for {kind}")
    token_env = "GITHUB_TOKEN" if kind == "github" else "CAMPO_FORGEJO_TOKEN"
    token = os.environ.get(token_env, "")
    # Forgejo sandboxes serve private repos only and always require a token. GitHub
    # allows unauthenticated read-only calls against public repos, which is handy for
    # read-only checks; the trade-off is GitHub's 60 req/hr unauthenticated rate limit
    # (and HTTP 404 on private repos). Retest both public and private GitHub repos
    # before making GITHUB_TOKEN mandatory.
    if not token and kind != "github":
        raise ValueError(f"missing credential: set {token_env}")
    return as_review_wake_call(create_provider(kind, origin, token))
