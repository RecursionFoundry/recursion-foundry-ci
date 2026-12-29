"""Paginated required check-run evaluation and polling."""

from __future__ import annotations

import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, replace
from typing import Any

from recursion_foundry_ci.config import ChecksConfig
from recursion_foundry_ci.github import GitHubAPIError, GitHubClient

# How often a wait looks whether its commit is still the newest. `GITHUB_TOKEN` has 1,000
# requests per hour for the whole repository.
HEAD_POLL_SECONDS = 60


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


# Conclusions of a workflow run that may have ended before it reached all of its jobs.
ENDED_EARLY = ("cancelled", "action_required", "startup_failure")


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


def _takes_over(new: dict[str, Any], old: dict[str, Any]) -> bool:
    """True if workflow run `new` takes the place of workflow run `old` (rules 2 and 3)."""
    if new is old or new["workflow_id"] != old["workflow_id"]:
        return False

    def created(run: dict[str, Any]) -> tuple[str, int]:
        return (str(run.get("created_at") or ""), run["check_suite_id"])

    if new["event"] == old["event"] and created(new) > created(old):
        return True
    # The run that cancelled `old` need not be the newer one: GitHub can create two
    # simultaneous runs in either order. It cannot have ended before `old` was created.
    return old.get("conclusion") == "cancelled" and (
        new.get("status") != "completed"
        or str(new.get("updated_at") or "") >= str(old.get("created_at") or "")
    )


def _evaluate_check(
    name: str,
    check_runs: Sequence[dict[str, Any]],
    green_set: set[str],
    workflow_runs: dict[int, dict[str, Any]],
) -> SingleCheckStatus:
    """Decide one required check. `workflow_runs` is keyed by check suite.

    Every result with this name must be green, except results that no longer count:
    1. A re-run replaces the earlier attempt. GitHub already leaves that one out.
    2. A newer run of the same workflow and event replaces a failure. The check is pending
       while that run has not reached the job yet.
    3. If the failure is in a cancelled run, any run of the same workflow replaces it that
       was still going when the cancelled one was created, or came later.
    4. A skipped result counts only if nothing else is left. A run that skipped the job
       does not replace a failure. It does replace a cancelled result, unless the whole
       run was skipped.
    5. A cancelled run replaces another only with a green result.
    6. If only skipped results are left, the check is pending while a run of the workflow
       has yet to reach the job. It is missing if a run ended before it reached the job,
       unless a run that did its work came instead.
    7. A run that is being cancelled reports some jobs before it has finished. If rule 3
       would replace a failure in it after that, the check is pending until then.
    """

    def is_failed(run: dict[str, Any]) -> bool:
        return run.get("status") == "completed" and run.get("conclusion") not in green_set

    named = [run for run in check_runs if run.get("name") == name]
    if not named:
        return SingleCheckStatus(name, "missing", "", False, False, False)
    by_suite: dict[int, list[dict[str, Any]]] = {}
    for run in named:
        by_suite.setdefault(_suite_id(run), []).append(run)

    def replaces(new: dict[str, Any], result: dict[str, Any]) -> bool:
        new_results = by_suite.get(new["check_suite_id"], [])
        ran = [run for run in new_results if not _concluded(run, "skipped")]
        if new.get("conclusion") == "cancelled":
            return bool(ran) and not any(map(is_failed, ran))
        if ran:
            return True
        return (
            bool(new_results) and _concluded(result, "cancelled") and not _concluded(new, "skipped")
        )

    def outdated(result: dict[str, Any], new_runs: Iterable[dict[str, Any]]) -> bool:
        old = workflow_runs.get(_suite_id(result))
        return (
            old is not None and is_failed(result) and any(_takes_over(new, old) for new in new_runs)
        )

    results = [
        run
        for run in named
        if not outdated(run, (new for new in workflow_runs.values() if replaces(new, run)))
    ]
    workflows = {workflow_runs[s]["workflow_id"] for s in by_suite if s in workflow_runs}
    ran_in = {
        workflow_runs[_suite_id(run)]["workflow_id"]
        for run in results
        if _suite_id(run) in workflow_runs and not _concluded(run, "skipped")
    }
    # GitHub creates no check run for a job until the jobs it `needs` are done. Such a run
    # matters if it takes the place of a failure, or if the workflow has only skipped the job.
    not_there_yet = [
        run
        for suite, run in workflow_runs.items()
        if run.get("status") != "completed"
        and suite not in by_suite
        and run["workflow_id"] in workflows
        and (run["workflow_id"] not in ran_in or any(outdated(old, [run]) for old in results))
    ]
    # A run that was cancelled early, or never allowed to start, has no result for the job.
    never_reached = [
        {**run, "status": "missing", "conclusion": ""}
        for suite, run in workflow_runs.items()
        if run.get("status") == "completed"
        and run.get("conclusion") in ENDED_EARLY
        and suite not in by_suite
        and run["workflow_id"] in workflows - ran_in
        and not any(
            _takes_over(new, run) and new.get("conclusion") not in (*ENDED_EARLY, "skipped")
            for new in workflow_runs.values()
        )
    ]
    results = [run for run in results if not outdated(run, not_there_yet)]
    results += not_there_yet + never_reached
    results = [run for run in results if not _concluded(run, "skipped")] or results

    # Report a failure before an unfinished run, because it is final.
    unfinished = [run for run in results if run.get("status") != "completed"]
    candidates = [run for run in results if is_failed(run)] or unfinished or results
    decisive = max(candidates, key=_check_run_sort_key)

    # A cancelled job alone does not show that its run is being cancelled: it may have timed
    # out, or another job of its matrix failed. So the result is open until the run has ended.
    has_cancelled_job = {_suite_id(run) for run in check_runs if _concluded(run, "cancelled")}
    if_cancelled = {
        suite: {**run, "conclusion": "cancelled"}
        if run.get("status") != "completed" and suite in has_cancelled_job
        else run
        for suite, run in workflow_runs.items()
    }
    is_open = (
        is_failed(decisive)
        and if_cancelled != workflow_runs
        and not _evaluate_check(name, check_runs, green_set, if_cancelled).is_failed
    )
    if is_open:
        decisive = {**decisive, "status": "in_progress", "conclusion": ""}

    status = str(decisive.get("status") or "missing")
    is_complete = status == "completed"
    is_green = is_complete and not is_failed(decisive)
    url = decisive.get("html_url") or f"check suite {_suite_id(decisive)}"
    note = ""
    if is_open:
        note = f"another run may take the place of this one once it has ended: {url}"
    elif any(decisive is run for run in not_there_yet):
        note = f"a workflow run has not reached this job yet: {url}"
    elif status == "missing":
        note = f"a workflow run ended before it reached this job: {url}"
    elif len(named) > 1 and not is_green:
        note = f"{len(named)} runs have this name, this one blocks: {url}"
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

    `load_workflow_runs` returns the commit's workflow runs. It is called only if they
    can change the outcome. A failure whose workflow run it does not return stands.
    """
    if not required_checks:
        # Fail closed: an empty required-checks set must never evaluate as green.
        return CheckEvaluation(
            all_complete=False,
            all_green=False,
            any_failed=False,
            checks=(),
        )
    green_set = set(green_conclusions)

    def evaluate(workflow_runs: dict[int, dict[str, Any]]) -> CheckEvaluation:
        checks = tuple(
            _evaluate_check(name, check_runs, green_set, workflow_runs) for name in required_checks
        )
        return CheckEvaluation(
            all_complete=all(check.is_complete for check in checks),
            all_green=all(check.is_green for check in checks),
            any_failed=any(check.is_failed for check in checks),
            checks=checks,
        )

    evaluation = evaluate({})
    # Workflow runs can replace a failure, or show that a skipped job may still run. While
    # another check is unfinished, the outcome is "pending" with or without a skipped one.
    if evaluation.any_failed or (
        evaluation.all_green
        and any(
            run.get("name") in required_checks and _concluded(run, "skipped") for run in check_runs
        )
    ):
        workflow_runs = load_workflow_runs()
        return evaluate({r["check_suite_id"]: r for r in workflow_runs if r.get("check_suite_id")})
    return evaluation


def _workflow_runs_from_suites(
    suites: Sequence[dict[str, Any]], check_runs: Sequence[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Stand-in for workflow runs when the token may not read them.

    Every workflow run has a check suite, but that names neither workflow nor event. Suites
    that share a job name are taken for the same workflow, and each for a different event,
    so that rule 2 never replaces a failure.
    """
    suites_by_name: dict[Any, set[int]] = {}
    urls: dict[int, str] = {}
    for run in check_runs:
        # A suite has no web page, but the URL of a job starts with that of its workflow run.
        run_url, is_job, _ = str(run.get("html_url") or "").partition("/job/")
        if is_job:
            urls[_suite_id(run)] = run_url
        suites_by_name.setdefault(run.get("name"), set()).add(_suite_id(run))
    workflow_of: dict[int, int] = {}
    for number, sharing in enumerate(suites_by_name.values()):
        merged = {workflow_of[suite] for suite in sharing if suite in workflow_of}
        sharing = sharing | {suite for suite, known in workflow_of.items() if known in merged}
        workflow_of.update(dict.fromkeys(sharing, number))
    return [
        {
            **suite,
            "check_suite_id": suite["id"],
            "workflow_id": workflow_of[suite["id"]],
            "event": suite["id"],
            "html_url": urls.get(suite["id"]) or f"check suite {suite['id']}",
        }
        for suite in suites
        if suite["id"] in workflow_of and (suite.get("app") or {}).get("slug") == "github-actions"
    ]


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
            # Private repositories require `actions: read`. W2-W5 have it, other tokens may not.
            # If this was a rate limit instead, the next request fails too.
            if exc.status_code not in (403, 404):
                raise
            return _workflow_runs_from_suites(client.list_check_suites(repo, ref), runs)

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
    is_outdated: Callable[[], bool] | None = None,
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> CheckEvaluation:
    """Poll paginated check-runs until all required checks pass, any fails, or timeout expires.

    Matches W2's wait-for-CI behavior: fails fast as soon as any required check completes
    with a non-green conclusion instead of burning the rest of the timeout. Also ends once
    `is_outdated` says that nobody needs the result any more.
    """
    deadline = monotonic() + checks_config.poll_timeout_seconds
    next_head_poll = monotonic() + HEAD_POLL_SECONDS
    while True:
        outdated = False
        try:
            evaluation = evaluate_checks_live(client, repo, ref, checks_config)
            if is_outdated is not None and monotonic() >= next_head_poll:
                next_head_poll = monotonic() + HEAD_POLL_SECONDS
                outdated = is_outdated()
        except GitHubAPIError as exc:
            # A network or server error must not end a long wait. Asking again does not help
            # against a missing permission, and GitHub forbids it after a rate limit.
            is_transient = exc.status_code is None or exc.status_code >= 500
            now = monotonic()
            if not is_transient or now >= deadline:
                raise
        else:
            if evaluation.any_failed or evaluation.all_green or outdated:
                return evaluation
            now = monotonic()
            if now >= deadline:
                return replace(evaluation, timed_out=True)

        sleep_for = min(float(checks_config.poll_interval_seconds), max(0.0, deadline - now))
        if sleep_for > 0:
            sleep(sleep_for)
