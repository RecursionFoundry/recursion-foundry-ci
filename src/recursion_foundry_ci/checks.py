"""Paginated required check-run evaluation and polling."""

from __future__ import annotations

import functools
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from recursion_foundry_ci.config import ChecksConfig
from recursion_foundry_ci.github import GitHubAPIError, GitHubClient


@dataclass(frozen=True)
class SingleCheckStatus:
    name: str
    status: str  # "missing" | "queued" | "in_progress" | "completed" | ...
    conclusion: str
    is_complete: bool
    is_green: bool
    is_failed: bool
    note: str = ""  # which of several runs with this name blocks

    def format_line(self) -> str:
        state = self.status if self.status != "completed" else self.conclusion or "unknown"
        return f"{self.name}={state}" + (f" ({self.note})" if self.note else "")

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


def _suite_id(run: dict[str, Any]) -> int:
    suite = run.get("check_suite")
    suite_id = suite.get("id") if isinstance(suite, dict) else None
    return suite_id if isinstance(suite_id, int) else 0


def _concluded(run: dict[str, Any], conclusion: str) -> bool:
    return run.get("status") == "completed" and run.get("conclusion") == conclusion


def _run_url(run: dict[str, Any]) -> str:
    return str(run.get("html_url") or run.get("details_url") or f"check run {run.get('id')}")


def _run_that_may_start_check(
    name: str, skipped: Sequence[dict[str, Any]], check_runs: Sequence[dict[str, Any]]
) -> dict[str, Any] | None:
    """Find an unfinished workflow run that has yet to reach the job `name`.

    GitHub creates no check run for a job until the jobs it `needs` are done. Until then
    a skipped run from a label event is the only run with this name. Another suite of the
    same workflow is recognised by a job name that also occurs next to the skipped run.
    """
    has_name = {_suite_id(run) for run in skipped}
    siblings = {run.get("name") for run in check_runs if _suite_id(run) in has_name}
    for run in check_runs:
        if (
            run.get("status") != "completed"
            and run.get("name") in siblings
            and _suite_id(run) not in has_name
        ):
            return run
    return None


def _evaluate_check(
    name: str,
    check_runs: Sequence[dict[str, Any]],
    green_set: set[str],
    workflow_by_suite: Callable[[], dict[int, tuple[Any, Any]]],
) -> SingleCheckStatus:
    """Decide one required check. See "Duplicate check names" in docs/architecture.md."""

    def is_failed(run: dict[str, Any]) -> bool:
        return run.get("status") == "completed" and run.get("conclusion") not in green_set

    # A re-run stays in its check suite; every other workflow run has its own.
    by_suite: dict[int, dict[str, Any]] = {}
    for run in sorted(check_runs, key=_check_run_sort_key):
        if run.get("name") == name:
            by_suite[_suite_id(run)] = run
    if not by_suite:
        return SingleCheckStatus(name, "missing", "", False, False, False)

    # A skipped run says nothing about the code, so any other run outweighs it.
    results = [run for run in by_suite.values() if not _concluded(run, "skipped")]
    if not results:
        starter = _run_that_may_start_check(name, list(by_suite.values()), check_runs)
        if starter is not None:
            note = f"skipped so far, but this run may still start it: {_run_url(starter)}"
            return SingleCheckStatus(name, "pending", "", False, False, False, note)
        results = [max(by_suite.values(), key=_check_run_sort_key)]

    # `cancel-in-progress` cancels a run in favour of one that starts later.
    last_start = max(
        (_check_run_sort_key(run) for run in results if not _concluded(run, "cancelled")),
        default=("", 0),
    )
    results = [
        run
        for run in results
        if not _concluded(run, "cancelled") or _check_run_sort_key(run) > last_start
    ]

    def is_replaced(run: dict[str, Any]) -> bool:
        """A later run of the same workflow and event, e.g. after close and reopen."""
        later = [
            other
            for other in results
            if _suite_id(other) > _suite_id(run)
            and _check_run_sort_key(other) > _check_run_sort_key(run)
        ]
        if not is_failed(run) or not later:
            return False
        workflows = workflow_by_suite()
        workflow = workflows.get(_suite_id(run))
        return workflow is not None and any(
            workflows.get(_suite_id(other)) == workflow for other in later
        )

    results = [run for run in results if not is_replaced(run)]

    # All remaining runs must be green. Report a failure before an unfinished run.
    unfinished = [run for run in results if run.get("status") != "completed"]
    candidates = [run for run in results if is_failed(run)] or unfinished or results
    decisive = max(candidates, key=_check_run_sort_key)
    status = str(decisive.get("status") or "missing")
    is_complete = status == "completed"
    is_green = is_complete and not is_failed(decisive)
    note = ""
    if len(by_suite) > 1 and not is_green:
        note = f"{len(by_suite)} runs have this name, this one blocks: {_run_url(decisive)}"
    return SingleCheckStatus(
        name=name,
        status=status,
        conclusion=str(decisive.get("conclusion") or ""),
        is_complete=is_complete,
        is_green=is_green,
        is_failed=is_complete and not is_green,
        note=note,
    )


def evaluate_checks(
    check_runs: Sequence[dict[str, Any]],
    required_checks: Sequence[str],
    green_conclusions: Sequence[str] = ("success", "neutral", "skipped"),
    load_workflow_runs: Callable[[], Sequence[dict[str, Any]]] = tuple,
) -> CheckEvaluation:
    """Evaluate a snapshot of GitHub check-runs against `required_checks`.

    `load_workflow_runs` returns the commit's workflow runs. It is called at most once,
    and only if a check failed and a later run has the same name. A run it does not
    return replaces nothing, so the failure stands.
    """
    if not required_checks:
        # Fail closed: an empty required-checks set must never evaluate as green.
        return CheckEvaluation(
            all_complete=False,
            all_green=False,
            any_failed=False,
            checks=(),
        )

    @functools.cache
    def workflow_by_suite() -> dict[int, tuple[Any, Any]]:
        return {
            run["check_suite_id"]: (run["workflow_id"], run["event"])
            for run in load_workflow_runs()
            if run.get("check_suite_id") and run.get("workflow_id") and run.get("event")
        }

    green_set = set(green_conclusions)
    checks = tuple(
        _evaluate_check(name, check_runs, green_set, workflow_by_suite) for name in required_checks
    )
    return CheckEvaluation(
        all_complete=all(check.is_complete for check in checks),
        all_green=all(check.is_green for check in checks),
        any_failed=any(check.is_failed for check in checks),
        checks=checks,
    )


def evaluate_checks_live(
    client: GitHubClient,
    repo: str,
    ref: str,
    checks_config: ChecksConfig,
) -> CheckEvaluation:
    """Fetch paginated check-runs for `ref` and evaluate once."""

    def load_workflow_runs() -> list[dict[str, Any]]:
        try:
            return client.list_workflow_runs(repo, head_sha=ref, per_page=100)
        except GitHubAPIError as exc:
            # W2-W5 tokens have no `actions: read`, which private repositories require.
            if exc.status_code in (403, 404):
                return []
            raise

    runs = client.list_check_runs(repo, ref)
    return evaluate_checks(
        runs, checks_config.required, checks_config.green_conclusions, load_workflow_runs
    )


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
