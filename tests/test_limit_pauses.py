"""CAM-832: shared limit parsing and Board-gated native recovery."""

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from control_plane.routing import limits, pauses

NOW = datetime(2026, 12, 9, 8, 0, tzinfo=UTC)
FAILURE = datetime(2026, 12, 9, 4, 51, tzinfo=UTC)
WALL = "HTTP 429: session limit; resets 7:50am (UTC)"


def stamp(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")


def structured(seconds: int) -> str:
    return "HTTP 429: " + json.dumps(
        {"error": {"type": "usage_limit_reached", "resets_at": seconds}}
    )


def failed_run(
    ident: str = "run-limit",
    *,
    issue: str = "issue-1",
    agent: str = "agent-a",
    error: str = WALL,
    finished: datetime = FAILURE,
) -> dict[str, Any]:
    return {
        "id": ident,
        "agentId": agent,
        "issueId": issue,
        "status": "failed",
        "errorCode": limits.GATEWAY_FAILED,
        "error": error,
        "startedAt": stamp(finished - timedelta(seconds=30)),
        "finishedAt": stamp(finished),
        "createdAt": stamp(finished - timedelta(seconds=30)),
    }


def ready_agent() -> dict[str, Any]:
    return {
        "id": "agent-a",
        "status": "idle",
        "pausedAt": None,
        "lifecycleState": "active",
        "metadata": {"campoModel": "m1"},
    }


class PauseDesk:
    def __init__(self, agent: dict[str, Any]) -> None:
        self.agent = agent
        self.writes: list[tuple[str, str]] = []

    def __call__(self, path: str, body: Any = None, method: str | None = None) -> Any:
        del body
        if path.endswith("/pause") and method == "POST":
            self.writes.append(("pause", self.agent["id"]))
            self.agent["status"] = "paused"
            self.agent["pausedAt"] = stamp(NOW)
            return {}
        if path.endswith("/resume") and method == "POST":
            self.writes.append(("resume", self.agent["id"]))
            self.agent["status"] = "idle"
            self.agent["pausedAt"] = None
            return {}
        if path == f"/api/agents/{self.agent['id']}" and method == "PATCH":
            # The caller's metadata patch is handled by the small wrapper below.
            return self.agent
        return self.agent


class MetadataPauseDesk(PauseDesk):
    def __call__(self, path: str, body: Any = None, method: str | None = None) -> Any:
        if method == "PATCH" and path == f"/api/agents/{self.agent['id']}":
            self.agent["metadata"] = body["metadata"]
            self.writes.append(("metadata", self.agent["id"]))
            return self.agent
        return super().__call__(path, body, method)


def test_run_and_agent_use_the_same_wall_clock_parser() -> None:
    run = failed_run()
    agent = ready_agent()
    agent.update(
        status="error",
        errorReason=WALL,
        errorAt=stamp(FAILURE),
        lastRun={"id": run["id"], "issueId": run["issueId"]},
    )
    from_run = limits.classify_run(run)
    from_agent = limits.classify_agent(agent)
    assert from_run is not None
    assert from_agent is not None
    assert from_run.kind == from_agent.kind == limits.PROVIDER_429
    assert (
        from_run.reset == from_agent.reset == datetime(2026, 12, 9, 7, 50, tzinfo=UTC)
    )
    assert from_agent.source_run_id == run["id"]
    assert from_agent.issue_id == run["issueId"]


@pytest.mark.parametrize("multiplier", [1, 1000])
def test_structured_seconds_and_milliseconds_have_one_reset(multiplier: int) -> None:
    reset = int(datetime(2026, 12, 9, 7, 50, tzinfo=UTC).timestamp()) * multiplier
    hit = limits.classify_run(failed_run(error=structured(reset)))
    assert hit is not None
    assert hit.reset == datetime(2026, 12, 9, 7, 50, tzinfo=UTC)


def test_run_aware_stale_metadata_is_repaired() -> None:
    agent = ready_agent()
    agent["metadata"][pauses.PAUSE_REASON] = pauses.MODEL_UNAVAILABLE
    agent["metadata"][pauses.RESUMES_AT] = stamp(NOW - timedelta(hours=1))
    desk = MetadataPauseDesk(agent)
    pauses.reconcile_pauses(desk, [agent], NOW, runs=[])
    assert pauses.pause_reason(agent) == ""
    assert pauses.RESUMES_AT not in agent["metadata"]
    assert ("metadata", "agent-a") in desk.writes


def test_future_pause_is_not_resumed_early() -> None:
    agent = ready_agent()
    agent.update(
        status="paused",
        pausedAt=stamp(NOW),
        metadata={
            pauses.PAUSE_REASON: pauses.QUOTA,
            pauses.RESUMES_AT: stamp(NOW + timedelta(hours=1)),
        },
    )
    desk = MetadataPauseDesk(agent)
    assert pauses.reconcile_pauses(desk, [agent], NOW, runs=[]) == {}
    assert desk.agent["status"] == "paused"
    assert not [kind for kind, _ in desk.writes if kind == "resume"]
