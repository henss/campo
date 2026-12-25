"""Multi-repository pull-request sync target parsing and sequential runner.

Lets a single connected-host deployment watch more than one `(project_id, repository)`
pair in Paperclip using one timer unit while keeping single-target deployments
unchanged. Each target runs `control_plane.delivery.reconcile` in a fresh subprocess
so failures and process state stay isolated per repository.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from control_plane.common.constants import validate_slug
from control_plane.common.yaml_io import atomic_write_text

TARGET_KEYS = frozenset({"project_id", "repository", "reviewer_pool", "lead"})


@dataclass(frozen=True)
class DeliveryTarget:
    """One Paperclip project paired with one Git repository for PR review sync."""

    project_id: str
    repository: str
    reviewer_pool: str = "reviewer"
    lead: str = ""


@dataclass(frozen=True)
class RunOptions:
    """Shared Git host and Paperclip parameters across all delivery targets."""

    git_provider: str
    git_url: str
    company_id: str
    sla_hours: float = 24.0
    git_token_file: Path | None = None
    routing_file: Path | None = None


def _single_line_text(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be a non-empty string")
    cleaned = value.strip()
    if any(ch in cleaned for ch in ("\n", "\r")):
        raise ValueError(f"{label} must be a single line")
    return cleaned


def parse_delivery_targets(
    raw: Any,
    *,
    default_reviewer_pool: str,
    default_lead: str,
) -> tuple[DeliveryTarget, ...]:
    """Validate an optional `delivery.targets` list from connected-host YAML."""
    if not isinstance(raw, list) or not raw:
        raise ValueError("delivery.targets must be a non-empty list")
    targets: list[DeliveryTarget] = []
    seen: set[tuple[str, str]] = set()
    for idx, entry in enumerate(raw):
        label = f"delivery.targets[{idx}]"
        if not isinstance(entry, dict):
            raise ValueError(f"{label} must be a mapping")
        extra = sorted(set(entry) - TARGET_KEYS)
        if extra:
            raise ValueError(f"{label} has unknown keys: {', '.join(extra)}")
        project_id = _single_line_text(entry.get("project_id"), f"{label}.project_id")
        repository = _single_line_text(entry.get("repository"), f"{label}.repository")
        if "/" not in repository:
            raise ValueError(f"{label}.repository must be in owner/repo format")
        pair = (project_id, repository)
        if pair in seen:
            raise ValueError(
                f"duplicate delivery target: project_id={project_id!r}, "
                f"repository={repository!r}"
            )
        seen.add(pair)
        reviewer_pool = validate_slug(
            entry.get("reviewer_pool", default_reviewer_pool),
            f"{label}.reviewer_pool",
        )
        lead = (
            _single_line_text(entry["lead"], f"{label}.lead")
            if entry.get("lead")
            else default_lead
        )
        targets.append(
            DeliveryTarget(
                project_id=project_id,
                repository=repository,
                reviewer_pool=reviewer_pool,
                lead=lead,
            )
        )
    return tuple(targets)


def targets_to_json(targets: tuple[DeliveryTarget, ...]) -> str:
    """Serialize validated delivery targets for the systemd runner service."""
    payload = [
        {
            "project_id": target.project_id,
            "repository": target.repository,
            "reviewer_pool": target.reviewer_pool,
            "lead": target.lead,
        }
        for target in targets
    ]
    return json.dumps(payload, indent=2, sort_keys=True) + "\n"


def load_targets_json(path: Path) -> tuple[DeliveryTarget, ...]:
    """Load delivery targets from a rendered JSON file."""
    data = json.loads(path.read_text(encoding="utf-8"))
    return parse_delivery_targets(
        data,
        default_reviewer_pool="reviewer",
        default_lead="",
    )


def build_reconcile_argv(target: DeliveryTarget, opts: RunOptions) -> list[str]:
    """Build the subprocess command invoking `control_plane.delivery.reconcile`."""
    argv = [
        sys.executable,
        "-m",
        "control_plane.delivery.reconcile",
        "--git-provider",
        opts.git_provider,
        "--git-url",
        opts.git_url,
        "--repository",
        target.repository,
        "--company-id",
        opts.company_id,
        "--project-id",
        target.project_id,
        "--reviewer-pool",
        target.reviewer_pool,
        "--sla-hours",
        str(opts.sla_hours),
    ]
    if opts.git_token_file is not None:
        argv.extend(["--git-token-file", str(opts.git_token_file)])
    if target.lead:
        argv.extend(["--lead", target.lead])
    if opts.routing_file is not None:
        argv.extend(["--routing", str(opts.routing_file)])
    return argv


def run_targets(targets: tuple[DeliveryTarget, ...], opts: RunOptions) -> int:
    """Run `control_plane.delivery.reconcile` per target; isolate failures."""
    failed: list[str] = []
    for target in targets:
        cmd = build_reconcile_argv(target, opts)
        try:
            proc = subprocess.run(cmd, check=False)  # noqa: S603 -- fixed module argv
            code = proc.returncode
        except OSError as exc:
            print(
                f"delivery target failed ({target.repository} / {target.project_id}): "
                f"{exc}",
                file=sys.stderr,
            )
            failed.append(target.repository)
            continue
        if code != 0:
            print(
                f"delivery target failed ({target.repository} / {target.project_id}): "
                f"exit {code}",
                file=sys.stderr,
            )
            failed.append(target.repository)
    return 1 if failed else 0


def format_repo_label(repository: str, target_count: int) -> str:
    """Return a concise label for doctor output across single- and multi-repo hosts."""
    return repository or f"{target_count} target(s)"


def plan_target_repos(
    targets: tuple[DeliveryTarget, ...], repository: str
) -> list[str]:
    """Return target repository names for `campo host plan --format json`."""
    return [t.repository for t in targets] or ([repository] if repository else [])


def build_plan_sections(git_provider: Any, delivery: Any) -> dict[str, dict[str, Any]]:
    """Build `git_provider` and `delivery` sections for `campo host plan --format json`."""
    return {
        "git_provider": {
            "kind": git_provider.kind,
            "repository": git_provider.repository,
        },
        "delivery": {
            "enabled": delivery.enabled,
            "interval_minutes": delivery.interval_minutes,
            "reviewer_pool": delivery.reviewer_pool,
            "targets": plan_target_repos(delivery.targets, git_provider.repository),
        },
    }


def write_targets_json(path: Path, targets: tuple[DeliveryTarget, ...]) -> Path:
    """Write `<state_dir>/delivery/targets.json` atomically with mode 0600."""
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, targets_to_json(targets), mode=0o600)
    return path


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="python -m control_plane.host.delivery_targets",
        description="Sync multiple Paperclip project/repository targets sequentially.",
    )
    parser.add_argument("--targets-json", type=Path, required=True)
    parser.add_argument("--git-provider", required=True)
    parser.add_argument("--git-url", required=True)
    parser.add_argument("--company-id", required=True)
    parser.add_argument("--sla-hours", type=float, default=24.0)
    parser.add_argument("--git-token-file", type=Path, default=None)
    parser.add_argument("--routing", type=Path, default=None)
    args = parser.parse_args(argv)
    targets = load_targets_json(args.targets_json)
    opts = RunOptions(
        git_provider=args.git_provider,
        git_url=args.git_url,
        company_id=args.company_id,
        sla_hours=args.sla_hours,
        git_token_file=args.git_token_file,
        routing_file=args.routing,
    )
    code = run_targets(targets, opts)
    if code != 0:
        raise SystemExit(code)


if __name__ == "__main__":  # pragma: no cover
    main()
