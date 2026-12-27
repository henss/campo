"""Parse provider limit messages without keeping provider error text.

The gateway records two shapes for the same condition: a human-readable
wall-clock reset and a structured ``usage_limit_reached`` payload. This module
is the only place that interprets either shape. Timestamps used for a
wall-clock reset come from the failed run, never from the time Campo happens
to read it.
"""

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

GATEWAY_FAILED = "hermes_gateway_run_failed"
PROVIDER_429 = "provider-429"
CREDIT_402 = "credit-402"
EXTRA_USAGE = "extra-usage"

STATUS_429 = re.compile(r"\b(?:HTTP|status)\s+429\b", re.IGNORECASE)
STATUS_402 = re.compile(r"\b(?:HTTP|status)\s+402\b", re.IGNORECASE)
LIMIT_PHRASE = re.compile(
    r"hit your (?:\w+ )?limit|usage limit|rate limit|quota (?:exceeded|exhausted)",
    re.IGNORECASE,
)
EXTRA_USAGE_RE = re.compile(r"extra[- ]usage", re.IGNORECASE)
PAPERCLIP_API = re.compile(
    r"/api/(?:issues|agents|companies|heartbeat)|paperclip", re.IGNORECASE
)
RESET = re.compile(
    r"resets?\s+(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*([ap]m)\s*(?:\(([^)]+)\))?",
    re.IGNORECASE,
)
USAGE_LIMIT = re.compile(r'"type"\s*:\s*"usage_limit_reached"', re.IGNORECASE)
RESETS_AT = re.compile(
    r'"resets_at"\s*:\s*(?:"([^"]+)"|(-?\d+(?:\.\d+)?))', re.IGNORECASE
)
UTC_NAMES = {"utc", "gmt", "z"}


@dataclass(frozen=True)
class Hit:
    """A normalized provider limit; metadata is identifiers, never error text."""

    kind: str
    reset: datetime | None
    source_run_id: str | None = field(default=None, compare=False)
    agent_id: str | None = field(default=None, compare=False)
    issue_id: str | None = field(default=None, compare=False)
    observed_at: datetime | None = field(default=None, compare=False)


def moment(value: object) -> datetime | None:
    """Return an aware UTC datetime for a Paperclip timestamp."""
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def zone_of(name: str | None) -> Any:
    if not name:
        return None
    name = name.strip()
    if name.lower() in UTC_NAMES:
        return UTC
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return None


def parse_reset(text: str, after: datetime) -> datetime | None:
    """Resolve the next wall-clock reset strictly after the failure time."""
    found = RESET.search(text)
    if not found:
        return None
    hour, minute, meridiem, zone = found.groups()
    if not 1 <= int(hour) <= 12 or (minute and int(minute) > 59):
        return None
    tz = zone_of(zone)
    if tz is None:
        return None
    failure = moment(after) or after
    local = failure.astimezone(tz)
    clock = int(hour) % 12 + (12 if meridiem.lower() == "pm" else 0)
    when = local.replace(hour=clock, minute=int(minute or 0), second=0, microsecond=0)
    # A repeated wall-clock time is ambiguous during a DST transition. Do not
    # guess which occurrence the provider meant.
    if when.replace(fold=0).utcoffset() != when.replace(fold=1).utcoffset():
        return None
    if when <= local:
        when = (when.replace(tzinfo=None) + timedelta(days=1)).replace(tzinfo=tz)
    return when.astimezone(UTC)


def structured_reset(text: str) -> datetime | None:
    """Read a numeric or ISO ``resets_at`` from a usage-limit payload."""
    if not USAGE_LIMIT.search(text):
        return None
    found = RESETS_AT.search(text)
    if not found:
        return None
    quoted, number = found.groups()
    raw = quoted if quoted is not None else number
    if raw is None:
        return None
    result: datetime | None = None
    if raw.isdigit():
        if len(raw) not in (10, 13):
            return None
        seconds = int(raw) / 1000.0 if len(raw) == 13 else float(raw)
        try:
            result = datetime.fromtimestamp(seconds, tz=UTC)
        except (OverflowError, OSError, ValueError):
            return None
    else:
        result = moment(raw)
    if result is None or not 2000 <= result.year <= 2100:
        return None
    return result


def issue_id(record: Mapping[str, Any]) -> str | None:
    """Extract an issue ID from the run shapes used by Paperclip."""
    context = record.get("contextSnapshot")
    nested_issue = context.get("issueId") if isinstance(context, Mapping) else None
    for value in (record.get("issueId"), record.get("nativeIssueId"), nested_issue):
        if value:
            return str(value)
    return None


def _observed(record: Mapping[str, Any], *, agent: bool = False) -> datetime | None:
    keys: tuple[str, ...] = ("finishedAt", "errorAt", "failedAt", "startedAt")
    if agent:
        # Never updatedAt: any metadata write moves it, so an old wall-clock
        # "resets 7:50am" would resolve to a new time in the future.
        keys = ("errorAt", "failedAt", "finishedAt", "startedAt")
    for key in keys:
        if (result := moment(record.get(key))) is not None:
            return result
    for key in ("lastRun", "run", "executionRun"):
        nested = record.get(key)
        if isinstance(nested, Mapping):
            for field_name in keys:
                if (result := moment(nested.get(field_name))) is not None:
                    return result
    # Last resort. Paperclip also moves this on skipped timer checks, so callers
    # pass the failed run's time when the run ledger still has it.
    return moment(record.get("lastHeartbeatAt")) if agent else None


def parse_message(  # noqa: PLR0913 -- run/agent identity and trust inputs
    text: object,
    after: datetime | None = None,
    *,
    run_id: str | None = None,
    agent_id: str | None = field(default=None, compare=False),
    issue: str | None = None,
    agent_error: bool = False,
    gateway_required: bool = False,
) -> Hit | None:
    """Classify one provider message, optionally retaining run identifiers."""
    del agent_error  # The caller selects the run/agent trust policy.
    if not isinstance(text, str) or PAPERCLIP_API.search(text):
        return None
    structured = USAGE_LIMIT.search(text) is not None
    status_429 = STATUS_429.search(text) is not None
    status_402 = STATUS_402.search(text) is not None
    phrase = LIMIT_PHRASE.search(text) is not None
    wall_reset = RESET.search(text) is not None
    extra = EXTRA_USAGE_RE.search(text) is not None
    no_credit = bool(
        re.search(
            r"no credit|insufficient (?:credit|balance)|credit balance", text, re.I
        )
    )
    if status_429 and not structured and not phrase and gateway_required:
        return None
    if status_402:
        kind = CREDIT_402
    elif status_429 or structured or (phrase and wall_reset):
        kind = PROVIDER_429
    elif no_credit:
        kind = CREDIT_402
    elif extra:
        kind = EXTRA_USAGE
    else:
        return None
    observed = moment(after) if after is not None else None
    reset = structured_reset(text)
    if reset is None and observed is not None and not structured:
        reset = parse_reset(text, observed)
    return Hit(
        kind,
        reset,
        source_run_id=run_id,
        agent_id=agent_id,
        issue_id=issue,
        observed_at=observed,
    )


def classify_run(run: Mapping[str, Any]) -> Hit | None:
    """Classify a failed heartbeat run using the shared parser."""
    if run.get("status") != "failed":
        return None
    text = run.get("error")
    observed = _observed(run)
    structured = isinstance(text, str) and USAGE_LIMIT.search(text) is not None
    phrase = isinstance(text, str) and LIMIT_PHRASE.search(text) is not None
    wall_reset = isinstance(text, str) and RESET.search(text) is not None
    gateway_required = not (
        run.get("errorCode") == GATEWAY_FAILED or structured or (phrase and wall_reset)
    )
    return parse_message(
        text,
        observed,
        run_id=str(run["id"]) if run.get("id") else None,
        agent_id=str(run["agentId"]) if run.get("agentId") else None,
        issue=issue_id(run),
        gateway_required=gateway_required,
    )


def classify_agent(
    agent: Mapping[str, Any], failed_at: datetime | None = None
) -> Hit | None:
    """Classify an agent error with the same parser as a run error."""
    text = agent.get("errorReason")
    if not isinstance(text, str):
        error = agent.get("error")
        text = error.get("message") if isinstance(error, Mapping) else error
    nested_value = agent.get("lastRun")
    nested: Mapping[str, Any] = (
        nested_value if isinstance(nested_value, Mapping) else {}
    )
    return parse_message(
        text,
        failed_at or _observed(agent, agent=True),
        run_id=str(nested["id"]) if nested.get("id") else None,
        agent_id=str(agent["id"]) if agent.get("id") else None,
        issue=issue_id(nested) or issue_id(agent),
        agent_error=True,
    )
