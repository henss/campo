"""Per-identity and per-model quality and marginal-cost scorecard.

Aggregates finalized deliveries (quality) and summarized runs (cost, tokens,
reliability) into per-identity and per-model rows. Marginal cost is the exact sum
of cloud API spend and local metered (electricity + hardware wear) spend, kept
separate from subscription and unknown buckets. All money uses exact Decimal
arithmetic; floats never enter a cost total.
"""

import argparse
import json
from datetime import UTC, datetime
from decimal import Decimal, localcontext
from pathlib import Path
from statistics import median
from typing import Any, Never

from control_plane.advisory.deliveries import LANDED, delivery
from control_plane.advisory.statistics import wilson
from control_plane.advisory.telemetry_runs import (
    BILLING_MODES,
    Run,
    parse_run,
    summarize_runs,
)
from control_plane.advisory.trace import (
    Row,
    _moment,
    _rows,
    _text,
    _usage,
)

SCHEMA = "campo-scorecard/1"
FINALIZED = (*LANDED, "abandoned")
# Marginal cost sums only metered spend (cloud API + local electricity/wear).
# Subscription and unknown buckets are reported but never added to the total,
# because a subscription run has no per-run charge and an unknown run has no
# pricing evidence. Re-run tests/test_advisory_scorecard.py before widening
# this set.
MARGINAL_MODES = ("api", "local_metered")


def _exact_sum(amounts: list[Decimal]) -> Decimal | None:
    """Exact Decimal sum, or None when nothing was reported.

    Widens the decimal context to the smallest reported exponent so no digit is
    rounded away; the default 28-digit context would silently truncate long
    exact costs. Re-run tests/test_advisory_scorecard.py before narrowing this.
    """
    if not amounts:
        return None
    scale = min(0, min(int(amount.as_tuple().exponent) for amount in amounts))
    with localcontext() as context:
        context.prec = max(1, max(a.adjusted() for a in amounts) - scale + 1) + len(
            str(len(amounts))
        )
        return sum(amounts, Decimal(0))


def _cost_per_accepted(marginal: Decimal | None, accepted: int) -> Decimal | None:
    """Marginal USD per accepted delivery; None at the zero-accepted boundary.

    Returns None when accepted == 0 (no denominator) or when no run reported a
    cost (no numerator). Callers must treat None as "not measurable", never 0.
    """
    if accepted == 0 or marginal is None:
        return None
    # Widen precision so the per-accepted quotient keeps the exact marginal
    # digits instead of rounding at the default 28-digit context.
    with localcontext() as context:
        context.prec = max(28, len(marginal.as_tuple().digits) + 16)
        return marginal / Decimal(accepted)


def _review_stats(rounds: list[int]) -> Row:
    return {
        "tasks_measured": len(rounds),
        "mean": sum(rounds) / len(rounds) if rounds else None,
        "median": median(rounds) if rounds else None,
    }


def _new_row(name: str | None) -> Row:
    return {
        "name": name,
        "delivered": 0,
        "accepted": 0,
        "wilson_95": None,
        "review_rounds": [],
        "runs": [],
    }


def _add_delivery(rows: dict[str | None, Row], name: str | None, row: Row) -> None:
    """Fold one finalized delivery into the per-name quality accumulators."""
    if row.get("outcome") not in FINALIZED:
        return
    bucket = rows.setdefault(name, _new_row(name))
    bucket["delivered"] += 1
    if row.get("clean") is True:
        bucket["accepted"] += 1
    rounds = (row.get("telemetry") or {}).get("rounds_to_approval")
    if isinstance(rounds, int):
        bucket["review_rounds"].append(rounds)


def _add_run(rows: dict[str | None, Row], name: str | None, run: Run) -> None:
    bucket = rows.setdefault(name, _new_row(name))
    bucket["runs"].append(run)


def _total_tokens(summary: Row) -> Row:
    """Sum measured token counts across every billing bucket; None if unreported."""
    totals: dict[str, int] = {}
    for mode in BILLING_MODES:
        for key, value in summary["billing"][mode]["tokens"].items():
            if value is not None:
                totals[key] = totals.get(key, 0) + value
    return totals or None  # type: ignore[return-value]


def _fixed(amount: Decimal | None) -> str | None:
    """Plain fixed-point string for JSON; None stays null (never 0)."""
    return None if amount is None else format(amount, "f")


def _finalize(rows: dict[str | None, Row]) -> list[Row]:
    result = []
    for name in sorted(rows, key=lambda label: (label is None, label or "")):
        bucket = rows[name]
        runs: list[Run] = bucket.pop("runs")
        rounds: list[int] = bucket.pop("review_rounds")
        summary = summarize_runs(runs)
        marginal = _exact_sum(
            [
                run.cost
                for run in runs
                if run.billing in MARGINAL_MODES and run.cost is not None
            ]
        )
        accepted = bucket["accepted"]
        delivered = bucket["delivered"]
        tokens = _total_tokens(summary)
        result.append(
            bucket
            | {
                "wilson_95": wilson(accepted, delivered) if delivered else None,
                "review_rounds": _review_stats(rounds),
                "runs_total": summary["runs_total"],
                "failure_or_timeout_rate": summary["failure_or_timeout_rate"],
                "tokens": tokens or None,
                "marginal_cost_usd": _fixed(marginal),
                "billing_breakdown": {
                    mode: summary["billing"][mode]["cost_usd"] for mode in BILLING_MODES
                },
                "cost_per_accepted_usd": _fixed(_cost_per_accepted(marginal, accepted)),
            }
        )
    return result


def _bundle_parts(bundle: Any) -> tuple[str, list[Row], Row]:
    issue = bundle.get("issue") if isinstance(bundle, dict) else None
    identifier = _text(issue.get("identifier")) if isinstance(issue, dict) else None
    if identifier is None:
        raise ValueError("bundle needs an issue identifier")
    runs = _rows(bundle, "runs")
    if runs is None:
        raise ValueError("bundle needs the complete runs list")
    agents = bundle.get("agents", {})
    if not isinstance(agents, dict) or not all(
        isinstance(a, dict) for a in agents.values()
    ):
        raise ValueError("agents must map ids to objects")
    return identifier, runs, agents


def _run_name(raw: Row, agents: Row) -> str | None:
    agent_id = _text(raw.get("agentId"))
    agent = agents.get(agent_id) if agent_id is not None else None
    identity = _text(agent.get("campoIdentity")) if isinstance(agent, dict) else None
    return identity


def aggregate(bundles: Any, *, as_of: datetime) -> Row:
    """Build per-identity and per-model scorecard rows from delivery bundles."""
    if not isinstance(bundles, list) or as_of.utcoffset() is None:
        raise ValueError("expected a list of bundles and an offset-aware as_of")
    by_identity: dict[str | None, Row] = {}
    by_model: dict[str | None, Row] = {}
    seen: set[str] = set()
    for bundle in bundles:
        identifier, raw_runs, agents = _bundle_parts(bundle)
        if identifier in seen:
            raise ValueError("duplicate issue identifier")
        seen.add(identifier)
        # Bundles without a pull still contribute run cost/reliability; only
        # finalized deliveries feed the quality (accepted/wilson) accumulators.
        if isinstance(bundle.get("pull"), dict):
            record = delivery(bundle, as_of)
            if record is not None:
                _add_delivery(by_identity, record.get("identity"), record)
                _add_delivery(by_model, record.get("model"), record)
        for raw in raw_runs:
            run = parse_run(raw)
            _add_run(by_identity, _run_name(raw, agents), run)
            _add_run(by_model, _usage(raw, "model"), run)
    stamp = as_of.isoformat()
    return {
        "schema": SCHEMA,
        "as_of": stamp,
        "by_identity": _finalize(by_identity),
        "by_model": _finalize(by_model),
    }


def _display(value: Any) -> str:
    return "-" if value is None else str(value)


def _table_row(axis: str, row: Row) -> list[str]:
    wilson = row["wilson_95"]
    interval = f"[{wilson[0]:.3f},{wilson[1]:.3f}]" if wilson is not None else "-"
    rounds = row["review_rounds"]
    mean = f"{rounds['mean']:.2f}" if rounds["mean"] is not None else "-"
    median = f"{rounds['median']:.2f}" if rounds["median"] is not None else "-"
    name = row["name"]
    label = ascii(name)[1:-1] if name is not None else "[unattributed]"
    tokens = row["tokens"] or {}
    return [
        axis,
        label,
        str(row["delivered"]),
        str(row["accepted"]),
        interval,
        f"{mean} ({rounds['tasks_measured']})",
        f"{median} ({rounds['tasks_measured']})",
        str(row["runs_total"]),
        _display(row["failure_or_timeout_rate"]),
        _display(tokens.get("input")),
        _display(row["marginal_cost_usd"]),
        _display(row["cost_per_accepted_usd"]),
    ]


def render_table(scorecard: Row) -> str:
    """Plain-English human table; JSON stays the machine format."""
    rows = [
        [
            "View",
            "Group",
            "Delivered",
            "Accepted",
            "Wilson 95",
            "Mean rounds (n)",
            "Median rounds (n)",
            "Runs",
            "Fail/timeout",
            "Input tokens",
            "Marginal USD",
            "USD/accepted",
        ]
    ]
    for axis, label in (("by_identity", "identity"), ("by_model", "model")):
        rows.extend(_table_row(label, row) for row in scorecard[axis])
    if len(rows) == 1:
        return "No scorecard rows."
    widths = [max(map(len, column)) for column in zip(*rows, strict=True)]
    return "\n".join(
        "  ".join(
            cell.ljust(width) for cell, width in zip(row, widths, strict=True)
        ).rstrip()
        for row in rows
    )


class ScorecardParser(argparse.ArgumentParser):
    def error(self, message: str) -> Never:
        self.exit(2, "Campo advisory scorecard: invalid_arguments\n")


def main(argv: list[str] | None = None) -> None:
    parser = ScorecardParser(prog="campo advisory scorecard", description=__doc__)
    parser.add_argument(
        "bundles", type=Path, help="JSON list of complete trace bundles"
    )
    parser.add_argument(
        "--as-of",
        default=None,
        help="snapshot timestamp with UTC offset (defaults to current UTC time)",
    )
    parser.add_argument("--format", choices=("text", "json"), default="text")
    args = parser.parse_args(argv)
    try:
        as_of = _moment(args.as_of) if args.as_of else datetime.now(UTC)
        if as_of is None:
            raise ValueError("invalid timestamp")
        scorecard = aggregate(
            json.loads(args.bundles.read_text(encoding="utf-8"), parse_float=Decimal),
            as_of=as_of,
        )
    except (ValueError, RecursionError, OverflowError):
        parser.exit(2, "Campo advisory scorecard: invalid_input\n")
    except OSError:
        parser.exit(1, "Campo advisory scorecard: bundle_unavailable\n")
    print(
        json.dumps(scorecard, indent=2, sort_keys=True, allow_nan=False)
        if args.format == "json"
        else render_table(scorecard)
    )


if __name__ == "__main__":  # pragma: no cover
    main()
