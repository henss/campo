"""CAM-1154: an old provider limit error must not pause an agent again."""

from datetime import timedelta
from typing import Any

from control_plane.routing import limits, pauses
from tests.test_limit_pauses import (
    NOW,
    WALL,
    MetadataPauseDesk,
    failed_run,
    ready_agent,
    stamp,
    structured,
)

PAST = structured(int((NOW - timedelta(hours=8)).timestamp()))
FUTURE = structured(int((NOW + timedelta(hours=2)).timestamp()))
WEEK_AGO = NOW - timedelta(days=7)


class Desk(MetadataPauseDesk):
    """Paperclip as observed: errorReason survives pause and resume."""

    def __call__(self, path: str, body: Any = None, method: str | None = None) -> Any:
        if path.endswith("/clear-error") and method == "POST":
            self.writes.append(("clear-error", self.agent["id"]))
            self.agent.update(status="idle", errorReason=None)
            return self.agent
        return super().__call__(path, body, method)

    def kinds(self) -> list[str]:
        return [kind for kind, _ in self.writes if kind != "metadata"]


def tick(desk: Desk, runs: list[dict[str, Any]] | None = None) -> dict[str, str]:
    return pauses.reconcile_pauses(desk, [dict(desk.agent)], NOW, runs=runs or [])


def test_stale_error_past_its_reset_does_not_pause() -> None:
    agent = ready_agent()
    agent.update(errorReason=PAST, lastHeartbeatAt=stamp(WEEK_AGO))
    desk = Desk(agent)
    assert tick(desk) == {}
    assert desk.kinds() == []


def test_old_wall_clock_error_ignores_a_recent_metadata_write() -> None:
    agent = ready_agent()
    agent.update(
        errorReason=WALL,
        lastHeartbeatAt=stamp(WEEK_AGO),
        updatedAt=stamp(NOW - timedelta(minutes=3)),
    )
    desk = Desk(agent)
    assert tick(desk) == {}
    assert desk.kinds() == []


def test_failed_run_time_wins_over_a_later_heartbeat_check() -> None:
    agent = ready_agent()
    agent.update(errorReason=WALL, lastHeartbeatAt=stamp(NOW - timedelta(minutes=3)))
    desk = Desk(agent)
    assert tick(desk, [failed_run(finished=WEEK_AGO)]) == {}


def test_updated_at_alone_is_not_a_failure_time() -> None:
    hit = limits.classify_agent(
        {"id": "a", "errorReason": WALL, "updatedAt": stamp(NOW)}
    )
    assert hit is not None
    assert hit.reset is None


def test_two_ticks_do_not_flap_after_the_reset() -> None:
    agent = ready_agent()
    agent.update(
        status="paused",
        pausedAt=stamp(WEEK_AGO),
        errorReason=PAST,
        lastHeartbeatAt=stamp(WEEK_AGO),
    )
    agent["metadata"].update(
        {
            pauses.PAUSE_REASON: pauses.QUOTA,
            pauses.RESUMES_AT: stamp(NOW - timedelta(minutes=1)),
        }
    )
    desk = Desk(agent)
    run = failed_run(error=PAST, finished=WEEK_AGO)
    assert tick(desk, [run]) == {"agent-a": "resumed"}
    assert tick(desk, [run]) == {}
    assert tick(desk, [run]) == {}
    assert desk.kinds() == ["resume"]


def test_errored_agent_past_its_reset_is_cleared_not_paused() -> None:
    agent = ready_agent()
    agent.update(status="error", errorReason=PAST, lastHeartbeatAt=stamp(WEEK_AGO))
    desk = Desk(agent)
    assert tick(desk) == {"agent-a": "cleared"}
    assert tick(desk) == {}
    assert desk.kinds() == ["clear-error"]
    assert desk.agent["status"] == "idle"


def test_unrelated_error_is_left_alone() -> None:
    agent = ready_agent()
    agent.update(status="error", errorReason="workspace checkout failed")
    desk = Desk(agent)
    assert tick(desk, [failed_run(error=PAST, finished=WEEK_AGO)]) == {}
    assert desk.kinds() == []


def paused_for_limit() -> tuple[Desk, list[dict[str, Any]]]:
    """An agent Campo paused itself, for a failure that reset is still ahead of."""
    agent = ready_agent()
    agent.update(status="error", errorReason=FUTURE)
    desk = Desk(agent)
    runs = [failed_run(error=FUTURE, finished=NOW - timedelta(minutes=5))]
    assert tick(desk, runs) == {"agent-a": "paused"}
    desk.writes.clear()
    return desk, runs


def operator_resume(desk: Desk, status: str = "idle") -> None:
    desk.agent.update(status=status, pausedAt=None)


def test_a_manual_resume_before_the_reset_stays_resumed() -> None:
    desk, runs = paused_for_limit()
    operator_resume(desk)
    assert tick(desk, runs) == {}
    assert tick(desk, runs) == {}
    assert desk.kinds() == []


def test_a_resume_holds_after_the_failed_run_leaves_the_lookback() -> None:
    # Paperclip stamps lastHeartbeatAt just after the run's finishedAt.
    finished = NOW - timedelta(minutes=5)
    agent = ready_agent()
    agent.update(
        status="error",
        errorReason=FUTURE,
        lastHeartbeatAt=stamp(finished + timedelta(seconds=1)),
    )
    desk = Desk(agent)
    assert tick(desk, [failed_run(error=FUTURE, finished=finished)]) == {
        "agent-a": "paused"
    }
    operator_resume(desk)
    assert tick(desk, []) == {}


def test_a_new_limit_hit_after_an_early_resume_pauses_before_any_tick() -> None:
    desk, runs = paused_for_limit()
    operator_resume(desk, status="error")
    runs.append(failed_run("run-2", error=FUTURE, finished=NOW - timedelta(minutes=1)))
    assert tick(desk, runs) == {"agent-a": "paused"}


class FailingPatchDesk(Desk):
    fail_patch = False

    def __call__(self, path: str, body: Any = None, method: str | None = None) -> Any:
        if self.fail_patch and method == "PATCH":
            raise RuntimeError("patch failed")
        return super().__call__(path, body, method)


def test_a_new_limit_hit_pauses_when_the_resume_metadata_patch_failed() -> None:
    agent = ready_agent()
    agent.update(status="error", errorReason=PAST)
    desk = FailingPatchDesk(agent)
    old = failed_run(error=PAST, finished=NOW - timedelta(hours=9))
    agent["status"] = "paused"
    agent["pausedAt"] = stamp(NOW - timedelta(hours=9))
    agent["metadata"].update(
        {
            pauses.PAUSE_REASON: pauses.QUOTA,
            pauses.RESUMES_AT: stamp(NOW - timedelta(hours=8)),
            pauses.FAILED_AT: stamp(NOW - timedelta(hours=9)),
        }
    )
    desk.fail_patch = True
    assert tick(desk, [old])["agent-a"].startswith("failed")
    desk.fail_patch = False
    desk.agent.update(status="error", errorReason=FUTURE)
    new = failed_run("run-2", error=FUTURE, finished=NOW - timedelta(minutes=1))
    assert tick(desk, [old, new]) == {"agent-a": "paused"}


def test_a_fresh_failure_after_a_handled_one_still_pauses() -> None:
    agent = ready_agent()
    agent.update(status="error", errorReason=FUTURE)
    agent["metadata"][pauses.FAILED_AT] = stamp(NOW - timedelta(hours=1))
    desk = Desk(agent)
    run = failed_run(error=FUTURE, finished=NOW - timedelta(minutes=2))
    assert tick(desk, [run]) == {"agent-a": "paused"}


class StaysPausedDesk(Desk):
    """Paperclip answers 200 to resume but keeps a paused+ready agent paused."""

    def __call__(self, path: str, body: Any = None, method: str | None = None) -> Any:
        if path.endswith("/resume") and method == "POST":
            self.writes.append(("resume", self.agent["id"]))
            return dict(self.agent)
        return super().__call__(path, body, method)


def test_paused_ready_resume_reports_why_and_keeps_the_pause_record() -> None:
    agent = ready_agent()
    agent.update(status="paused", pausedAt=stamp(WEEK_AGO), lifecycleState="ready")
    agent["metadata"].update(
        {
            pauses.PAUSE_REASON: pauses.QUOTA,
            pauses.RESUMES_AT: stamp(NOW - timedelta(minutes=1)),
        }
    )
    desk = StaysPausedDesk(agent)
    result = tick(desk)["agent-a"]
    assert result.startswith("failed: resume had no effect: the agent is still paused")
    assert "lifecycleState=ready" in result
    assert pauses.pause_reason(desk.agent) == pauses.QUOTA


def test_manual_pause_is_never_touched() -> None:
    agent = ready_agent()
    agent.update(status="paused", pausedAt=stamp(WEEK_AGO), lifecycleState="ready")
    agent["errorReason"] = PAST
    desk = Desk(agent)
    assert tick(desk) == {}
    assert desk.writes == []
