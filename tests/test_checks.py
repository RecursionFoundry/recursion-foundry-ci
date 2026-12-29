"""Tests for check-run evaluation, re-run timestamp selection, and fast-fail polling."""

from __future__ import annotations

import random
from typing import Any

import pytest

from recursion_foundry_ci.checks import (
    CheckEvaluation,
    evaluate_checks,
    evaluate_checks_live,
    wait_for_checks,
)
from recursion_foundry_ci.config import ChecksConfig
from recursion_foundry_ci.github import GitHubAPIError
from tests.conftest import FakeGitHubClient


def test_evaluate_checks_green_conclusions() -> None:
    runs = [
        {
            "id": 2,
            "name": "Unit Tests",
            "status": "completed",
            "conclusion": "success",
            "started_at": "2026-10-01T10:05:00Z",
        },
        # Uses created_at when started_at is null
        {
            "id": 3,
            "name": "Lint",
            "status": "completed",
            "conclusion": "skipped",
            "started_at": None,
            "created_at": "2026-10-01T10:01:00Z",
        },
        {
            "id": 4,
            "name": "Secret Scan",
            "status": "completed",
            "conclusion": "neutral",
            "started_at": "2026-10-01T10:02:00Z",
        },
    ]
    ev = evaluate_checks(runs, ("Unit Tests", "Lint", "Secret Scan"))
    assert ev.all_complete is True
    assert ev.all_green is True
    assert ev.any_failed is False


def test_wait_for_checks_polls_to_green_fast_fails_and_times_out(
    fake_client: FakeGitHubClient,
) -> None:
    cfg = ChecksConfig(
        required=("Unit Tests", "Lint"),
        green_conclusions=("success", "neutral", "skipped"),
        poll_interval_seconds=5,
        poll_timeout_seconds=20,
    )

    # 1. Polls from in_progress -> green
    fake_client.check_runs_sequence["sha-green"] = [
        [
            {
                "name": "Unit Tests",
                "status": "in_progress",
                "conclusion": None,
                "started_at": "2026-10-01T00:00:00Z",
            },
            {
                "name": "Lint",
                "status": "completed",
                "conclusion": "success",
                "started_at": "2026-10-01T00:00:00Z",
            },
        ],
        [
            {
                "name": "Unit Tests",
                "status": "completed",
                "conclusion": "success",
                "started_at": "2026-10-01T00:01:00Z",
            },
            {
                "name": "Lint",
                "status": "completed",
                "conclusion": "success",
                "started_at": "2026-10-01T00:00:00Z",
            },
        ],
    ]
    now = [0.0]
    sleeps: list[float] = []

    def clock() -> float:
        return now[0]

    def sleep(dt: float) -> None:
        sleeps.append(dt)
        now[0] += dt

    res_green = wait_for_checks(
        fake_client, "org/repo", "sha-green", cfg, monotonic=clock, sleep=sleep
    )
    assert res_green.all_green is True
    assert res_green.timed_out is False
    assert sleeps == [5.0]

    # 2. Fast-fail as soon as one check fails even if another is missing
    fake_client.check_runs["sha-fail"] = [
        {
            "name": "Unit Tests",
            "status": "completed",
            "conclusion": "failure",
            "started_at": "2026-10-01T00:00:00Z",
        }
    ]
    sleeps.clear()
    res_fail = wait_for_checks(
        fake_client, "org/repo", "sha-fail", cfg, monotonic=clock, sleep=sleep
    )
    assert res_fail.any_failed is True
    assert res_fail.all_green is False
    assert sleeps == []

    # 3. Timeout when checks stay pending
    fake_client.check_runs["sha-slow"] = [
        {
            "name": "Unit Tests",
            "status": "queued",
            "conclusion": None,
            "created_at": "2026-10-01T00:00:00Z",
        }
    ]
    now[0] = 0.0
    res_timeout = wait_for_checks(
        fake_client, "org/repo", "sha-slow", cfg, monotonic=clock, sleep=sleep
    )
    assert res_timeout.timed_out is True
    assert res_timeout.all_green is False


def test_empty_required_checks_fail_closed() -> None:
    """An empty required-checks set must never evaluate green (R-09)."""
    eval_res = evaluate_checks(
        [{"name": "Anything", "status": "completed", "conclusion": "success"}],
        (),
    )
    assert eval_res.all_green is False
    assert eval_res.all_complete is False
    assert eval_res.any_failed is False


# ---------------------------------------------------------------------------
# Several runs with the same name on one commit (REC-121)
# ---------------------------------------------------------------------------


def _workflow_run(suite: int, workflow: int, event: str, minute: int, state: str) -> dict[str, Any]:
    done = state not in ("queued", "in_progress", "waiting")
    return {
        "check_suite_id": suite,
        "workflow_id": workflow,
        "event": event,
        "created_at": f"2026-10-01T10:{minute:02d}:00Z",
        "updated_at": f"2026-10-01T10:{minute + 10:02d}:00Z",
        "status": "completed" if done else state,
        "conclusion": state if done else None,
        "html_url": f"https://github.com/org/repo/{suite}",
    }


def _run(suite: int, state: str, name: str = "Tests", number: int = 0) -> dict[str, Any]:
    done = state not in ("queued", "in_progress")
    return {
        "id": suite * 1000 + number,
        "name": name,
        "status": "completed" if done else state,
        "conclusion": state if done else None,
        "started_at": f"2026-10-01T10:{suite:02d}:00Z",
        "check_suite": {"id": suite},
        "html_url": f"https://github.com/org/repo/{suite}/job/{number}",
    }


def _outcome(evaluation: CheckEvaluation) -> str:
    if evaluation.all_green:
        return "green"
    return "red" if evaluation.any_failed else "pending"


PR, PUSH = "pull_request", "push"
CI, OTHER = 1, 2


@pytest.mark.parametrize(
    ("workflow_runs", "results", "expected", "private"),
    [
        # Each case lists the workflow runs, the results of "Tests" by suite, and the outcome
        # with and without access to the workflow runs.
        pytest.param([(1, CI, PR, 1, "success")], [(1, "success")], "green", "green", id="ok"),
        pytest.param([(1, CI, PR, 1, "failure")], [(1, "failure")], "red", "red", id="fail"),
        pytest.param([(1, CI, PR, 1, "cancelled")], [(1, "cancelled")], "red", "red", id="cancel"),
        pytest.param([(1, CI, PR, 1, "success")], [(1, "skipped")], "green", "green", id="skip"),
        pytest.param(
            [(1, CI, PR, 1, "in_progress")], [(1, "in_progress")], "pending", "pending", id="going"
        ),
        # R1: two jobs of one run share a name.
        pytest.param(
            [(1, CI, PR, 1, "failure")], [(1, "failure"), (1, "skipped")], "red", "red", id="stub"
        ),
        pytest.param(
            [(1, CI, PR, 1, "failure")], [(1, "failure"), (1, "success")], "red", "red", id="matrix"
        ),
        # A label event starts a run that skips the job, or skips everything.
        pytest.param(
            [(1, CI, PR, 1, "failure"), (2, CI, PR, 5, "skipped")],
            [(1, "failure"), (2, "skipped")],
            "red",
            "red",
            id="label-skips-all",
        ),
        pytest.param(
            [(1, CI, PR, 1, "failure"), (2, CI, PR, 5, "success")],
            [(1, "failure"), (2, "skipped")],
            "red",
            "red",
            id="label-skips-job",
        ),
        pytest.param(
            [(1, CI, PR, 1, "in_progress"), (2, CI, PR, 5, "skipped")],
            [(1, "in_progress"), (2, "skipped")],
            "pending",
            "pending",
            id="label-while-running",
        ),
        pytest.param(
            [(1, CI, PR, 1, "cancelled"), (2, CI, PR, 5, "skipped")],
            [(1, "cancelled"), (2, "skipped")],
            "red",
            "red",
            id="label-cancels",
        ),
        # The label event cancelled the first run before it registered the job. Nothing
        # failed, so W5 must not start a fix, but nothing was tested either.
        pytest.param(
            [(1, CI, PR, 1, "cancelled"), (2, CI, PR, 2, "skipped")],
            [(2, "skipped")],
            "pending",
            "pending",
            id="label-cancels-before-the-job-registers",
        ),
        pytest.param(
            [(1, CI, PR, 1, "action_required"), (2, CI, PR, 2, "skipped")],
            [(2, "skipped")],
            "pending",
            "pending",
            id="label-while-a-run-waits-for-approval",
        ),
        pytest.param(
            [(1, CI, PR, 1, "startup_failure"), (2, CI, PR, 2, "skipped")],
            [(2, "skipped")],
            "pending",
            "pending",
            id="label-after-a-run-that-could-not-start",
        ),
        # Neither of two overlapping runs that ended early takes the place of the other.
        pytest.param(
            [(1, CI, PUSH, 1, "cancelled"), (2, CI, PR, 2, "cancelled"), (3, CI, PR, 3, "skipped")],
            [(3, "skipped")],
            "pending",
            "pending",
            id="two-runs-cancelled-before-the-job-registers",
        ),
        pytest.param(
            [(1, CI, PR, 1, "cancelled"), (2, CI, PR, 2, "success")],
            [(2, "skipped")],
            "green",
            "green",
            id="path-filter-after-an-early-cancellation",
        ),
        pytest.param(
            [(1, CI, PR, 1, "cancelled"), (2, CI, PR, 2, "in_progress")],
            [(2, "skipped")],
            "green",
            "green",
            id="path-filter-in-a-run-that-still-goes",
        ),
        pytest.param(
            [(1, CI, PR, 1, "success"), (2, CI, PR, 20, "cancelled"), (3, CI, PR, 21, "skipped")],
            [(1, "success"), (3, "skipped")],
            "green",
            "green",
            id="two-label-events-after-a-pass",
        ),
        pytest.param(
            [(1, OTHER, PR, 1, "cancelled"), (2, CI, PR, 2, "skipped")],
            [(2, "skipped")],
            "green",
            "pending",
            id="unrelated-workflow-cancelled",
        ),
        pytest.param(
            [(1, CI, PR, 1, "success"), (2, CI, PR, 30, "cancelled")],
            [(1, "skipped")],
            "pending",
            "pending",
            id="cancelled-long-after-a-skip",
        ),
        pytest.param(
            [(1, CI, PR, 1, "cancelled"), (2, CI, PR, 2, "success"), (3, CI, PR, 30, "cancelled")],
            [(1, "cancelled"), (2, "skipped")],
            "pending",
            "pending",
            id="cancelled-after-a-skip-replaced-a-cancelled-result",
        ),
        # GitHub reports a job that a cancelled run did not reach as cancelled, not skipped.
        pytest.param(
            [(1, CI, PR, 1, "cancelled")],
            [(1, "skipped")],
            "green",
            "green",
            id="path-filter-in-a-cancelled-run",
        ),
        # The failed run lists the job under another name, e.g. with its matrix values.
        pytest.param(
            [(1, CI, PR, 1, "failure"), (2, CI, PR, 2, "skipped")],
            [(2, "skipped")],
            "green",
            "green",
            id="failed-run-without-this-name",
        ),
        # Another workflow or event does not hide a failure.
        pytest.param(
            [(1, CI, PR, 1, "failure"), (2, OTHER, PR, 2, "success")],
            [(1, "failure"), (2, "success")],
            "red",
            "red",
            id="other-workflow",
        ),
        pytest.param(
            [(1, CI, PUSH, 1, "failure"), (2, CI, PR, 2, "success")],
            [(1, "failure"), (2, "success")],
            "red",
            "red",
            id="other-event",
        ),
        pytest.param([], [(1, "failure"), (2, "success")], "red", "red", id="other-app"),
        pytest.param(
            [(1, CI, PR, 1, "in_progress"), (2, OTHER, PR, 2, "success")],
            [(1, "in_progress"), (2, "success")],
            "pending",
            "pending",
            id="other-workflow-while-running",
        ),
        # R2: a job that timed out is `cancelled`. Without access to the workflow runs, two
        # workflows that share a job name look like one.
        pytest.param(
            [(1, CI, PR, 1, "cancelled"), (2, OTHER, PR, 1, "success")],
            [(1, "cancelled"), (2, "success")],
            "red",
            "green",
            id="timeout-other-workflow",
        ),
        pytest.param(
            [(1, CI, PR, 1, "success"), (2, CI, PR, 30, "cancelled")],
            [(1, "success"), (2, "cancelled")],
            "red",
            "red",
            id="timeout-in-the-newest-run",
        ),
        # A newer run of the same workflow and event, e.g. after close and reopen.
        pytest.param(
            [(1, CI, PR, 1, "failure"), (2, CI, PR, 5, "success")],
            [(1, "failure"), (2, "success")],
            "green",
            "red",
            id="reopen",
        ),
        pytest.param(
            [(1, CI, PR, 1, "failure"), (2, CI, PR, 5, "in_progress")],
            [(1, "failure"), (2, "in_progress")],
            "pending",
            "red",
            id="reopen-going",
        ),
        pytest.param(
            [(1, CI, PR, 1, "success"), (2, CI, PR, 5, "failure")],
            [(1, "success"), (2, "failure")],
            "red",
            "red",
            id="reopen-red",
        ),
        pytest.param(
            [(1, CI, PR, 1, "failure"), (2, CI, PR, 5, "success"), (3, CI, PR, 9, "skipped")],
            [(1, "failure"), (2, "success"), (3, "skipped")],
            "green",
            "red",
            id="reopen-then-label",
        ),
        # R3a: the superseding run did its work and skipped this job, e.g. by path filter.
        pytest.param(
            [(1, CI, PR, 1, "cancelled"), (2, CI, PR, 2, "success")],
            [(1, "cancelled"), (2, "skipped")],
            "green",
            "green",
            id="superseded-then-path-filter",
        ),
        # R3b: `opened` and `labeled` in one second; the run with the higher id was cancelled.
        pytest.param(
            [(1, CI, PR, 1, "success"), (2, CI, PR, 1, "cancelled")],
            [(1, "success"), (2, "cancelled")],
            "green",
            "green",
            id="same-second",
        ),
        # R3c: push and pull_request share a cancelling concurrency group, and the summary
        # job of the cancelled run reports `failure`.
        pytest.param(
            [(1, CI, PUSH, 1, "cancelled"), (2, CI, PR, 2, "success")],
            [(1, "failure"), (2, "success")],
            "green",
            "green",
            id="summary-job",
        ),
        pytest.param(
            [(1, CI, PUSH, 1, "success"), (2, CI, PR, 2, "cancelled")],
            [(1, "success"), (2, "cancelled")],
            "green",
            "green",
            id="pull-request-run-cancelled",
        ),
        pytest.param(
            [(1, CI, PR, 1, "cancelled"), (2, CI, PR, 1, "cancelled")],
            [(1, "cancelled"), (2, "cancelled")],
            "red",
            "red",
            id="both-cancelled",
        ),
        pytest.param(
            [(1, CI, PR, 1, "failure"), (2, CI, PR, 1, "cancelled")],
            [(1, "failure"), (2, "failure")],
            "red",
            "red",
            id="both-red-one-cancelled",
        ),
        # The job passed before its run was cancelled as well.
        pytest.param(
            [(1, CI, PR, 1, "cancelled"), (2, CI, PR, 2, "cancelled")],
            [(1, "cancelled"), (2, "success")],
            "green",
            "green",
            id="passed-in-a-cancelled-run",
        ),
        # The push run is still going, long after its last update.
        pytest.param(
            [(1, CI, PUSH, 1, "in_progress"), (2, CI, PR, 40, "cancelled")],
            [(1, "success"), (2, "cancelled")],
            "green",
            "green",
            id="cancelled-by-a-run-that-still-goes",
        ),
        # The new run has not registered the job yet, because the jobs it `needs` still run.
        # The completion of the cancelled run starts W5 just then.
        pytest.param(
            [(1, CI, PR, 1, "cancelled"), (2, CI, PR, 2, "in_progress")],
            [(1, "cancelled")],
            "pending",
            "pending",
            id="superseded-just-now",
        ),
        # The push run is being cancelled: its job is done, but an `always()` job still runs.
        pytest.param(
            [(1, CI, PUSH, 1, "in_progress"), (2, CI, PR, 2, "success")],
            [(1, "cancelled"), (2, "success")],
            "pending",
            "pending",
            id="cancelled-run-still-ending",
        ),
        pytest.param(
            [(1, CI, PUSH, 1, "in_progress"), (2, CI, PR, 2, "in_progress")],
            [(1, "cancelled")],
            "pending",
            "pending",
            id="cancelled-run-still-ending-and-the-next-has-not-reached-the-job",
        ),
        # No other run can take its place, so waiting for the end changes nothing.
        pytest.param(
            [(1, CI, PR, 1, "in_progress")],
            [(1, "cancelled")],
            "red",
            "red",
            id="timeout-in-a-run-that-still-goes",
        ),
        pytest.param(
            [(1, CI, PR, 1, "in_progress"), (2, CI, PR, 2, "skipped")],
            [(1, "cancelled"), (2, "skipped")],
            "red",
            "red",
            id="label-cancels-a-run-still-ending",
        ),
        pytest.param(
            [(1, CI, PUSH, 1, "in_progress"), (2, CI, PR, 2, "in_progress")],
            [(1, "cancelled"), (2, "cancelled")],
            "red",
            "red",
            id="both-cancelled-and-still-ending",
        ),
        pytest.param(
            [(1, CI, PR, 1, "in_progress"), (2, OTHER, PR, 2, "success")],
            [(1, "cancelled"), (2, "success")],
            "red",
            "pending",
            id="cancelled-run-still-ending-other-workflow",
        ),
        pytest.param(
            [(1, CI, PUSH, 1, "in_progress"), (2, CI, PR, 2, "success")],
            [(1, "failure"), (2, "success")],
            "red",
            "red",
            id="failed-in-a-run-that-still-goes",
        ),
        # A pass stands while another run has yet to reach the job, but it does not hide
        # a newer failure that this run replaces.
        pytest.param(
            [(1, CI, PR, 1, "success"), (2, CI, PR, 2, "in_progress")],
            [(1, "success")],
            "green",
            "green",
            id="passed-before-a-run-that-still-goes",
        ),
        pytest.param(
            [(1, CI, PR, 1, "cancelled"), (2, CI, PR, 2, "success"), (3, CI, PR, 3, "in_progress")],
            [(1, "cancelled"), (2, "success")],
            "green",
            "green",
            id="passed-after-a-cancelled-run-before-one-that-still-goes",
        ),
        pytest.param(
            [(1, CI, PR, 1, "success"), (2, CI, PR, 2, "failure"), (3, CI, PR, 3, "in_progress")],
            [(1, "success"), (2, "failure")],
            "pending",
            "red",
            id="failed-after-a-pass-before-a-run-that-still-goes",
        ),
        pytest.param(
            [(1, CI, PR, 1, "in_progress"), (2, CI, PR, 2, "skipped")],
            [(2, "skipped")],
            "pending",
            "pending",
            id="label-before-the-job-registers",
        ),
        pytest.param(
            [(1, CI, PR, 1, "in_progress")],
            [(1, "skipped")],
            "green",
            "green",
            id="already-skipped-by-a-run-that-still-goes",
        ),
        # R4: an unrelated workflow is still running. (Another job name links them if the
        # workflow runs are unreadable; the check then waits until that workflow is done.)
        pytest.param(
            [(1, CI, PR, 1, "success"), (2, OTHER, PR, 1, "in_progress")],
            [(1, "skipped")],
            "green",
            "pending",
            id="unrelated-workflow-running",
        ),
    ],
)
def test_runs_with_the_same_name(
    workflow_runs: list[tuple[int, int, str, int, str]],
    results: list[tuple[int, str]],
    expected: str,
    private: str,
    fake_client: FakeGitHubClient,
) -> None:
    check_runs = [_run(*result, number=n) for n, result in enumerate(results)]
    # Every workflow run has a first job, which is how the others can be `needed`.
    check_runs += [_run(suite, "success", "Detect changes") for suite, *_ in workflow_runs]
    runs = [_workflow_run(*run) for run in workflow_runs]
    fake_client.workflow_runs_by_sha["sha"] = runs
    fake_client.check_suites["sha"] = [
        {
            "id": run["check_suite_id"],
            "app": {"slug": "github-actions"},
            **{key: run[key] for key in ("created_at", "updated_at", "status", "conclusion")},
        }
        for run in runs
    ]
    config = ChecksConfig(required=("Tests",))
    for ordered in (check_runs, check_runs[::-1]):
        fake_client.errors.clear()
        fake_client.check_runs["sha"] = ordered
        assert _outcome(evaluate_checks_live(fake_client, "org/repo", "sha", config)) == expected
        fake_client.errors["list_workflow_runs"] = GitHubAPIError("no", status_code=403)
        assert _outcome(evaluate_checks_live(fake_client, "org/repo", "sha", config)) == private


@pytest.mark.parametrize("result", ["cancelled", "failure"])
@pytest.mark.parametrize(
    ("ends_as", "expected"), [("cancelled", "green"), ("failure", "red"), (None, "pending")]
)
def test_failure_in_a_run_that_is_being_cancelled(
    result: str, ends_as: str | None, expected: str
) -> None:
    """Whether another run replaces it is open until the run has ended.

    A summary job reports `failure` when the jobs it `needs` were cancelled.
    """
    ending = _workflow_run(1, CI, PUSH, 1, "in_progress")
    if ends_as:
        ending |= {"status": "completed", "conclusion": ends_as}
    runs = [ending, _workflow_run(2, CI, PR, 2, "success")]
    checks = [_run(1, result), _run(1, "cancelled", "Unit"), _run(2, "success")]
    evaluation = evaluate_checks(checks, ("Tests",), load_workflow_runs=runs.copy)
    assert _outcome(evaluation) == expected
    if expected == "pending":
        assert evaluation.details_text() == (
            "Tests=in_progress (another run may take the place of this one once it has ended: "
            "https://github.com/org/repo/1/job/0)"
        )


def test_a_pass_stands_while_another_run_is_being_cancelled() -> None:
    runs = [_workflow_run(1, CI, PUSH, 1, "in_progress"), _workflow_run(2, CI, PR, 2, "success")]
    checks = [_run(1, "skipped"), _run(1, "cancelled", "Unit"), _run(2, "success")]
    evaluation = evaluate_checks(checks, ("Tests",), load_workflow_runs=runs.copy)
    assert _outcome(evaluation) == "green"


def test_reads_the_newest_100_workflow_runs(fake_client: FakeGitHubClient) -> None:
    others = [_workflow_run(n, OTHER, PR, 1, "success") for n in range(10, 108)]
    fake_client.workflow_runs_by_sha["sha"] = [
        *others,
        _workflow_run(2, CI, PR, 2, "success"),
        _workflow_run(1, CI, PR, 1, "failure"),
    ]
    fake_client.check_runs["sha"] = [_run(1, "failure"), _run(2, "success")]
    config = ChecksConfig(required=("Tests",))
    assert _outcome(evaluate_checks_live(fake_client, "org/repo", "sha", config)) == "green"


def test_a_failure_never_disappears_without_a_result() -> None:
    """Green needs a green result, or a skip and nothing that ran."""
    rng = random.Random(121)
    states = ("success", "failure", "cancelled", "skipped", "in_progress")
    outcomes = set()
    for _ in range(20000):
        suites = range(1, rng.randint(1, 4) + 1)
        runs = [
            _workflow_run(
                suite,
                rng.choice((CI, OTHER)),
                rng.choice((PUSH, PR)),
                rng.randint(1, 40),
                rng.choice(states),
            )
            for suite in suites
        ]
        checks = [
            _run(rng.choice(suites), rng.choice(states), number=n) for n in range(rng.randint(1, 4))
        ]
        outcome = _outcome(evaluate_checks(checks, ("Tests",), load_workflow_runs=runs.copy))
        outcomes.add(outcome)
        seen = {check["conclusion"] for check in checks}
        if outcome == "green" and "success" not in seen:
            assert "failure" not in seen, (runs, checks)
            assert "skipped" in seen, (runs, checks)
    assert outcomes == {"green", "red", "pending"}


def test_skipped_run_counts_only_when_nothing_else_ran() -> None:
    strict = ("success",)
    skipped = _run(2, "skipped")
    assert _outcome(evaluate_checks([skipped], ("Tests",), strict)) == "red"
    ran = [_run(1, "success"), skipped]
    assert _outcome(evaluate_checks(ran, ("Tests",), strict)) == "green"


def test_details_name_the_run_that_blocks() -> None:
    def details(*runs: dict[str, Any]) -> str:
        return evaluate_checks(runs, ("Tests",)).details_text()

    assert details(_run(1, "failure")) == "Tests=failure"
    assert details() == "Tests=missing"
    assert details(_run(1, "success"), _run(2, "success")) == "Tests=success"
    red = "Tests=failure (2 runs have this name, this one blocks: https://github.com/org/repo/1/job/0)"
    assert details(_run(1, "failure"), _run(2, "success")) == red
    # A failure is final, so it is reported before a run that is still going.
    assert details(_run(1, "failure"), _run(2, "in_progress")) == red


def test_other_apps_never_replace_a_workflow_run(fake_client: FakeGitHubClient) -> None:
    """Without access to the workflow runs, only the suite tells which app ran a check."""
    old = _workflow_run(1, CI, PR, 1, "cancelled")
    new = _workflow_run(2, CI, PR, 2, "success")
    fake_client.errors["list_workflow_runs"] = GitHubAPIError("no", status_code=403)
    fake_client.check_runs["sha"] = [_run(1, "cancelled"), _run(2, "success")]
    config = ChecksConfig(required=("Tests",))
    for slug, expected in (("github-actions", "green"), ("some-app", "red")):
        fake_client.check_suites["sha"] = [
            {**run, "id": run["check_suite_id"], "app": {"slug": app}}
            for run, app in ((old, "github-actions"), (new, slug))
        ]
        assert _outcome(evaluate_checks_live(fake_client, "org/repo", "sha", config)) == expected


def test_details_link_the_run_that_has_not_reached_the_job() -> None:
    runs = [_workflow_run(1, CI, PR, 1, "in_progress"), _workflow_run(2, CI, PR, 2, "skipped")]
    evaluation = evaluate_checks([_run(2, "skipped")], ("Tests",), load_workflow_runs=runs.copy)
    assert evaluation.details_text() == (
        "Tests=in_progress (a workflow run has not reached this job yet: "
        "https://github.com/org/repo/1)"
    )


def test_run_cancelled_before_any_job_registered(fake_client: FakeGitHubClient) -> None:
    runs = [_workflow_run(1, CI, PR, 1, "cancelled"), _workflow_run(2, CI, PR, 2, "skipped")]
    fake_client.workflow_runs_by_sha["sha"] = runs
    fake_client.check_runs["sha"] = [_run(2, "skipped")]
    config = ChecksConfig(required=("Tests",))
    evaluation = evaluate_checks_live(fake_client, "org/repo", "sha", config)
    assert _outcome(evaluation) == "pending"
    assert evaluation.details_text() == (
        "Tests=missing (a workflow run ended before it reached this job: "
        "https://github.com/org/repo/1)"
    )
    # The way out: a re-run stays in its suite and reports a result.
    runs[0] |= {"conclusion": "success"}
    fake_client.check_runs["sha"].append(_run(1, "success"))
    assert _outcome(evaluate_checks_live(fake_client, "org/repo", "sha", config)) == "green"


@pytest.mark.parametrize("status_code", [403, 404])
@pytest.mark.parametrize(
    ("state", "details"),
    [
        ("in_progress", "Tests=in_progress (a workflow run has not reached this job yet: {})"),
        ("cancelled", "Tests=missing (a workflow run ended before it reached this job: {})"),
    ],
)
def test_details_link_the_workflow_run_without_access_to_it(
    fake_client: FakeGitHubClient, status_code: int, state: str, details: str
) -> None:
    runs = [_workflow_run(1, CI, PR, 1, state), _workflow_run(2, CI, PR, 2, "skipped")]
    first_job = _run(1, "success", "Detect changes")
    skipped = [_run(2, "skipped"), _run(2, "skipped", "Detect changes")]
    fake_client.errors["list_workflow_runs"] = GitHubAPIError("no", status_code=status_code)
    # A check suite has no web page. Its `url` is for the API.
    fake_client.check_suites["sha"] = [
        {
            "id": run["check_suite_id"],
            "app": {"slug": "github-actions"},
            "url": f"https://api.github.com/repos/org/repo/check-suites/{run['check_suite_id']}",
            **{key: run[key] for key in ("created_at", "updated_at", "status", "conclusion")},
        }
        for run in runs
    ]
    config = ChecksConfig(required=("Tests",))

    def text(*check_runs: dict[str, Any]) -> str:
        fake_client.check_runs["sha"] = [*check_runs, *skipped]
        return evaluate_checks_live(fake_client, "org/repo", "sha", config).details_text()

    # A workflow can add check runs to a suite through the API. Their URLs name no run.
    by_api = {**first_job, "id": 7, "html_url": "https://github.com/org/repo/runs/7"}
    assert text(first_job, by_api) == details.format("https://github.com/org/repo/1")
    assert text(by_api, first_job) == details.format("https://github.com/org/repo/1")
    assert text(by_api) == details.format("check suite 1")


def test_a_check_does_not_depend_on_the_other_required_checks(
    fake_client: FakeGitHubClient,
) -> None:
    """A skipped or failed check makes the evaluation read the workflow runs."""
    runs = [_workflow_run(1, CI, PR, 1, "success"), _workflow_run(2, CI, PR, 2, "in_progress")]
    fake_client.workflow_runs_by_sha["sha"] = runs
    fake_client.check_runs["sha"] = [_run(1, "success"), _run(1, "failure", "Lint")]
    for required in (("Tests",), ("Tests", "Lint")):
        config = ChecksConfig(required=required)
        evaluation = evaluate_checks_live(fake_client, "org/repo", "sha", config)
        assert evaluation.checks[0].is_green, required


def test_workflow_runs_are_read_only_when_they_can_change_the_outcome(
    fake_client: FakeGitHubClient,
) -> None:
    config = ChecksConfig(required=("Tests", "Lint"))

    def requests(*states: str) -> int:
        fake_client.check_runs["sha"] = [
            _run(suite, state, name)
            for suite, state in enumerate(states, start=1)
            for name in config.required
        ]
        fake_client.workflow_run_queries.clear()
        evaluate_checks_live(fake_client, "org/repo", "sha", config)
        return len(fake_client.workflow_run_queries)

    assert requests("success") == requests("in_progress") == 0
    assert requests("success", "in_progress") == 0
    fake_client.check_runs["sha"].append(_run(1, "skipped", "Not required"))
    fake_client.check_runs["sha"] = [
        run for run in fake_client.check_runs["sha"] if run["status"] == "completed"
    ]
    assert _outcome(evaluate_checks_live(fake_client, "org/repo", "sha", config)) == "green"
    assert fake_client.workflow_run_queries == []
    # Two checks need the answer, one request provides it.
    assert requests("failure") == requests("skipped") == 1
    assert requests("failure", "success") == 1
    # `--wait` polls for as long as another check runs, whatever was skipped.
    fake_client.workflow_run_queries.clear()
    fake_client.check_runs["sha"] = [_run(1, "skipped"), _run(1, "in_progress", "Lint")]
    pending = evaluate_checks_live(fake_client, "org/repo", "sha", config)
    assert (_outcome(pending), fake_client.workflow_run_queries) == ("pending", [])


@pytest.mark.parametrize("status_code", [429, 500, None])
def test_outage_is_not_a_red_check(fake_client: FakeGitHubClient, status_code: int | None) -> None:
    """W5 would start a fix for a red check."""
    fake_client.check_runs["sha"] = [_run(1, "failure")]
    fake_client.errors["list_workflow_runs"] = GitHubAPIError("no", status_code=status_code)
    with pytest.raises(GitHubAPIError):
        evaluate_checks_live(fake_client, "org/repo", "sha", ChecksConfig(required=("Tests",)))


def test_rate_limit_is_not_mistaken_for_a_missing_permission(
    fake_client: FakeGitHubClient,
) -> None:
    fake_client.check_runs["sha"] = [_run(1, "failure")]
    for method in ("list_workflow_runs", "list_check_suites"):
        fake_client.errors[method] = GitHubAPIError("rate limit", status_code=403)
    with pytest.raises(GitHubAPIError):
        evaluate_checks_live(fake_client, "org/repo", "sha", ChecksConfig(required=("Tests",)))


@pytest.mark.parametrize(
    ("status_code", "failures", "expected"),
    [
        pytest.param(502, 2, "green", id="server-error"),
        pytest.param(None, 2, "green", id="network-error"),
        pytest.param(502, 99, None, id="outage-until-the-deadline"),
        pytest.param(403, 1, None, id="no-permission-or-rate-limit"),
    ],
)
def test_wait_survives_a_short_outage(
    fake_client: FakeGitHubClient,
    monkeypatch: pytest.MonkeyPatch,
    status_code: int | None,
    failures: int,
    expected: str | None,
) -> None:
    calls = 0

    def list_check_runs(repo: str, ref: str) -> list[dict[str, Any]]:
        nonlocal calls
        calls += 1
        if calls <= failures:
            raise GitHubAPIError("no", status_code=status_code)
        return [_run(1, "success")]

    monkeypatch.setattr(fake_client, "list_check_runs", list_check_runs)
    config = ChecksConfig(required=("Tests",), poll_interval_seconds=5, poll_timeout_seconds=20)
    now = [0.0]

    def wait() -> CheckEvaluation:
        return wait_for_checks(
            fake_client,
            "org/repo",
            "sha",
            config,
            monotonic=lambda: now[0],
            sleep=lambda seconds: now.__setitem__(0, now[0] + seconds),
        )

    if expected:
        assert _outcome(wait()) == expected
        assert now[0] == 5 * failures
    else:
        with pytest.raises(GitHubAPIError):
            wait()
        assert now[0] == (20 if status_code == 502 else 0)


@pytest.mark.parametrize(
    ("conclusion", "outdated_after", "ends_at", "polls"),
    [
        # Looks once a minute, not each time it reads the checks.
        ("", 70, 120, [60, 120]),
        ("", 10_000, 300, [60, 120, 180, 240, 300]),
        # A result counts more than a push in the same moment.
        ("success", 0, 0, []),
    ],
)
def test_wait_for_checks_ends_when_nobody_needs_the_result(
    fake_client: FakeGitHubClient,
    conclusion: str,
    outdated_after: int,
    ends_at: int,
    polls: list[int],
) -> None:
    run = _run(1, conclusion) if conclusion else {"name": "Tests", "status": "in_progress"}
    fake_client.check_runs["sha"] = [run]
    config = ChecksConfig(required=("Tests",), poll_interval_seconds=15, poll_timeout_seconds=300)
    now = [0.0]
    asked: list[float] = []

    def is_outdated() -> bool:
        asked.append(now[0])
        return now[0] >= outdated_after

    result = wait_for_checks(
        fake_client,
        "org/repo",
        "sha",
        config,
        is_outdated=is_outdated,
        monotonic=lambda: now[0],
        sleep=lambda seconds: now.__setitem__(0, now[0] + seconds),
    )
    assert now[0] == ends_at and asked == polls
    assert result.all_green is bool(conclusion)
    assert result.timed_out is (ends_at == 300)


def test_wait_for_checks_survives_an_outage_while_it_looks_for_a_push(
    fake_client: FakeGitHubClient,
) -> None:
    fake_client.check_runs["sha"] = [{"name": "Tests", "status": "in_progress"}]
    config = ChecksConfig(required=("Tests",), poll_interval_seconds=15, poll_timeout_seconds=300)
    now = [0.0]
    answers: list[Any] = [GitHubAPIError("down", status_code=502), True]

    def is_outdated() -> bool:
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return bool(answer)

    wait_for_checks(
        fake_client,
        "org/repo",
        "sha",
        config,
        is_outdated=is_outdated,
        monotonic=lambda: now[0],
        sleep=lambda seconds: now.__setitem__(0, now[0] + seconds),
    )
    assert now[0] == 120 and not answers
