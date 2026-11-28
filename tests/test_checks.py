"""Tests for check-run evaluation, re-run timestamp selection, and fast-fail polling."""

from __future__ import annotations

from recursion_foundry_ci.checks import evaluate_checks, wait_for_checks
from recursion_foundry_ci.config import ChecksConfig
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
