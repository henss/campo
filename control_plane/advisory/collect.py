"""Live sandbox collector: assemble scorecard bundles from Paperclip and Forgejo.

Reads a running Campo sandbox's Paperclip issues, heartbeat runs and agents and
the matching Forgejo pull requests, reviews and commit statuses, then emits the
exact bundle list that `control_plane.advisory.scorecard.aggregate` consumes.
Every network read goes through an injected callable, so unit tests supply fakes
and never open a socket. Tokens come from the environment or a file and are never
logged.
"""

import argparse
import json
import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from control_plane.advisory.scorecard import aggregate, render_table
from control_plane.advisory.trace import _moment

Row = dict[str, Any]
# The operator points the collector at one repository, so every linked pull
# request is read from it. A bundle with no pull request still contributes its
# runs; only finalized deliveries need Forgejo evidence.
DEFAULT_REPO = "campo-team/campo"
# A sandbox can hold 500+ issues, and an unfiltered `/issues` read on one times
# out. The collector therefore always pages with an explicit status filter and a
# hard page cap: each page asks for PAGE_LIMIT rows and MAX_PAGES bounds the walk
# so a misbehaving server fails loudly instead of looping. Retest against a 500+
# issue sandbox before raising either bound.
PAGE_LIMIT = 100
MAX_PAGES = 100
# Paperclip stamps runs, comments and issues in RFC 3339 with a trailing Z.
_RFC3339 = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z$")
# A comment that opens or references the task's pull request, e.g. "PR #117".
_PR_LINK = re.compile(r"(?:pull request|PR)\s+#(\d+)", re.IGNORECASE)


@dataclass(frozen=True)
class Readers:
    """The injected callables that read one sandbox; fakes replace these in tests."""

    list_issues: Callable[[int, int], Any]
    list_agents: Callable[[int, int], Any]
    list_runs: Callable[[int, int], Any]
    list_comments: Callable[[str, int, int], Any]
    get_pull: Callable[[int], Any]
    list_reviews: Callable[[int, int, int], Any]
    get_status: Callable[[str], Any]


def _rfc3339(value: Any) -> str | None:
    """Normalize a Paperclip timestamp to the RFC 3339 Z form the schema wants."""
    return value if isinstance(value, str) and _RFC3339.match(value) else None


def _paginate(
    fetch: Callable[[int, int], Any], limit: int, max_pages: int
) -> list[Row]:
    """Walk `fetch(page, limit)` until a short or empty page, bounded by max_pages."""
    items: list[Row] = []
    for page in range(1, max_pages + 1):
        batch = fetch(page, limit)
        if not isinstance(batch, list):
            raise ValueError("page response must be a list")
        items.extend(row for row in batch if isinstance(row, dict))
        if len(batch) < limit:
            return items
    raise ValueError("page cap exceeded before the collection ended")


def _agents_by_id(agents: list[Any]) -> Row:
    """Map agent id to the metadata the scorecard reads (identity, role, model)."""
    result: Row = {}
    for agent in agents:
        if not isinstance(agent, dict):
            raise ValueError("agent must be an object")
        identifier = agent.get("id")
        if not isinstance(identifier, str):
            raise ValueError("agent needs a string id")
        metadata = agent.get("metadata")
        source = metadata if isinstance(metadata, dict) else {}
        result[identifier] = {
            "campoIdentity": source.get("campoIdentity"),
            "campoRole": source.get("campoRole"),
            "campoModel": source.get("campoModel"),
            "campoSeniority": source.get("campoSeniority"),
        }
    return result


def _run(raw: Row) -> Row:
    """Project a Paperclip heartbeat run onto the fields the scorecard reads."""
    usage = raw.get("usageJson")
    projected: Row = {
        "agentId": raw.get("agentId"),
        "status": raw.get("status"),
        "errorCode": raw.get("errorCode"),
        "timedOut": raw.get("timedOut"),
        "usageJson": usage if isinstance(usage, dict) else {},
    }
    for key in ("costUsd", "billingMode", "costStatus", "createdAt"):
        if key in raw:
            projected[key] = raw[key]
    for key in ("inputTokens", "outputTokens", "cachedInputTokens"):
        if raw.get(key) is not None:
            projected[key] = raw[key]
    return projected


def _comments_by_issue(
    fetch: Callable[[str, int, int], Any],
    issue_ids: list[str],
    limit: int,
    max_pages: int,
) -> dict[str, list[Row]]:
    grouped: dict[str, list[Row]] = {}
    for identifier in issue_ids:

        def fetch_page(page: int, size: int, i: str = identifier) -> Any:
            return fetch(i, page, size)

        grouped[identifier] = _paginate(fetch_page, limit, max_pages)
    return grouped


def _run_issue_id(raw: Row) -> str | None:
    """Resolve the issue id from top-level, contextSnapshot, or usageJson.ledgerScope."""
    direct = raw.get("issueId")
    if isinstance(direct, str) and direct:
        return direct
    snapshot = raw.get("contextSnapshot")
    if isinstance(snapshot, dict):
        snap_id = snapshot.get("issueId")
        if isinstance(snap_id, str) and snap_id:
            return snap_id
    usage = raw.get("usageJson")
    scope = usage.get("ledgerScope") if isinstance(usage, dict) else None
    if isinstance(scope, dict):
        scope_id = scope.get("issueId")
        if isinstance(scope_id, str) and scope_id:
            return scope_id
    return None


def _runs_by_issue(
    fetch: Callable[[int, int], Any], issue_ids: list[str], limit: int, max_pages: int
) -> dict[str, list[Row]]:
    """Group the bounded run collection by issue id on the client side.

    Paperclip's heartbeat-runs list ignores the issueId filter and page/offset on
    some deployments and repeats the first page, so the collector reads the run
    collection once (bounded by the page cap) and groups it here. A run with no
    issueId, or one outside the collected issues, is dropped. Retest against a
    sandbox whose runs endpoint honors issueId before trusting a per-issue read.
    """
    wanted = set(issue_ids)
    grouped: dict[str, list[Row]] = {identifier: [] for identifier in issue_ids}
    seen_runs: set[str] = set()
    for raw in _paginate(fetch, limit, max_pages):
        run_id = raw.get("id")
        if isinstance(run_id, str):
            if run_id in seen_runs:
                continue
            seen_runs.add(run_id)
        identifier = _run_issue_id(raw)
        if identifier in wanted:
            grouped[identifier].append(_run(raw))
    return grouped


def _pr_number(comments: list[Row]) -> int | None:
    """First pull request number referenced by a task's comments, if any."""
    for comment in comments:
        match = _PR_LINK.search(comment.get("body") or "")
        if match:
            return int(match.group(1))
    return None


def _status_rows(combined: Any) -> list[Row]:
    """Flatten a Forgejo combined-status body into per-context rows with `at`."""
    if not isinstance(combined, dict):
        return []
    return [
        {
            "context": entry.get("context"),
            "state": entry.get("status"),
            "at": entry.get("created_at"),
        }
        for entry in combined.get("statuses") or []
        if isinstance(entry, dict)
    ]


def _bundle(
    issue: Row, children: Row, agents: Row, readers: Readers, paging: Row
) -> Row:
    runs, comments = children["runs"], children["comments"]
    limit, max_pages = paging["limit"], paging["max_pages"]
    bundle: Row = {
        "issue": {
            "identifier": issue.get("identifier"),
            "title": issue.get("title"),
            "status": issue.get("status"),
            "startedAt": _rfc3339(issue.get("startedAt")),
            "completedAt": _rfc3339(issue.get("completedAt")),
        },
        "agents": agents,
        "runs": runs,
        "comments": comments,
    }
    number = _pr_number(comments)
    if number is None:
        return bundle  # runs-only issue: no pull request yet
    pull = readers.get_pull(number)
    if not isinstance(pull, dict):
        raise ValueError("pull response must be an object")
    reviews = _paginate(
        lambda page, size: readers.list_reviews(number, page, size), limit, max_pages
    )
    head = (pull.get("head") or {}).get("sha")
    base = pull.get("merge_base") or (pull.get("base") or {}).get("sha")
    labels = [
        label.get("name")
        for label in pull.get("labels") or []
        if isinstance(label, dict)
    ]
    bundle |= {
        "pull": pull,
        "reviews": reviews,
        "labels": labels,
        "statuses": {
            "head": _status_rows(
                readers.get_status(head) if isinstance(head, str) else None
            ),
            "merge_base": _status_rows(
                readers.get_status(base) if isinstance(base, str) else None
            ),
        },
    }
    return bundle


def collect_bundles(
    readers: Readers, *, limit: int = PAGE_LIMIT, max_pages: int = MAX_PAGES
) -> list[Row]:
    """Assemble scorecard bundles from injected Paperclip and Forgejo readers.

    `readers.list_issues(page, limit)` and `list_agents(page, limit)` page Paperclip
    collections; the caller filters issues to a bounded status set. `list_runs` and
    `list_comments` page one issue's children by id. `get_pull(number)`,
    `list_reviews(number, page, limit)` and `get_status(sha)` read Forgejo.
    """
    issues = _paginate(readers.list_issues, limit, max_pages)
    agents = _agents_by_id(_paginate(readers.list_agents, limit, max_pages))
    issue_ids = [i["id"] for i in issues if isinstance(i.get("id"), str)]
    runs = _runs_by_issue(readers.list_runs, issue_ids, limit, max_pages)
    comments = _comments_by_issue(readers.list_comments, issue_ids, limit, max_pages)
    paging = {"limit": limit, "max_pages": max_pages}
    bundles = []
    for issue in issues:
        identifier = issue.get("id")
        if not isinstance(identifier, str):
            continue
        children = {"runs": runs[identifier], "comments": comments[identifier]}
        bundles.append(_bundle(issue, children, agents, readers, paging))
    return bundles


def read_token(env_var: str, token_file: Path | None) -> str:
    """Resolve a token from a file (preferred) or an environment variable.

    Raises ValueError naming the variable but never its value when neither source
    is set, so a missing credential cannot leak into logs.
    """
    if token_file is not None:
        return token_file.read_text(encoding="utf-8").strip()
    token = os.environ.get(env_var)
    if not token:
        raise ValueError(f"missing credential: set {env_var} or pass a token file")
    return token


def _fresh(rows: Any, seen: set[str]) -> list[Any]:
    """Return rows whose string id has not been seen yet (stops unpaged loops)."""
    if not isinstance(rows, list):
        return []
    fresh = []
    for row in rows:
        rid = row.get("id") if isinstance(row, dict) else None
        if isinstance(rid, str):
            if rid in seen:
                continue
            seen.add(rid)
        fresh.append(row)
    return fresh


def live_readers(settings: "LiveSettings") -> Readers:
    """Build the injected callables that read a live sandbox or host over HTTP.

    Kept apart from `collect_bundles` so the assembly logic stays pure and the one
    place that constructs authenticated clients is easy to audit.
    """
    from control_plane.clients.paperclip import PaperclipClient
    from control_plane.git_provider import create_provider

    # A 500+ issue sandbox can take well over the 15s default to answer one
    # filtered page, so the live client uses a longer timeout than the shared
    # default. Retest against a large sandbox before lowering this.
    paperclip = PaperclipClient(
        settings.paperclip_url, settings.paperclip_token, timeout=60
    )
    provider = create_provider(
        settings.git_provider,
        settings.forgejo_url,
        settings.forgejo_token,
        timeout=60,
    )
    base = f"/api/companies/{settings.company_id}"
    owner, name = settings.repo.split("/", 1)
    # Filter to the bounded terminal-plus-active set so a 500+ issue sandbox never
    # triggers the unfiltered `/issues` read that times out. Track seen ids per
    # collection so deployments that ignore `page=` stop cleanly after page 1.
    statuses = ("done", "in_progress")
    seen_issues: set[str] = set()
    seen_runs: set[str] = set()

    def list_issues(page: int, limit: int) -> Any:
        rows = [
            row
            for status in statuses
            for row in paperclip.call(
                f"{base}/issues?page={page}&limit={limit}&status={status}"
            )
        ]
        return _fresh(rows, seen_issues)

    def list_agents(page: int, limit: int) -> Any:
        del limit  # the agents collection is small and unpaged
        return [] if page > 1 else paperclip.call(f"{base}/agents")

    def list_runs(page: int, limit: int) -> Any:
        rows = paperclip.call(f"{base}/heartbeat-runs?page={page}&limit={limit}")
        return _fresh(rows, seen_runs)

    def list_comments(issue_id: str, page: int, limit: int) -> Any:
        return (
            []
            if page > 1
            else paperclip.call(
                f"/api/issues/{issue_id}/comments?page={page}&limit={limit}"
            )
        )

    def get_pull(number: int) -> Any:
        return provider.get_pull(owner, name, number)

    def list_reviews(number: int, page: int, limit: int) -> Any:
        del limit
        # The Git provider already paginates every page; return [] on page > 1
        # so `_paginate` never duplicates a PR with >= limit reviews.
        return [] if page > 1 else provider.list_reviews(owner, name, number)

    def get_status(sha: str) -> Any:
        return provider.get_combined_status(owner, name, sha)

    return Readers(
        list_issues,
        list_agents,
        list_runs,
        list_comments,
        get_pull,
        list_reviews,
        get_status,
    )


@dataclass(frozen=True)
class LiveSettings:
    """Connection settings for a live read; carries tokens but never logs them."""

    paperclip_url: str
    paperclip_token: str
    company_id: str
    repo: str
    forgejo_url: str
    forgejo_token: str
    git_provider: str = "forgejo"


def _live_parser() -> argparse.ArgumentParser:
    from control_plane.git_provider import supported_providers

    parser = argparse.ArgumentParser(
        prog="campo advisory-scorecard-live",
        description="Collect scorecard bundles from a live sandbox or host.",
    )
    parser.add_argument("--paperclip-url", required=True)
    parser.add_argument(
        "--git-provider", choices=supported_providers(), default="forgejo"
    )
    parser.add_argument("--git-url", "--forgejo-url", dest="forgejo_url")
    parser.add_argument("--company-id", required=True)
    parser.add_argument("--repo", default=DEFAULT_REPO)
    parser.add_argument("--paperclip-token-file", type=Path)
    parser.add_argument(
        "--git-token-file", "--forgejo-token-file", dest="forgejo_token_file", type=Path
    )
    parser.add_argument("--format", choices=("human", "json"), default="human")
    parser.add_argument("--out", type=Path, help="Save the collected JSON bundles")
    parser.add_argument("--as-of", help="Snapshot timestamp with UTC offset")
    return parser


def main(argv: list[str] | None = None) -> None:
    """CLI: read a live sandbox or host and print or save the scorecard.

    Tokens come from PAPERCLIP_API_KEY and CAMPO_FORGEJO_TOKEN (or GITHUB_TOKEN
    when `--git-provider github`) or the token-file flags and are never printed.
    """
    from control_plane.git_provider import GITHUB_DEFAULT_ORIGIN

    parser = _live_parser()
    args = parser.parse_args(argv)
    git_url = args.forgejo_url or (
        GITHUB_DEFAULT_ORIGIN if args.git_provider == "github" else ""
    )
    if not git_url:
        parser.exit(2, "campo advisory scorecard-live: --git-url is required\n")
    token_env = (
        "GITHUB_TOKEN" if args.git_provider == "github" else "CAMPO_FORGEJO_TOKEN"
    )
    try:
        paperclip_token = read_token("PAPERCLIP_API_KEY", args.paperclip_token_file)
        git_token = read_token(token_env, args.forgejo_token_file)
    except ValueError as error:
        parser.exit(2, f"campo advisory scorecard-live: {error}\n")
    except OSError:
        parser.exit(1, "campo advisory scorecard-live: credential_unavailable\n")
    try:
        settings = LiveSettings(
            args.paperclip_url,
            paperclip_token,
            args.company_id,
            args.repo,
            git_url,
            git_token,
            git_provider=args.git_provider,
        )
        bundles = collect_bundles(live_readers(settings))
    except ValueError as error:
        parser.exit(2, f"campo advisory scorecard-live: {error}\n")
    except (OSError, RuntimeError) as error:
        parser.exit(1, f"campo advisory scorecard-live: collection_failed: {error}\n")
    if args.out is not None:
        args.out.write_text(
            json.dumps(bundles, indent=2, sort_keys=True, allow_nan=False) + "\n",
            encoding="utf-8",
        )
    as_of = _moment(args.as_of) if args.as_of else datetime.now(UTC)
    if as_of is None:
        parser.exit(2, "campo advisory scorecard-live: invalid --as-of\n")
    scorecard = aggregate(bundles, as_of=as_of)
    print(
        json.dumps(scorecard, indent=2, sort_keys=True, allow_nan=False)
        if args.format == "json"
        else render_table(scorecard)
    )


if __name__ == "__main__":  # pragma: no cover
    main()
