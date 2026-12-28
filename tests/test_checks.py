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


def test_evaluate_checks_selects_latest_run_by_started_or_created_at() -> None:
    runs = [
        # Older failed attempt, newer succeeded re-run -> should be green
        {
            "id": 1,
            "name": "Unit Tests",
            "status": "completed",
            "conclusion": "failure",
            "started_at": "2026-10-01T10:00:00Z",
        },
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

# Check suites, one per workflow run. A higher id was created later.
PUSH, PR, PR_AGAIN, OTHER, APP = 10, 20, 30, 40, 50
WORKFLOW_RUNS = [
    {"check_suite_id": PUSH, "workflow_id": 1, "event": "push"},
    {"check_suite_id": PR, "workflow_id": 1, "event": "pull_request"},
    {"check_suite_id": PR_AGAIN, "workflow_id": 1, "event": "pull_request"},
    {"check_suite_id": OTHER, "workflow_id": 2, "event": "pull_request"},
    # APP is the suite of another GitHub App, which has no workflow run.
]


def _run(suite: int, state: str, minute: int, name: str = "Tests") -> dict[str, Any]:
    done = state not in ("queued", "in_progress")
    return {
        "id": suite * 1000 + minute,
        "name": name,
        "status": "completed" if done else state,
        "conclusion": state if done else None,
        "started_at": f"2026-10-01T10:{minute:02d}:00Z",
        "check_suite": {"id": suite},
        "html_url": f"https://github.com/org/repo/{suite}/{minute}",
    }


def _outcome(evaluation: CheckEvaluation) -> str:
    if evaluation.all_green:
        return "green"
    return "red" if evaluation.any_failed else "pending"


@pytest.mark.parametrize(
    ("runs", "expected", "without_workflow_runs"),
    [
        # One workflow run: the latest attempt counts, whatever the others said.
        pytest.param([(PR, "success", 1)], "green", "green", id="single-green"),
        pytest.param([(PR, "failure", 1)], "red", "red", id="single-red"),
        pytest.param([(PR, "cancelled", 1)], "red", "red", id="single-cancelled"),
        pytest.param([(PR, "skipped", 1)], "green", "green", id="single-skipped"),
        pytest.param([(PR, "in_progress", 1)], "pending", "pending", id="single-running"),
        pytest.param([(PR, "failure", 1), (PR, "success", 5)], "green", "green", id="re-run"),
        pytest.param(
            [(PR, "failure", 1), (PR, "queued", 5)], "pending", "pending", id="re-run-going"
        ),
        pytest.param([(PR, "success", 1), (PR, "failure", 5)], "red", "red", id="re-run-red"),
        # A skipped run never outweighs another result.
        pytest.param(
            [(PR, "failure", 1), (PR_AGAIN, "skipped", 2)], "red", "red", id="label-event-skips"
        ),
        pytest.param(
            [(PR, "in_progress", 1), (PR_AGAIN, "skipped", 2)],
            "pending",
            "pending",
            id="label-event-skips-while-running",
        ),
        pytest.param(
            [(PR, "cancelled", 1), (PR_AGAIN, "skipped", 2)], "red", "red", id="label-event-cancels"
        ),
        pytest.param(
            [(PUSH, "failure", 1), (PR, "skipped", 2)], "red", "red", id="skipped-in-pull-request"
        ),
        pytest.param(
            [(PR, "success", 1), (PR_AGAIN, "skipped", 2)], "green", "green", id="green-then-skip"
        ),
        pytest.param(
            [(PUSH, "skipped", 1), (PR, "skipped", 2)], "green", "green", id="skipped-everywhere"
        ),
        # Another event or workflow does not replace a result.
        pytest.param([(PR, "failure", 1), (PUSH, "success", 2)], "red", "red", id="late-push"),
        pytest.param([(PUSH, "failure", 1), (PR, "success", 2)], "red", "red", id="red-push"),
        pytest.param([(PR, "failure", 1), (OTHER, "success", 2)], "red", "red", id="workflow"),
        pytest.param([(PR, "failure", 1), (APP, "success", 2)], "red", "red", id="other-app"),
        pytest.param(
            [(PR, "in_progress", 1), (OTHER, "success", 2)], "pending", "pending", id="still-going"
        ),
        pytest.param([(PUSH, "success", 1), (PR, "success", 2)], "green", "green", id="both-green"),
        # Re-running the failed job clears it, although the other run started later.
        pytest.param(
            [(PUSH, "failure", 1), (PR, "success", 2), (PUSH, "success", 5)],
            "green",
            "green",
            id="re-run-of-red-push",
        ),
        # A new run of the same workflow and event replaces a failure. A token that
        # cannot read workflow runs does not see that, so the failure stands.
        pytest.param([(PR, "failure", 1), (PR_AGAIN, "success", 5)], "green", "red", id="reopen"),
        pytest.param(
            [(PR, "failure", 1), (PR_AGAIN, "in_progress", 5)], "pending", "red", id="reopen-going"
        ),
        pytest.param(
            [(PR, "failure", 1), (PR_AGAIN, "success", 5), (OTHER, "skipped", 6)],
            "green",
            "red",
            id="reopen-and-skip",
        ),
        pytest.param([(PR, "success", 1), (PR_AGAIN, "failure", 5)], "red", "red", id="reopen-red"),
        pytest.param(
            [(PR_AGAIN, "success", 3), (PR, "failure", 5)], "red", "red", id="old-run-re-run-red"
        ),
        pytest.param(
            [(PR_AGAIN, "failure", 3), (PR, "success", 5)], "red", "red", id="old-run-re-run-green"
        ),
        # A cancelled run yields to one that started later, but not to an earlier one.
        pytest.param(
            [(PUSH, "cancelled", 1), (PR, "success", 2)], "green", "green", id="shared-concurrency"
        ),
        # The suite ids of two simultaneous events need not match the cancelling order.
        pytest.param(
            [(PR, "cancelled", 1), (PUSH, "success", 2)], "green", "green", id="cancel-order"
        ),
        pytest.param(
            [(PUSH, "cancelled", 1), (PR, "in_progress", 2)], "pending", "pending", id="cancel-run"
        ),
        pytest.param(
            [(PUSH, "success", 1), (PR, "cancelled", 2)], "red", "red", id="newest-cancelled"
        ),
        pytest.param(
            [(PUSH, "failure", 1), (PR, "cancelled", 2), (PR_AGAIN, "success", 3)],
            "red",
            "red",
            id="cancelled-between",
        ),
    ],
)
def test_runs_with_the_same_name(
    runs: list[tuple[int, str, int]], expected: str, without_workflow_runs: str
) -> None:
    check_runs = [_run(*run) for run in runs]
    for ordered in (check_runs, check_runs[::-1]):
        known = evaluate_checks(ordered, ("Tests",), load_workflow_runs=lambda: WORKFLOW_RUNS)
        assert _outcome(known) == expected
        assert _outcome(evaluate_checks(ordered, ("Tests",))) == without_workflow_runs


def test_new_rule_is_never_laxer_than_the_latest_run() -> None:
    """Before REC-121 only the run that started last counted."""
    rng = random.Random(121)
    states = ("success", "failure", "cancelled", "skipped", "in_progress", "neutral")
    outcomes = set()
    for _ in range(5000):
        minutes = rng.sample(range(60), rng.randint(1, 5))
        suites = (PUSH, PR, PR_AGAIN, OTHER, APP)
        runs = [_run(rng.choice(suites), rng.choice(states), minute) for minute in minutes]
        latest = max(runs, key=lambda run: run["started_at"])
        new = evaluate_checks(runs, ("Tests",), load_workflow_runs=lambda: WORKFLOW_RUNS)
        outcomes.add(_outcome(new))
        if new.all_green:
            assert latest["conclusion"] in ("success", "neutral", "skipped"), runs
    assert outcomes == {"green", "red", "pending"}


def test_skipped_run_waits_for_a_job_that_is_not_registered_yet() -> None:
    """GitHub creates the check run of a job only when the jobs it `needs` are done."""
    skipped = [_run(PR_AGAIN, "skipped", 2, "Lint"), _run(PR_AGAIN, "skipped", 2)]

    def outcome(*others: dict[str, Any]) -> str:
        return _outcome(evaluate_checks([*others, *skipped], ("Tests",)))

    evaluation = evaluate_checks([_run(PR, "in_progress", 1, "Lint"), *skipped], ("Tests",))
    assert _outcome(evaluation) == "pending"
    assert "https://github.com/org/repo/20/1" in evaluation.details_text()
    assert outcome(_run(PR, "success", 1, "Lint")) == "green"
    # That run has already decided to skip the job.
    assert outcome(_run(PR, "in_progress", 1, "Lint"), _run(PR, "skipped", 1)) == "green"
    # W2 runs on the same commit while it waits, and must not wait for itself.
    assert outcome(_run(OTHER, "in_progress", 1, "Automated PR review (W2)")) == "green"


def test_skipped_run_counts_only_when_nothing_else_ran() -> None:
    strict = ("success",)
    skipped = _run(PR_AGAIN, "skipped", 2)
    assert _outcome(evaluate_checks([skipped], ("Tests",), strict)) == "red"
    ran = [_run(PR, "success", 1), skipped]
    assert _outcome(evaluate_checks(ran, ("Tests",), strict)) == "green"


def test_details_name_the_run_that_blocks() -> None:
    def details(*runs: dict[str, Any]) -> str:
        return evaluate_checks(runs, ("Tests",)).details_text()

    assert details(_run(PR, "failure", 1)) == "Tests=failure"
    assert details() == "Tests=missing"
    assert details(_run(PR, "success", 1), _run(PUSH, "success", 2)) == "Tests=success"
    red = "Tests=failure (2 runs have this name, this one blocks: https://github.com/org/repo/20/1)"
    assert details(_run(PR, "failure", 1), _run(PUSH, "success", 2)) == red
    # A failure is final, so it is reported before a run that is still going.
    assert details(_run(PR, "failure", 1), _run(PUSH, "in_progress", 2)) == red


def test_workflow_runs_are_read_only_when_they_can_decide(fake_client: FakeGitHubClient) -> None:
    config = ChecksConfig(required=("Tests", "Lint"))
    fake_client.workflow_runs_by_sha["sha"] = WORKFLOW_RUNS

    def evaluate(*runs: dict[str, Any]) -> tuple[str, int]:
        fake_client.check_runs["sha"] = list(runs)
        fake_client.workflow_run_queries.clear()
        outcome = _outcome(evaluate_checks_live(fake_client, "org/repo", "sha", config))
        return outcome, len(fake_client.workflow_run_queries)

    lint = _run(PR, "success", 1, "Lint")
    assert evaluate(lint, _run(PR, "success", 1)) == ("green", 0)
    assert evaluate(lint, _run(PR, "failure", 1)) == ("red", 0)
    assert evaluate(lint, _run(PR, "failure", 1), _run(PR_AGAIN, "skipped", 2)) == ("red", 0)
    assert evaluate(lint, _run(PUSH, "success", 1), _run(PR, "failure", 2)) == ("red", 0)
    # Two checks need the answer, one request provides it.
    reopened = [_run(PR_AGAIN, "success", 5, name) for name in ("Tests", "Lint")]
    failed = [_run(PR, "failure", 1, name) for name in ("Tests", "Lint")]
    assert evaluate(*failed, *reopened) == ("green", 1)


@pytest.mark.parametrize("status_code", [403, 404, 500, None])
def test_unreadable_workflow_runs_never_turn_a_failure_green(
    fake_client: FakeGitHubClient, monkeypatch: pytest.MonkeyPatch, status_code: int | None
) -> None:
    def fail(*_: Any, **__: Any) -> list[dict[str, Any]]:
        raise GitHubAPIError("no", status_code=status_code)

    monkeypatch.setattr(fake_client, "list_workflow_runs", fail)
    fake_client.check_runs["sha"] = [_run(PR, "failure", 1), _run(PR_AGAIN, "success", 5)]
    config = ChecksConfig(required=("Tests",))
    if status_code in (403, 404):
        # W2-W5 tokens may not read workflow runs in a private repository.
        evaluation = evaluate_checks_live(fake_client, "org/repo", "sha", config)
        assert _outcome(evaluation) == "red"
    else:
        # An outage is not a red check; W5 would start a fix for it.
        with pytest.raises(GitHubAPIError):
            evaluate_checks_live(fake_client, "org/repo", "sha", config)
