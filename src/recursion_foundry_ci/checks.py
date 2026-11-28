"""Paginated required check-run evaluation and polling."""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from recursion_foundry_ci.config import ChecksConfig
from recursion_foundry_ci.github import GitHubClient


@dataclass(frozen=True)
class SingleCheckStatus:
    name: str
    status: str  # "missing" | "queued" | "in_progress" | "completed" | ...
    conclusion: str
    is_complete: bool
    is_green: bool
    is_failed: bool

    def format_line(self) -> str:
        if self.status == "missing":
            return f"{self.name}=missing"
        if self.status != "completed":
            return f"{self.name}={self.status}"
        return f"{self.name}={self.conclusion or 'unknown'}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "status": self.status,
            "conclusion": self.conclusion,
            "is_complete": self.is_complete,
            "is_green": self.is_green,
            "is_failed": self.is_failed,
        }


@dataclass(frozen=True)
class CheckEvaluation:
    all_complete: bool
    all_green: bool
    any_failed: bool
    checks: tuple[SingleCheckStatus, ...]
    timed_out: bool = False

    def details_text(self) -> str:
        return "\n".join(check.format_line() for check in self.checks)

    def to_dict(self) -> dict[str, Any]:
        return {
            "all_complete": self.all_complete,
            "all_green": self.all_green,
            "any_failed": self.any_failed,
            "timed_out": self.timed_out,
            "details": self.details_text(),
            "checks": [c.to_dict() for c in self.checks],
        }


def _check_run_sort_key(run: dict[str, Any]) -> tuple[str, int]:
    """Order runs by `(started_at or created_at)`, breaking ties by numeric `id`."""
    ts = run.get("started_at") or run.get("created_at") or ""
    run_id = run.get("id")
    return (str(ts), int(run_id) if isinstance(run_id, int) else 0)


def evaluate_checks(
    check_runs: Sequence[dict[str, Any]],
    required_checks: Sequence[str],
    green_conclusions: Sequence[str] = ("success", "neutral", "skipped"),
) -> CheckEvaluation:
    """Evaluate a snapshot of GitHub check-runs against `required_checks`.

    For each required check name, selects the latest run ordered by
    `(started_at or created_at)` (matching GitHub re-run semantics).
    """
    green_set = set(green_conclusions)
    if not required_checks:
        # Fail closed: an empty required-checks set must never evaluate as green.
        return CheckEvaluation(
            all_complete=False,
            all_green=False,
            any_failed=False,
            checks=(),
        )
    by_name: dict[str, list[dict[str, Any]]] = {}
    for run in check_runs:
        name = run.get("name")
        if isinstance(name, str):
            by_name.setdefault(name, []).append(run)

    statuses: list[SingleCheckStatus] = []
    all_complete = True
    all_green = True
    any_failed = False

    for req_name in required_checks:
        matching = by_name.get(req_name)
        if not matching:
            statuses.append(
                SingleCheckStatus(
                    name=req_name,
                    status="missing",
                    conclusion="",
                    is_complete=False,
                    is_green=False,
                    is_failed=False,
                )
            )
            all_complete = False
            all_green = False
            continue

        latest = max(matching, key=_check_run_sort_key)
        status = str(latest.get("status") or "missing")
        conclusion = str(latest.get("conclusion") or "")

        if status != "completed":
            statuses.append(
                SingleCheckStatus(
                    name=req_name,
                    status=status,
                    conclusion=conclusion,
                    is_complete=False,
                    is_green=False,
                    is_failed=False,
                )
            )
            all_complete = False
            all_green = False
        elif conclusion in green_set:
            statuses.append(
                SingleCheckStatus(
                    name=req_name,
                    status=status,
                    conclusion=conclusion,
                    is_complete=True,
                    is_green=True,
                    is_failed=False,
                )
            )
        else:
            statuses.append(
                SingleCheckStatus(
                    name=req_name,
                    status=status,
                    conclusion=conclusion,
                    is_complete=True,
                    is_green=False,
                    is_failed=True,
                )
            )
            all_green = False
            any_failed = True

    return CheckEvaluation(
        all_complete=all_complete,
        all_green=all_green,
        any_failed=any_failed,
        checks=tuple(statuses),
    )


def evaluate_checks_live(
    client: GitHubClient,
    repo: str,
    ref: str,
    checks_config: ChecksConfig,
) -> CheckEvaluation:
    """Fetch paginated check-runs for `ref` and evaluate once."""
    runs = client.list_check_runs(repo, ref)
    return evaluate_checks(runs, checks_config.required, checks_config.green_conclusions)


def wait_for_checks(
    client: GitHubClient,
    repo: str,
    ref: str,
    checks_config: ChecksConfig,
    *,
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> CheckEvaluation:
    """Poll paginated check-runs until all required checks pass, any fails, or timeout expires.

    Matches W2's wait-for-CI behavior: fails fast as soon as any required check completes
    with a non-green conclusion instead of burning the rest of the timeout.
    """
    deadline = monotonic() + checks_config.poll_timeout_seconds
    while True:
        evaluation = evaluate_checks_live(client, repo, ref, checks_config)
        if evaluation.any_failed or evaluation.all_green:
            return evaluation

        now = monotonic()
        if now >= deadline:
            return CheckEvaluation(
                all_complete=evaluation.all_complete,
                all_green=False,
                any_failed=evaluation.any_failed,
                checks=evaluation.checks,
                timed_out=True,
            )

        sleep_for = min(float(checks_config.poll_interval_seconds), max(0.0, deadline - now))
        if sleep_for > 0:
            sleep(sleep_for)
