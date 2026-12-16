"""Tests for pluggable Git host providers (`control_plane.git_provider`)."""

from datetime import UTC, datetime
from typing import Any

import pytest

from control_plane.advisory import collect
from control_plane.clients.forgejo import PageCapExceeded
from control_plane.clients.http import Response
from control_plane.git_provider import (
    GITHUB_DEFAULT_ORIGIN,
    ForgejoProvider,
    GitHubProvider,
    GitProvider,
    create_provider,
    register_provider,
    supported_providers,
)
from control_plane.review_wake import git_host, reconcile, states


class FakeJsonClient:
    """In-memory stand-in for `control_plane.clients.http.JsonClient`."""

    def __init__(
        self, responses: dict[str, Response], origin: str = GITHUB_DEFAULT_ORIGIN
    ) -> None:
        self.origin = origin
        self.responses = responses
        self.paths: list[str] = []

    def request(self, method: str, path: str, body: Any = None) -> Response:
        del method, body
        self.paths.append(path)
        if path not in self.responses:
            return Response(404, None, {})
        return self.responses[path]

    def call(self, path: str, body: Any = None, method: str | None = None) -> Any:
        resp = self.request(method or "GET", path, body)
        if not 200 <= resp.status < 300:
            raise RuntimeError(f"HTTP {resp.status} for {path}")
        return resp.data


def test_registry_supports_built_ins_and_custom_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import control_plane.git_provider.protocol as proto

    monkeypatch.setattr(proto, "_REGISTRY", dict(proto._REGISTRY))
    assert "forgejo" in supported_providers()
    assert "github" in supported_providers()

    class CustomProvider(ForgejoProvider):
        pass

    register_provider("custom-host", CustomProvider)
    instance = create_provider("custom-host", "https://git.internal.test", "tok")
    assert isinstance(instance, CustomProvider)
    assert isinstance(instance, GitProvider)

    with pytest.raises(ValueError, match="unsupported git_provider"):
        create_provider("unknown-provider", "https://example.test", "tok")


def test_github_provider_paginates_and_normalizes_reviews_and_checks() -> None:
    sha = "a" * 40
    client = FakeJsonClient(
        {
            "/repos/acme/app/pulls?state=open&per_page=100": Response(
                200,
                [{"number": 11, "head": {"sha": sha}}],
                {
                    "link": (
                        "<https://api.github.com/repos/acme/app/pulls"
                        '?state=open&per_page=100&page=2>; rel="next"'
                    )
                },
            ),
            "/repos/acme/app/pulls?state=open&per_page=100&page=2": Response(
                200,
                [{"number": 12, "head": {"sha": "b" * 40}}],
                {},
            ),
            "/repos/acme/app/pulls/11/reviews?per_page=100": Response(
                200,
                [
                    {
                        "id": 1,
                        "state": "CHANGES_REQUESTED",
                        "commit_id": sha,
                        "user": {"login": "reviewer-a"},
                        "submitted_at": "2026-12-16T10:00:00Z",
                    },
                    {
                        "id": 2,
                        "state": "COMMENTED",
                        "commit_id": sha,
                        "user": {"login": "reviewer-b"},
                    },
                    {
                        "id": 3,
                        "state": "DISMISSED",
                        "commit_id": sha,
                        "user": {"login": "reviewer-c"},
                    },
                ],
                {},
            ),
            f"/repos/acme/app/commits/{sha}/status": Response(
                200,
                {
                    "statuses": [
                        {
                            "context": "campo/docs",
                            "state": "success",
                            "created_at": "2026-12-16T10:01:00Z",
                        }
                    ]
                },
                {},
            ),
            f"/repos/acme/app/commits/{sha}/check-runs?per_page=100": Response(
                200,
                {
                    "check_runs": [
                        {
                            "name": "campo/check",
                            "status": "completed",
                            "conclusion": "failure",
                            "completed_at": "2026-12-16T10:02:00Z",
                        },
                        {
                            "name": "build",
                            "status": "in_progress",
                            "conclusion": None,
                            "started_at": "2026-12-16T10:02:30Z",
                        },
                        {
                            "name": "optional",
                            "status": "completed",
                            "conclusion": "skipped",
                            "completed_at": "2026-12-16T10:02:40Z",
                        },
                        {
                            "name": "cancelled-job",
                            "status": "completed",
                            "conclusion": "cancelled",
                            "completed_at": "2026-12-16T10:02:50Z",
                        },
                    ]
                },
                {},
            ),
            "/repos/acme/app/pulls/11/files?per_page=100": Response(
                200, [{"filename": "control_plane/host/cli.py"}], {}
            ),
        }
    )
    provider = GitHubProvider(client=client)  # type: ignore[arg-type]

    pulls = provider.list_open_pulls("acme", "app")
    assert [p["number"] for p in pulls] == [11, 12]

    reviews = provider.list_reviews("acme", "app", 11)
    assert reviews[0]["state"] == "REQUEST_CHANGES"
    assert reviews[0]["dismissed"] is False
    assert reviews[1]["state"] == "COMMENT"
    assert reviews[2]["dismissed"] is True

    combined = provider.get_combined_status("acme", "app", sha)
    by_ctx = {row["context"]: row["status"] for row in combined["statuses"]}
    assert by_ctx == {
        "campo/docs": "success",
        "campo/check": "failure",
        "build": "pending",
        "optional": "success",
        "cancelled-job": "error",
    }
    assert provider.list_files("acme", "app", 11) == [
        {"filename": "control_plane/host/cli.py"}
    ]


def test_github_provider_rejects_cross_origin_link_and_enforces_page_cap() -> None:
    cross_origin = FakeJsonClient(
        {
            "/repos/acme/app/pulls?state=open&per_page=100": Response(
                200,
                [{"number": 1}],
                {"link": '<https://evil.example/steal?page=2>; rel="next"'},
            )
        }
    )
    provider = GitHubProvider(client=cross_origin)  # type: ignore[arg-type]
    with pytest.raises(RuntimeError, match="different origin"):
        provider.list_open_pulls("acme", "app")

    looping = FakeJsonClient(
        {
            "/repos/acme/app/pulls?state=open&per_page=100": Response(
                200,
                [{"number": 1}],
                {
                    "link": (
                        "<https://api.github.com/repos/acme/app/pulls"
                        '?state=open&per_page=100>; rel="next"'
                    )
                },
            )
        }
    )
    capped = GitHubProvider(client=looping, max_pages=2)  # type: ignore[arg-type]
    with pytest.raises(PageCapExceeded):
        capped.list_open_pulls("acme", "app")


def test_review_wake_adapter_drives_reconcile_from_github_provider() -> None:
    sha = "c" * 40
    client = FakeJsonClient(
        {
            "/repos/acme/app/pulls?state=open&per_page=100": Response(
                200,
                [
                    {
                        "number": 42,
                        "title": "Add connected host mode",
                        "state": "open",
                        "draft": False,
                        "user": {"login": "alice"},
                        "head": {"sha": sha, "ref": "feat/host"},
                        "base": {"sha": "d" * 40},
                        "updated_at": "2026-12-16T12:00:00Z",
                    }
                ],
                {},
            ),
            "/repos/acme/app/pulls/42/reviews?per_page=100": Response(
                200,
                [
                    {
                        "id": 99,
                        "state": "CHANGES_REQUESTED",
                        "commit_id": sha,
                        "user": {"login": "bob"},
                        "submitted_at": "2026-12-16T12:05:00Z",
                    }
                ],
                {},
            ),
            f"/repos/acme/app/commits/{sha}/status": Response(
                200, {"statuses": []}, {}
            ),
            f"/repos/acme/app/commits/{sha}/check-runs?per_page=100": Response(
                200,
                {
                    "check_runs": [
                        {
                            "name": "campo/check",
                            "status": "completed",
                            "conclusion": "success",
                            "completed_at": "2026-12-16T12:04:00Z",
                        }
                    ]
                },
                {},
            ),
        }
    )
    provider = GitHubProvider(client=client)  # type: ignore[arg-type]
    forge_call = git_host.as_review_wake_call(provider)

    pulls = reconcile.pages(forge_call, "/api/v1/repos/acme/app/pulls?state=open")
    reviews = reconcile.pages(forge_call, "/api/v1/repos/acme/app/pulls/42/reviews")
    checks = reconcile.pages(
        forge_call, f"/api/v1/repos/acme/app/commits/{sha}/statuses"
    )
    verdict = states.classify(
        pulls[0],
        reviews,
        checks,
        states.Policy(reviewer="rev-1", lead="lead-1"),
        datetime(2026, 12, 16, 12, 10, tzinfo=UTC),
    )
    assert verdict.state == states.CHANGES_REQUESTED
    assert verdict.review_id == 99
    assert verdict.login == "bob"

    with pytest.raises(RuntimeError, match="read-only"):
        forge_call("/api/v1/repos/acme/app/pulls", {"title": "x"})


def test_advisory_collect_live_readers_with_github_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import control_plane.clients.paperclip as paperclip_mod

    sha = "e" * 40

    class FakePaperclip:
        def __init__(self, url: str, token: str, timeout: int = 60) -> None:
            del url, token, timeout

        def call(self, path: str) -> Any:
            if "status=done" in path:
                return [{"id": "iss-1", "identifier": "HOST-1", "status": "done"}]
            if "/agents" in path:
                return [{"id": "ag-1", "metadata": {"campoIdentity": "nora"}}]
            if "/comments" in path:
                return [{"body": "Opened PR #5"}]
            return []

    gh_client = FakeJsonClient(
        {
            "/repos/acme/app/pulls/5": Response(
                200,
                {
                    "number": 5,
                    "head": {"sha": sha},
                    "base": {"sha": "f" * 40},
                    "labels": [{"name": "core"}],
                },
                {},
            ),
            "/repos/acme/app/pulls/5/reviews?per_page=100": Response(
                200,
                [
                    {
                        "id": 7,
                        "state": "APPROVED",
                        "commit_id": sha,
                        "user": {"login": "rev"},
                    }
                ],
                {},
            ),
            f"/repos/acme/app/commits/{sha}/status": Response(
                200, {"statuses": []}, {}
            ),
            f"/repos/acme/app/commits/{sha}/check-runs?per_page=100": Response(
                200,
                {
                    "check_runs": [
                        {
                            "name": "campo/check",
                            "status": "completed",
                            "conclusion": "success",
                            "completed_at": "2026-12-16T12:00:00Z",
                        }
                    ]
                },
                {},
            ),
            f"/repos/acme/app/commits/{'f' * 40}/status": Response(
                200, {"statuses": []}, {}
            ),
            f"/repos/acme/app/commits/{'f' * 40}/check-runs?per_page=100": Response(
                200, {"check_runs": []}, {}
            ),
        }
    )

    monkeypatch.setattr(paperclip_mod, "PaperclipClient", FakePaperclip)
    monkeypatch.setattr(
        "control_plane.git_provider.create_provider",
        lambda kind, origin, token, **opts: GitHubProvider(client=gh_client),  # type: ignore[arg-type]
    )

    readers = collect.live_readers(
        collect.LiveSettings(
            "http://127.0.0.1:3100",
            "pc-tok",
            "co-1",
            "acme/app",
            GITHUB_DEFAULT_ORIGIN,
            "gh-tok",
            git_provider="github",
        )
    )
    bundles = collect.collect_bundles(readers)
    assert len(bundles) == 1
    assert bundles[0]["statuses"]["head"] == [
        {
            "context": "campo/check",
            "state": "success",
            "at": "2026-12-16T12:00:00Z",
        }
    ]
