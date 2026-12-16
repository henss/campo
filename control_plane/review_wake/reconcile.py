"""Drive every open pull request past review with one stateless check.

The check reads Forgejo and writes Paperclip. It keeps no state of its own: the
pull request, its reviews and the Paperclip issues it created earlier hold
everything, so a scheduled run, a lead's heartbeat or a later webhook can all
call it and get the same result.

Each open pull request head is in exactly one delivery state (see ``states``)
and the matching rule runs:

``needs-review``
    No live verdict from anyone but the author covers the head. Ensure the
    review task for the head, assigned to an eligible reviewer.
``changes-requested``
    The newest live verdict on the head asks for changes. Hand the tracker to
    the author, which wakes them, and say which review asked.
``stale-approval``
    The author holds verdicts on older commits but nothing covers the head, so
    the approval no longer reaches it. Treat the head as needing review, and
    close the task for the superseded head.
``approved``
    The newest live verdict on the head approves it. Report who lands it on the tracker.
    This check never merges; landing is `campo-merge`'s job and stays behind the
    owner's opt-in.
``stalled``
    A head is still waiting after ``--sla-hours`` of no Forgejo activity, so
    nudge once; after twice that, escalate to the lead once.

Comments coalesce on a marker in their body, so a task that stays blocked does
not collect one comment per run.
"""

import argparse
import json
import os
import sys
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from control_plane.git_provider import supported_providers
from control_plane.identity_score import FILENAME
from control_plane.review_wake import (
    board,
    git_host,
    landing,
    merge,
    pool,
    routing,
    states,
)
from control_plane.review_wake.auth import Call as Call
from control_plane.review_wake.auth import http as http
from control_plane.review_wake.auth import paperclip_from_env as paperclip_from_env
from control_plane.review_wake.landing import Mode as LandingMode
from control_plane.routing import router

# Forgejo caps a page at 50 by default. Paging stops at the first short page.
PAGE = 50
FAILED = "failed"
# The action reported when the agent that must act is cooling: nothing was woken.
WAITING = "waiting"
# The longest a head may wait for its next action before the loop chases it.
SLA_HOURS = 24.0


@dataclass(frozen=True)
class Target:  # pylint: disable=too-many-instance-attributes
    """One Forgejo repository paired with one Paperclip project."""

    slug: str
    company_id: str
    project_id: str
    reviewer_pool: str
    lead: str = ""
    sla_hours: float = SLA_HOURS
    # Built once per pass from Paperclip (`pool.build`); never configured.
    roster: pool.Roster | None = field(default=None, compare=False)
    landing: LandingMode = field(default_factory=LandingMode)

    @property
    def owner(self) -> str:
        """The repository owner half of the slug."""
        return self.slug.partition("/")[0]

    @property
    def repo(self) -> str:
        """The repository name half of the slug."""
        return self.slug.partition("/")[2]


def pages(forge: Call, path: str) -> list[dict[str, Any]]:
    """Every row of a Forgejo list route, one page at a time.

    The read ends on the first empty page, the only end the server itself states:
    `limit` is a request, and Forgejo caps a page at its own `MAX_RESPONSE_ITEMS`,
    so a page shorter than the requested limit may just be clamped and must not end
    the read. CAM-82's `control_plane.clients.forgejo.paginate` states the same rule from
    the Link headers; migrating this helper onto it is follow-up work.
    """
    rows: list[dict[str, Any]] = []
    # Safety bound (~50k items) against a misbehaving server returning full pages
    # forever. Fail loudly if reached instead of silently skipping PRs; if a repository
    # legitimately exceeds this, raise the cap or follow Link headers and test it.
    for page in range(1, 1000):
        batch = forge(
            f"{path}{'&' if '?' in path else '?'}"
            + urlencode({"page": page, "limit": PAGE})
        )
        if not batch:
            return rows
        rows += batch
    raise RuntimeError(f"GET {path} exceeded 1000-page safety limit")


def reviewer(pull: dict[str, Any], target: Target) -> str:
    """The agent that should review this head, or "" when none can now."""
    return routing.choose(pull, target.roster).agent


def _lead(target: Target) -> str:
    """The configured lead, or the best reviewer, for stalled heads."""
    if target.lead:
        return target.lead
    roster = target.roster
    return roster.ranked[0] if roster and roster.ranked else ""


def wake(paperclip: Call, target: Target, pull: dict[str, Any], head: str) -> str:
    """Create the review task for this head, or reopen it if it closed unactioned."""
    where = board.tracker(paperclip, target, pull)
    return _review(paperclip, target, board.Head(pull, head, where))


def _review(paperclip: Call, target: Target, task: board.Head) -> str:
    """Open the head's review task for an available pool member, or wait for one."""
    choice = routing.choose(task.pull, target.roster)
    if choice.agent:
        action, _ = board.provide(paperclip, target, task, choice.agent)
        return action
    if not choice.waiting:
        raise RuntimeError(
            f"no eligible reviewer: pool {target.reviewer_pool} has no member "
            "besides the author of this pull request"
        )
    board.comment_once(
        paperclip,
        task.where["id"],
        f"No reviewer is available in pool `{target.reviewer_pool}`; the review of "
        f"`{task.head}` waits until a member is. Skipped: " + "; ".join(choice.waiting),
        task.stamp("review-wait"),
    )
    return WAITING


def _author_cooling(  # noqa: PLR0913 -- one wait comment's parts
    paperclip: Call,
    roster: pool.Roster | None,
    task: board.Head,
    author: str,
    note: str,
    mark: str,
) -> bool:
    """Hold the head while its author is cooling: the fix is that identity's."""
    why = roster.cooling(author) if roster else ""
    if not why:
        return False
    board.comment_once(
        paperclip,
        task.where["id"],
        f"{note}\n\nThe author is not available ({why}). Nobody is woken: the "
        "fix stays with that identity and resumes when it is available.",
        task.stamp(mark),
    )
    return True


def _changes_requested(
    paperclip: Call,
    task: board.Head,
    verdict: states.Verdict,
    roster: pool.Roster | None = None,
) -> str:
    """Wake the author, pinned to the review that asked for the changes."""
    head = task.head
    author = board.author_agent(task.pull)
    note = (
        f"Changes requested on `{head}` by review "
        f"`{verdict.review_id}` from `{verdict.login}`. Push to the branch: the "
        "reviewer then reviews the new head."
    )
    if not author:
        # A human author cannot be woken through Paperclip, so tell the lead once.
        board.comment_once(
            paperclip, task.where["id"], note, task.stamp("changes-human")
        )
        return states.CHANGES_REQUESTED
    if _author_cooling(paperclip, roster, task, author, note, "changes-wait"):
        return WAITING
    board.assign(paperclip, task.where, author)
    board.comment_once(paperclip, task.where["id"], note, task.stamp("changes"))
    return states.CHANGES_REQUESTED


def _check_failed(
    paperclip: Call,
    task: board.Head,
    verdict: states.Verdict,
    roster: pool.Roster | None = None,
) -> str:
    """An approved head cannot land until `campo/check` is green: wake the author."""
    author = board.author_agent(task.pull)
    note = (
        f"{verdict.reason} Push the fix: a green check on the new head lets "
        "delivery continue."
    )
    if not author:
        # A human author cannot be woken through Paperclip, so tell the lead once.
        board.comment_once(
            paperclip, task.where["id"], note, task.stamp("check-failed-human")
        )
        return states.CHECK_FAILED
    if _author_cooling(paperclip, roster, task, author, note, "check-failed-wait"):
        return WAITING
    board.assign(paperclip, task.where, author)
    board.comment_once(paperclip, task.where["id"], note, task.stamp("check-failed"))
    return states.CHECK_FAILED


def _head_task(paperclip: Call, target: Target, task: board.Head) -> str:
    """The head's own task, so a chase lands where the work is, not on the tracker."""
    want = board.key(task.number, task.head)
    for row in board.for_head(paperclip, target, task.where, task.head):
        if row.get("idempotencyKey") == want:
            return str(row["id"])
    return str(task.where["id"])


def _chase(paperclip: Call, target: Target, task: board.Head, quiet: float) -> str:
    """Chase a head that has been waiting, once per level."""
    number, head = task.number, task.head
    chased = _head_task(paperclip, target, task)
    if quiet >= states.ESCALATE:
        board.assign(paperclip, task.where, _lead(target))
        board.comment_once(
            paperclip,
            chased,
            f"`{number}` has waited {quiet:.0f} SLAs at `{head}` with no "
            "Forgejo activity. Escalated to the lead.",
            task.stamp("stall"),
        )
        return "escalated"
    board.comment_once(
        paperclip,
        chased,
        f"`{number}` has waited an SLA at `{head}` with no Forgejo activity. "
        "Still waiting on the next action.",
        task.stamp("nudge"),
    )
    return "nudge"


def _policy(target: Target) -> states.Policy:
    """The delivery policy as the pure classifier wants it."""
    return states.Policy(
        reviewer="",
        fallback="",
        lead=target.lead,
        stall_after=target.sla_hours,
    )


def route_pull(
    paperclip: Call,
    target: Target,
    verdict: states.Verdict,
    now: datetime,
    facts: merge.Facts,
) -> str:
    """Run the rule for this head's verdict and report what was done."""
    pull = facts.pull
    state = verdict.state
    if state == states.DRAFT:
        # A draft gets no new tracker; clear any marker it already has.
        existing = board.find_tracker(
            paperclip, target.company_id, target.project_id, target.slug, pull["number"]
        )
        if existing:
            landing.clear(
                paperclip,
                target.company_id,
                board.Head(pull, states.head_of(pull), existing),
            )
        return states.DRAFT
    where = board.tracker(paperclip, target, pull)
    task = board.Head(pull, states.head_of(pull), where)
    action = state
    if state == states.APPROVED:
        landing.update(paperclip, target, task, facts)
    else:
        landing.clear(paperclip, target.company_id, task)
    if state in (states.NEEDS_REVIEW, states.STALE_APPROVAL):
        action = _review(paperclip, target, task)
    elif state == states.CHANGES_REQUESTED:
        action = _changes_requested(paperclip, task, verdict, target.roster)
    elif state == states.CHECK_FAILED:
        action = _check_failed(paperclip, task, verdict, target.roster)
    _supersede(paperclip, target, task)
    quiet = states.waited(pull, now, target.sla_hours)
    if state in states.QUIET and quiet >= 1:
        # Silence past the window is the more urgent news than the state itself:
        # the head stopped being "waiting for a review" and became a stall.
        action = _chase(paperclip, target, task, quiet)
    return action


def _supersede(paperclip: Call, target: Target, task: board.Head) -> None:
    """Close the tracker's open children for other heads.

    A head's task is found by its title carrying that head's first twelve
    characters. A collision would spare a task for one run, never close the
    wrong one, and twelve characters of a SHA is far past the point where that
    can happen by accident.
    """
    head = task.head
    for child in board.children(paperclip, target, task.where):
        if child.get("status") in states.DONE or head[:12] in str(
            child.get("title") or ""
        ):
            continue
        board.close(
            paperclip, child, f"Superseded by `{head}`.", task.stamp("superseded")
        )


def reconcile(
    forge: Call, paperclip: Call, target: Target, now: datetime | None = None
) -> dict[str, str]:
    """Map every open pull request to the delivery action taken for its head."""
    route = f"/api/v1/repos/{target.owner}/{target.repo}"
    moment = now or datetime.now(UTC)
    # Paperclip has no default review stage, so every project issue without one
    # is patched before the pulls are routed. A board that refuses the list must
    # not cost the pulls their run, so the backfill reports and stands down.
    try:
        ranked = target.roster.ranked if target.roster else ()
        board.backfill(paperclip, target, ranked[0] if ranked else "", target.lead)
    except (RuntimeError, OSError, ValueError) as error:
        print(f"review-wake backfill skipped: {error}", file=sys.stderr)
    done: dict[str, str] = {}
    try:
        landing.sweep(paperclip, target, target.landing.sweep_stamp)
    except (RuntimeError, OSError, ValueError) as error:
        done["landing-sweep"] = f"{FAILED}: {error}"
    for pull in pages(forge, f"{route}/pulls?state=open"):
        head = pull["head"]["sha"]
        key = board.key(pull["number"], head)
        try:
            rows = pages(forge, f"{route}/pulls/{pull['number']}/reviews")
            checks = pages(forge, f"{route}/commits/{head}/statuses")
            verdict = states.classify(pull, rows, checks, _policy(target), moment)
            facts = merge.Facts(pull, rows, checks, [], target.landing.owner_globs)
            if (
                verdict.state == states.APPROVED
                and states.check(checks, head) == "success"
            ):
                facts = landing.facts_for(
                    forge, pages, f"{route}/pulls/{pull['number']}", facts
                )
            done[key] = route_pull(paperclip, target, verdict, moment, facts)
        except (RuntimeError, OSError, ValueError) as error:
            # One bad pull request (HTTP, network/URLError, timeout or JSON) must not
            # delay the others until the next run.
            done[key] = f"{FAILED}: {error}"
    return done


def load_routing(path: str) -> dict[str, Any]:
    """The staged routing settings, which review-wake needs for its reviewer pool."""
    if not path:
        raise ValueError("--reviewer-pool needs --routing (routing must be enabled)")
    with open(path, encoding="utf-8") as handle:
        return dict(json.load(handle))


def roster_for(
    paperclip: Call, target: Target, path: str, now: datetime | None = None
) -> pool.Roster:
    """The reviewer pool's members and availability, from the shared module."""
    return pool.build(
        paperclip, target.company_id, load_routing(path), target.reviewer_pool, now
    )


def route_phase(paperclip: Call, target: Target, path: str) -> dict[str, str]:
    """The router phase: it runs before review-wake and never stops it.

    The routing block is the operator's `routing:` settings, written by apply
    as a JSON file without secrets. An unreadable file or a failing pass is
    reported under `routing` and the review-wake phase still runs.
    """
    if not path:
        return {}
    try:
        routing_config = load_routing(path)
        return router.run(
            paperclip,
            router.Place(target.company_id, target.lead),
            routing_config,
            score_path=Path(path).with_name(FILENAME),
        )
    except Exception as error:
        return {"routing": f"{FAILED}: {error}"}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--git-provider", choices=supported_providers(), default="forgejo"
    )
    parser.add_argument("--git-url", help="Git host API origin")
    parser.add_argument("--forgejo", help="Forgejo origin (alias for --git-url)")
    parser.add_argument("--repository", required=True, help="owner/repo")
    parser.add_argument("--company", required=True)
    parser.add_argument("--project", required=True)
    parser.add_argument(
        "--reviewer-pool",
        required=True,
        help="routing pool (role) whose available members review heads",
    )
    parser.add_argument("--lead", default="", help="agent told about stalled heads")
    parser.add_argument("--landing", choices=("merge", "export"), default="export")
    parser.add_argument(
        "--sandbox", default="<name>", help="sandbox name for the export command"
    )
    parser.add_argument(
        "--owner-gated", default="", help="JSON file listing owner-gated paths"
    )
    parser.add_argument("--landing-sweep-stamp", type=Path)
    parser.add_argument(
        "--sla-hours",
        type=float,
        default=SLA_HOURS,
        help="hours a head may wait before it is chased (0 turns chasing off)",
    )
    parser.add_argument(
        "--routing", default="", help="JSON file with the routing settings"
    )
    args = parser.parse_args()
    target = Target(
        args.repository,
        args.company,
        args.project,
        args.reviewer_pool,
        lead=args.lead,
        sla_hours=args.sla_hours,
        landing=landing.Mode(
            args.landing,
            args.sandbox,
            merge.owner_gated_from(args.owner_gated)
            if args.owner_gated
            else merge.OWNER_GATED,
            args.landing_sweep_stamp,
        ),
    )
    # Tokens come from the environment so they never appear in a command line.
    forge = (
        http(args.forgejo, "token " + os.environ["CAMPO_FORGEJO_TOKEN"])
        if args.git_provider == "forgejo" and args.forgejo and not args.git_url
        else git_host.from_cli_args(args.git_provider, args.git_url, args.forgejo)
    )
    paperclip = paperclip_from_env()
    routed = route_phase(paperclip, target, args.routing)
    try:
        target = replace(target, roster=roster_for(paperclip, target, args.routing))
    except Exception as error:
        # Without the availability facts nobody may be woken: a cooled account
        # would be woken blind. The pass reports it and the next tick retries.
        result = {**routed, "review-wake": f"{FAILED}: {error}"}
        json.dump(result, sys.stdout, indent=2)
        sys.stdout.write("\n")
        sys.exit(1)
    result = {**routed, **reconcile(forge, paperclip, target)}
    json.dump(result, sys.stdout, indent=2)
    sys.stdout.write("\n")
    if any(value.startswith(FAILED) for value in result.values()):
        sys.exit(1)


if __name__ == "__main__":
    main()
