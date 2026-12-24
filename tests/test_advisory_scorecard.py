"""Per-agent and per-model scorecard: local metering, exact cost, CLI output."""

import json
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from control_plane.advisory.scorecard import aggregate, render_table

NOW = datetime.fromisoformat("2026-12-10T12:00:00Z")
AGENT = "00000000-0000-4000-8000-000000000001"
LOGIN = "pc-" + AGENT.replace("-", "")
REPO = Path(__file__).resolve().parents[1]


def ago(days=0, **kwargs):
    return (NOW - timedelta(days=days, **kwargs)).isoformat()


def bundle(pr, *, model="model-x", merged=True, reviews=None, runs=None, **extra):
    body = {
        "issue": {
            "identifier": f"SYN-{pr}",
            "status": "done" if merged else "cancelled",
        },
        "pull": {
            "number": pr,
            "user": {"login": LOGIN},
            "created_at": ago(30),
            "merged": merged,
            "merged_at": ago(20) if merged else None,
            "closed_at": None if merged else ago(20),
            "state": "closed" if not merged else "open",
        },
        "labels": ["pool:engineer", "tier:senior"],
        "agents": {
            AGENT: {
                "campoIdentity": "synthetic",
                "campoRole": "qa",
                "campoModel": model,
            }
        },
        "reviews": reviews
        if reviews is not None
        else [{"state": "APPROVED", "user": {"login": "rev"}, "submitted_at": ago(21)}],
        "statuses": {
            "head": [{"context": "campo/check", "state": "success", "at": ago(21)}],
            "merge_base": [
                {"context": "campo/check", "state": "success", "at": ago(21)}
            ],
        },
        "runs": runs if runs is not None else [],
    }
    return body | extra


def run(**fields):
    base = {
        "agentId": AGENT,
        "createdAt": ago(21),
        "usageJson": {"model": "model-x"},
    }
    return base | fields


def by_identity(report, name="synthetic"):
    return next(row for row in report["by_identity"] if row["name"] == name)


def test_local_metered_classification_and_separate_billing():
    runs = [
        run(billingMode="local_metered", costUsd="0.10"),
        run(billingType="local_metered", costUsd="0.20"),
        run(costDetails={"power_source": "nvml_energy_mj"}, costUsd="0.30"),
        run(cost_details={"power_source": "configured_fallback_watts"}, costUsd="0.40"),
        run(billingMode="api", costUsd="1.00"),
        run(costStatus="unpriced", costUsd="0"),
    ]
    report = aggregate([bundle(1, runs=runs)], as_of=NOW)
    row = by_identity(report)
    breakdown = row["billing_breakdown"]
    assert breakdown["local_metered"] == "1.00"
    assert breakdown["api"] == "1.00"
    assert breakdown["subscription"] == "0"
    # Marginal cost sums api + local_metered only, never subscription.
    assert str(row["marginal_cost_usd"]) == "2.00"


def test_exact_decimal_marginal_cost_total():
    runs = [
        run(billingMode="api", costUsd="0.123456789012345678901234567890"),
        run(billingMode="local_metered", costUsd="0.000000000000000000000000000001"),
        run(billingMode="api", costUsd="1e-30"),
    ]
    row = by_identity(aggregate([bundle(1, runs=runs)], as_of=NOW))
    assert str(row["marginal_cost_usd"]) == "0.123456789012345678901234567892"


def test_review_round_stats_mean_and_median():
    slow = bundle(
        1,
        reviews=[
            {
                "state": "REQUEST_CHANGES",
                "user": {"login": "r"},
                "submitted_at": ago(22),
            },
            {"state": "APPROVED", "user": {"login": "r"}, "submitted_at": ago(21)},
        ],
    )
    fast = bundle(2)
    row = by_identity(aggregate([slow, fast], as_of=NOW))
    rounds = row["review_rounds"]
    assert rounds["tasks_measured"] == 2
    assert rounds["mean"] == 1.5
    assert rounds["median"] == 1.5


def test_zero_accepted_pr_cost_per_accepted_is_none():
    runs = [run(billingMode="api", costUsd="5.00")]
    row = by_identity(aggregate([bundle(1, merged=False, runs=runs)], as_of=NOW))
    assert row["accepted"] == 0
    assert row["cost_per_accepted_usd"] is None
    assert str(row["marginal_cost_usd"]) == "5.00"


def test_no_cost_reported_cost_per_accepted_is_none():
    row = by_identity(aggregate([bundle(1)], as_of=NOW))
    assert row["accepted"] == 1
    assert row["marginal_cost_usd"] is None
    assert row["cost_per_accepted_usd"] is None


def test_per_model_rows_and_wilson_interval():
    runs = [run(billingMode="api", costUsd="2.00")]
    report = aggregate([bundle(1, runs=runs)], as_of=NOW)
    assert [row["name"] for row in report["by_identity"]] == ["synthetic"]
    assert [row["name"] for row in report["by_model"]] == ["model-x"]
    model = report["by_model"][0]
    assert model["delivered"] == 1
    assert model["accepted"] == 1
    low, high = model["wilson_95"]
    assert 0.0 <= low <= 1.0
    assert 0.0 <= high <= 1.0
    assert str(model["cost_per_accepted_usd"]) == "2.00"


def test_local_metered_detected_inside_usage_json():
    runs = [
        run(
            costUsd="0.15",
            usageJson={
                "model": "ernie-5.5-flash-preview",
                "cost_details": {"power_source": "nvml_energy_mj"},
            },
        )
    ]
    report = aggregate([bundle(1, runs=runs)], as_of=NOW)
    row = by_identity(report)
    assert row["billing_breakdown"]["local_metered"] == "0.15"
    assert row["billing_breakdown"]["api"] is None
    assert str(row["marginal_cost_usd"]) == "0.15"


def test_cli_human_and_json_output(tmp_path):
    path = tmp_path / "bundles.json"
    path.write_text(
        json.dumps([bundle(1, runs=[run(billingMode="local_metered", costUsd="0.5")])]),
        encoding="utf-8",
    )
    base = [
        sys.executable,
        str(REPO / "campo"),
        "advisory",
        "scorecard",
        str(path),
        "--as-of",
        NOW.isoformat(),
    ]
    human = subprocess.run(  # noqa: S603 -- local Campo launcher
        base, cwd=REPO, check=True, capture_output=True, text=True
    ).stdout
    assert "Marginal USD" in human
    assert "synthetic" in human
    machine = subprocess.run(  # noqa: S603 -- local Campo launcher
        [*base, "--format", "json"],
        cwd=REPO,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    assert "synthetic" in [r["name"] for r in json.loads(machine)["by_identity"]]


def test_cli_defaults_as_of_to_utc_now(tmp_path):
    path = tmp_path / "bundles.json"
    path.write_text(
        json.dumps([bundle(1, runs=[run(billingMode="api", costUsd="1.25")])]),
        encoding="utf-8",
    )
    out = subprocess.run(  # noqa: S603 -- local Campo launcher
        [
            sys.executable,
            str(REPO / "campo"),
            "advisory",
            "scorecard",
            str(path),
            "--format",
            "json",
        ],
        cwd=REPO,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    parsed = json.loads(out)
    assert parsed["as_of"].endswith("+00:00")
    assert parsed["by_identity"][0]["name"] == "synthetic"


def test_render_table_empty():
    empty: dict[str, list[dict[str, object]]] = {"by_identity": [], "by_model": []}
    assert render_table(empty) == "No scorecard rows."


def test_runs_only_bundle_without_pull_renders_without_crashing():
    in_progress = {
        "issue": {"identifier": "INPROG-1", "createdAt": ago(30)},
        "agents": {AGENT: {"campoIdentity": "synthetic"}},
        "runs": [run(billingMode="local_metered", costUsd="0.42")],
    }
    report = aggregate([in_progress], as_of=NOW)
    row = by_identity(report)
    assert row["delivered"] == 0
    assert row["accepted"] == 0
    assert row["wilson_95"] is None
    assert row["runs_total"] == 1
    assert row["marginal_cost_usd"] == "0.42"
    assert row["cost_per_accepted_usd"] is None
    table = render_table(report)
    assert "synthetic" in table
    assert "0.42" in table


@pytest.mark.parametrize(
    "bundles",
    [
        [{"runs": []}],
        [{"issue": {"identifier": "X"}}],
        [{"issue": {"identifier": "X"}, "runs": []}, {"issue": {"identifier": "X"}}],
    ],
)
def test_rejects_invalid_bundles(bundles):
    with pytest.raises(ValueError, match=r"identifier|runs"):
        aggregate(bundles, as_of=NOW)
