"""Health-aware auto-pause and auto-resume for pooled agents.

Provider limits and local model outages use the same native pause/metadata
sequence. Manual pauses are preserved. A quota pause stores only identifiers
and the provider reset, never the provider's raw error text.
"""

from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from control_plane.routing import availability, limits

Call = Callable[..., Any]

MODEL = availability.MODEL
PAUSE_REASON = "campoPauseReason"
RESUMES_AT = "campoResumesAt"
LIMIT_RUN_ID = "campoLimitRunId"
# When the failure behind the last quota pause happened. Written with the pause
# and never removed, so that one failure cannot pause the agent a second time.
FAILED_AT = "campoLimitFailedAt"
QUOTA = "quota"
MANUAL = "manual"
MODEL_UNAVAILABLE = "model_unavailable"
# Local model health may pause running members; quota pauses deliberately do
# not cancel a live run.
ACTIVE = ("idle", "running", "error")
# Paperclip lifecycle transitions are asynchronous: `POST /pause` moves an
# agent through `pausing` to `paused`, and `POST /resume` through `resuming`
# to `verifying` and then ready. Resuming while `lifecycleState` is still
# transitional can strand the agent at status="paused",
# lifecycleState="pausing", pauseReason=None, so due_resumes() and
# model_resumes() defer to the next tick and let Paperclip settle into
# "paused" first. Retest live Paperclip pause/resume and
# tests/test_model_health_availability.py before changing this set.
TRANSITIONAL_LIFECYCLE = ("pausing", "resuming", "verifying")
USAGE_LIMIT = limits.USAGE_LIMIT
RESETS_AT = limits.RESETS_AT


@dataclass(frozen=True)
class QuotaPause:
    """A member that should enter (or already be in) a timed quota window."""

    agent: str
    resumes_at: datetime
    reason: str = QUOTA
    run_id: str | None = None
    failed_at: datetime | None = None


def parse_resets_at(text: str) -> datetime | None:
    """Compatibility wrapper for the shared structured reset parser."""
    return limits.structured_reset(text)


def pause_reason(agent: Mapping[str, Any]) -> str:
    reason = (agent.get("metadata") or {}).get(PAUSE_REASON)
    return reason if reason in (QUOTA, MANUAL, MODEL_UNAVAILABLE) else ""


def resumes_at(agent: Mapping[str, Any]) -> datetime | None:
    return availability.moment((agent.get("metadata") or {}).get(RESUMES_AT))


def _latest_run_hits(
    runs: Iterable[Mapping[str, Any]],
) -> tuple[dict[str, limits.Hit], dict[str, Mapping[str, Any]]]:
    latest: dict[str, Mapping[str, Any]] = {}
    for run in sorted(runs, key=availability.when):
        who = run.get("agentId")
        if who:
            latest[str(who)] = run
    hits: dict[str, limits.Hit] = {}
    for who, run in latest.items():
        if (hit := limits.classify_run(run)) is not None:
            hits[who] = hit
    return hits, latest


def _own_hit(
    agent: Mapping[str, Any], runs: Iterable[Mapping[str, Any]]
) -> limits.Hit | None:
    """Classify errorReason, dated by the failed run that reported it."""
    reason = str(agent.get("errorReason") or "").strip().removesuffix("…")
    if not reason:
        return None
    times = [
        when
        for run in runs
        if str(run.get("agentId")) == str(agent["id"])
        and run.get("status") == "failed"
        and str(run.get("error") or "").strip().startswith(reason)
        and (when := limits.moment(run.get("finishedAt") or run.get("startedAt")))
    ]
    return limits.classify_agent(agent, max(times, default=None))


def _already_handled(agent: Mapping[str, Any], hit: limits.Hit) -> bool:
    handled = availability.moment((agent.get("metadata") or {}).get(FAILED_AT))
    return (
        handled is not None
        and hit.observed_at is not None
        and hit.observed_at <= handled
    )


def quota_pauses(  # noqa: C901 -- native pause and group recovery rules
    agents: Iterable[Mapping[str, Any]],
    now: datetime,
    runs: Iterable[Mapping[str, Any]] = (),
    agent_groups: Mapping[str, str] | None = None,
) -> list[QuotaPause]:
    """Return error/idle members whose provider-named reset is still ahead.

    A past reset never pauses: errorReason outlives resume, so it would pause
    and resume on every tick. ``elapsed_errors`` recovers agents in ``error``.
    """
    rows = list(agents)
    run_rows = list(runs)
    run_hits, latest = _latest_run_hits(run_rows)
    group_hits: dict[str, limits.Hit] = {}
    if agent_groups:
        for who, run_hit in run_hits.items():
            group = agent_groups.get(who)
            if group is None:
                continue
            previous = group_hits.get(group)
            if previous is None or (
                run_hit.reset is not None
                and (previous.reset is None or run_hit.reset > previous.reset)
            ):
                group_hits[group] = run_hit
    out: list[QuotaPause] = []
    for agent in rows:
        who = str(agent["id"])
        if agent.get("pausedAt") or agent.get("status") not in {"error", "idle"}:
            continue
        if pause_reason(agent):
            # A settled agent with Campo-owned metadata is repaired by the
            # run-aware path above; legacy direct calls leave it untouched.
            continue
        hit = _own_hit(agent, run_rows) or run_hits.get(who)
        if hit is None and agent_groups:
            hit = group_hits.get(agent_groups.get(who, ""))
        # An idle member with only a heartbeat failure is already handled by
        # the cooldown ledger.
        if agent.get("status") == "idle" and not agent.get("errorReason"):
            continue
        if hit is None or hit.kind != limits.PROVIDER_429 or hit.reset is None:
            continue
        # A newer successful run means this is no longer the agent's current
        # absence, even if an older failure is still in the lookback.
        current = latest.get(who)
        if (
            current is not None
            and current.get("status") == "succeeded"
            and hit.observed_at is not None
            and availability.when(current) > hit.observed_at
        ):
            continue
        if hit.reset <= now or _already_handled(agent, hit):
            continue
        # The agent's own stamp can trail the run that reported the failure.
        seen = (hit.observed_at, availability.moment(agent.get("lastHeartbeatAt")))
        failed_at = max((when for when in seen if when), default=None)
        out.append(QuotaPause(who, hit.reset, QUOTA, hit.source_run_id, failed_at))
    return out


def elapsed_errors(
    agents: Iterable[Mapping[str, Any]],
    now: datetime,
    runs: Iterable[Mapping[str, Any]] = (),
) -> list[str]:
    """Agents still in ``error`` for their own provider limit, now reset."""
    run_rows = list(runs)
    run_hits, _ = _latest_run_hits(run_rows)
    out: list[str] = []
    for agent in agents:
        if (
            agent.get("pausedAt")
            or agent.get("status") != "error"
            or agent.get("lifecycleState") in TRANSITIONAL_LIFECYCLE
            or pause_reason(agent)
        ):
            continue
        # An unrelated errorReason is not ours to clear, whatever older runs say.
        hit = (
            _own_hit(agent, run_rows)
            if agent.get("errorReason")
            else run_hits.get(str(agent["id"]))
        )
        if (
            hit is not None
            and hit.kind == limits.PROVIDER_429
            and hit.reset is not None
            and hit.reset <= now
        ):
            out.append(str(agent["id"]))
    return out


def due_resumes(agents: Iterable[Mapping[str, Any]], now: datetime) -> list[str]:
    """Resume settled quota pauses only after their known reset."""
    out: list[str] = []
    for agent in agents:
        if (
            pause_reason(agent) != QUOTA
            or agent.get("status") not in {"paused"}
            or agent.get("lifecycleState") in TRANSITIONAL_LIFECYCLE
        ):
            continue
        when = resumes_at(agent)
        if when is not None and now >= when:
            out.append(str(agent["id"]))
    return out


def model_pauses(
    agents: Iterable[Mapping[str, Any]],
    local: Mapping[str, str],
    probe: Callable[[str], bool],
) -> list[str]:
    down: dict[str, bool] = {}
    out: list[str] = []
    for agent in agents:
        if agent.get("pausedAt") or agent.get("status") not in ACTIVE:
            continue
        if pause_reason(agent):
            continue
        model = (agent.get("metadata") or {}).get(MODEL)
        url = local.get(model) if isinstance(model, str) else None
        if url is None:
            continue
        if url not in down:
            down[url] = not probe(url)
        if down[url]:
            out.append(str(agent["id"]))
    return out


def model_resumes(
    agents: Iterable[Mapping[str, Any]],
    local: Mapping[str, str],
    probe: Callable[[str], bool],
) -> list[str]:
    up: dict[str, bool] = {}
    out: list[str] = []
    for agent in agents:
        if (
            pause_reason(agent) != MODEL_UNAVAILABLE
            or agent.get("status") != "paused"
            or agent.get("lifecycleState") in TRANSITIONAL_LIFECYCLE
        ):
            continue
        model = (agent.get("metadata") or {}).get(MODEL)
        url = local.get(model) if isinstance(model, str) else None
        if url is None:
            continue
        if url not in up:
            up[url] = probe(url)
        if up[url]:
            out.append(str(agent["id"]))
    return out


def _stale(agent: Mapping[str, Any]) -> bool:
    return bool(
        not agent.get("pausedAt")
        and agent.get("status") in {"error", "idle"}
        and agent.get("lifecycleState") not in TRANSITIONAL_LIFECYCLE
        and pause_reason(agent) in {QUOTA, MODEL_UNAVAILABLE}
    )


def _stamp(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")


def _clear_stale(api: Call, agent: dict[str, Any]) -> None:
    metadata = dict(agent.get("metadata") or {})
    for key in (PAUSE_REASON, RESUMES_AT, LIMIT_RUN_ID):
        metadata.pop(key, None)
    api(f"/api/agents/{agent['id']}", {"metadata": metadata}, "PATCH")
    agent["metadata"] = metadata


def reconcile_pauses(  # noqa: C901, PLR0913 -- routing inputs and recovery rules
    api: Call,
    agents: Sequence[Mapping[str, Any]],
    now: datetime,
    local: Mapping[str, str] | None = None,
    probe: Callable[[str], bool] | None = None,
    runs: Iterable[Mapping[str, Any]] | None = None,
    agent_groups: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Reconcile native pauses, resumes, and stale Campo-owned metadata.

    ``runs=None`` is the legacy model-health-only call. The run-aware router
    passes a ledger (including an empty one), which enables stale metadata
    repair without changing that existing direct-call contract.
    """
    done: dict[str, str] = {}
    run_rows = list(runs) if runs is not None else []
    by_id = {
        str(agent["id"]): {**agent, "metadata": dict(agent.get("metadata") or {})}
        for agent in agents
    }
    for agent in by_id.values():
        if runs is None or not _stale(agent):
            continue
        try:
            _clear_stale(api, agent)
        except Exception as error:
            done[str(agent["id"])] = f"failed: {error}"
    current = list(by_id.values())
    cached_probe: Callable[[str], bool] | None = None
    if local is not None and probe is not None:
        seen: dict[str, bool] = {}

        def _cached(url: str) -> bool:
            if url not in seen:
                seen[url] = probe(url)
            return seen[url]

        cached_probe = _cached
    for who in elapsed_errors(current, now, run_rows):
        try:
            api(f"/api/agents/{who}/clear-error", method="POST")
            by_id[who].update(status="idle", errorReason=None)
            done[who] = "cleared"
        except Exception as error:
            done[who] = f"failed: {error}"
    for pause in quota_pauses(current, now, run_rows, agent_groups):
        _apply(
            api,
            by_id,
            pause.agent,
            done,
            "pause",
            pause.resumes_at,
            pause.run_id,
            QUOTA,
            pause.failed_at,
        )
    if local is not None and cached_probe is not None:
        for who in model_pauses(current, local, cached_probe):
            _apply(api, by_id, who, done, "pause", None)
    for who in due_resumes(current, now):
        _apply(api, by_id, who, done, "resume", None)
    if local is not None and cached_probe is not None:
        for who in model_resumes(current, local, cached_probe):
            _apply(api, by_id, who, done, "resume", None)
    return done


def _apply(  # noqa: PLR0913 -- one native action and its optional audit fields
    api: Call,
    by_id: Mapping[str, dict[str, Any]],
    who: str,
    done: dict[str, str],
    action: str,
    when: datetime | None,
    run_id: str | None = None,
    reason: str | None = None,
    failed_at: datetime | None = None,
) -> None:
    if done.get(who) in {"paused", "resumed"} or done.get(who, "").startswith("failed"):
        return
    try:
        if action == "pause":
            _write_pause(api, by_id[who], when, run_id, reason, failed_at)
        else:
            _clear_pause(api, by_id[who])
        done[who] = action + "d"
    except Exception as error:
        done[who] = f"failed: {error}"


def _write_pause(  # noqa: PLR0913 -- one pause and its audit fields
    api: Call,
    agent: dict[str, Any],
    when: datetime | None,
    run_id: str | None = None,
    reason: str | None = None,
    failed_at: datetime | None = None,
) -> None:
    api(f"/api/agents/{agent['id']}/pause", method="POST")
    metadata = dict(agent.get("metadata") or {})
    metadata[PAUSE_REASON] = reason or (
        QUOTA if when is not None else MODEL_UNAVAILABLE
    )
    if when is not None:
        metadata[RESUMES_AT] = _stamp(when)
    else:
        metadata.pop(RESUMES_AT, None)
    if run_id:
        metadata[LIMIT_RUN_ID] = run_id
    else:
        metadata.pop(LIMIT_RUN_ID, None)
    if failed_at is not None:
        metadata[FAILED_AT] = _stamp(failed_at)
    try:
        api(f"/api/agents/{agent['id']}", {"metadata": metadata}, "PATCH")
    except Exception:
        with suppress(Exception):
            api(f"/api/agents/{agent['id']}/resume", method="POST")
        raise
    agent["metadata"] = metadata


def _clear_pause(api: Call, agent: dict[str, Any]) -> None:
    after = api(f"/api/agents/{agent['id']}/resume", method="POST")
    # Paperclip answers 200 and changes nothing for a paused agent whose
    # lifecycleState is already "ready". Keep the pause record and say so.
    if (
        isinstance(after, Mapping)
        and after.get("status") == "paused"
        and after.get("lifecycleState") not in TRANSITIONAL_LIFECYCLE
    ):
        raise RuntimeError(
            "resume had no effect: the agent is still paused "
            f"(lifecycleState={after.get('lifecycleState')}, "
            f"pauseReason={after.get('pauseReason')})"
        )
    metadata = dict(agent.get("metadata") or {})
    for key in (PAUSE_REASON, RESUMES_AT, LIMIT_RUN_ID):
        metadata.pop(key, None)
    api(f"/api/agents/{agent['id']}", {"metadata": metadata}, "PATCH")
    agent["metadata"] = metadata
