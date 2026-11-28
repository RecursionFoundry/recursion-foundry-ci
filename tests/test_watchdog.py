"""Tests for W6 flag-only idempotent watchdog evaluation and client-wired scanning."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from recursion_foundry_ci.config import Config
from recursion_foundry_ci.github import GitHubAPIError
from recursion_foundry_ci.markers import MARKER_WATCHDOG_FLAGGED
from recursion_foundry_ci.watchdog import (
    WatchdogAllFetchesFailedError,
    evaluate_watchdog_candidate,
    run_watchdog_scan,
)
from tests.conftest import FakeGitHubClient

NOW = datetime(2026, 10, 10, 12, 0, 0, tzinfo=UTC)
OLD_TS = "2026-10-10T06:00:00Z"  # 6h ago (> 180 min grace window)
RECENT_TS = "2026-10-10T11:30:00Z"  # 30m ago (< 180 min grace window)


def _stuck_pr(pr_number: int = 10, state: str = "OPEN") -> dict[str, object]:
    return {
        "number": pr_number,
        "state": state,
        "head": {"ref": f"agent/issue-{pr_number}", "sha": f"sha-{pr_number}"},
        "labels": [{"name": "ai-pr"}],
    }


def _cr_reviews(ts: str = OLD_TS, include_commented_after: bool = False) -> list[dict[str, object]]:
    items: list[dict[str, object]] = [
        {
            "id": 500,
            "user": {"login": "ci-reviewer[bot]"},
            "state": "CHANGES_REQUESTED",
            "commit_id": "sha-10",
            "submitted_at": ts,
        }
    ]
    if include_commented_after:
        items.append(
            {
                "id": 501,
                "user": {"login": "ci-reviewer[bot]"},
                "state": "COMMENTED",
                "commit_id": "sha-10",
                "submitted_at": "2026-10-10T06:05:00Z",
            }
        )
    return items


def test_watchdog_detects_stuck_signature_ignoring_commented_hygiene_and_uppercase_open(
    sample_config: Config,
) -> None:
    ev = evaluate_watchdog_candidate(
        pr_number=10,
        branch="agent/issue-10",
        pr_data=_stuck_pr(10, state="OPEN"),
        reviews=_cr_reviews(OLD_TS, include_commented_after=True),
        workflow_runs=[
            {"name": "CI", "status": "completed", "conclusion": "success", "updated_at": OLD_TS}
        ],
        check_runs=[{"name": "Unit Tests", "status": "completed", "completed_at": OLD_TS}],
        issue_events=[{"event": "labeled", "label": {"name": "ai-pr"}, "created_at": OLD_TS}],
        comments=[],
        config=sample_config,
        now=NOW,
    )
    assert ev.stuck is True
    assert ev.should_ensure_label is True
    assert ev.should_notify is True
    assert ev.reflag is False


def test_watchdog_blocks_on_recent_check_runs_w5_proxy_and_label_events(
    sample_config: Config,
) -> None:
    # Recent check run -> proxy for W5 workflow_run still acting
    ev_check = evaluate_watchdog_candidate(
        pr_number=10,
        branch="agent/issue-10",
        pr_data=_stuck_pr(10),
        reviews=_cr_reviews(OLD_TS),
        workflow_runs=[],
        check_runs=[{"name": "Unit Tests", "status": "completed", "completed_at": RECENT_TS}],
        issue_events=[],
        comments=[],
        config=sample_config,
        now=NOW,
    )
    assert ev_check.stuck is False
    assert "checks=True" in ev_check.reason

    # Recent loop-label event -> active
    ev_lbl = evaluate_watchdog_candidate(
        pr_number=10,
        branch="agent/issue-10",
        pr_data=_stuck_pr(10),
        reviews=_cr_reviews(OLD_TS),
        workflow_runs=[],
        check_runs=[],
        issue_events=[
            {"event": "unlabeled", "label": {"name": "ai-review-pending"}, "created_at": RECENT_TS}
        ],
        comments=[],
        config=sample_config,
        now=NOW,
    )
    assert ev_lbl.stuck is False
    assert "label_events=True" in ev_lbl.reason


def test_watchdog_idempotency_and_reflag_after_new_bot_review(sample_config: Config) -> None:
    # Already flagged AFTER latest review -> ensure label only, do NOT re-notify
    ev_idem = evaluate_watchdog_candidate(
        pr_number=10,
        branch="agent/issue-10",
        pr_data=_stuck_pr(10),
        reviews=_cr_reviews("2026-10-10T06:00:00Z"),
        workflow_runs=[],
        check_runs=[],
        issue_events=[],
        comments=[
            {
                "body": f"{MARKER_WATCHDOG_FLAGGED}\nprior",
                "created_at": "2026-10-10T07:00:00Z",
                "user": {"login": "github-actions[bot]"},
            }
        ],
        config=sample_config,
        now=NOW,
    )
    assert ev_idem.stuck is True
    assert ev_idem.should_ensure_label is True
    assert ev_idem.should_notify is False
    assert ev_idem.reflag is False

    # New bot review arrived AFTER previous flag -> re-notify!
    ev_reflag = evaluate_watchdog_candidate(
        pr_number=10,
        branch="agent/issue-10",
        pr_data=_stuck_pr(10),
        reviews=_cr_reviews("2026-10-10T08:00:00Z"),
        workflow_runs=[],
        check_runs=[],
        issue_events=[],
        comments=[
            {
                "body": f"{MARKER_WATCHDOG_FLAGGED}\nprior",
                "created_at": "2026-10-10T07:00:00Z",
                "user": {"login": "github-actions[bot]"},
            }
        ],
        config=sample_config,
        now=NOW,
    )
    assert ev_reflag.stuck is True
    assert ev_reflag.should_notify is True
    assert ev_reflag.reflag is True


def test_watchdog_scan_branch_fallback_flag_only_and_all_fetches_failed(
    fake_client: FakeGitHubClient,
    sample_config: Config,
) -> None:
    fake_client.prs[10] = _stuck_pr(10)
    fake_client.reviews[10] = _cr_reviews(OLD_TS)
    # Empty workflow runs for SHA -> triggers defensive branch fallback query
    fake_client.workflow_runs_by_sha["sha-10"] = []
    fake_client.workflow_runs_by_branch["agent/issue-10"] = [
        {
            "name": "CI",
            "status": "completed",
            "conclusion": "success",
            "updated_at": OLD_TS,
            "html_url": "https://example/run/1",
        }
    ]
    fake_client.check_runs["sha-10"] = []
    fake_client.issue_events[10] = []
    fake_client.comments[10] = []

    notified: list[tuple[int, str]] = []
    report = run_watchdog_scan(
        fake_client,
        "org/repo",
        sample_config,
        dry_run=False,
        now=NOW,
        notify_callback=lambda pr, msg: notified.append((pr, msg)),
    )
    assert report.flagged_prs == (10,)
    # Verified SHA query + branch fallback query
    assert fake_client.workflow_run_queries == [("sha-10", None), (None, "agent/issue-10")]
    # Flag-only: ONLY `needs-human` added, never any loop trigger label
    assert fake_client.added_labels == [("org/repo", 10, ["needs-human"])]
    assert len(fake_client.posted_comments) == 1
    assert MARKER_WATCHDOG_FLAGGED in fake_client.posted_comments[0][2]
    assert len(notified) == 1

    # All candidate fetches failing must raise WatchdogAllFetchesFailedError
    broken_client = FakeGitHubClient()
    broken_client.prs[20] = _stuck_pr(20)
    broken_client.pr_errors[20] = GitHubAPIError("503 service unavailable")
    with pytest.raises(WatchdogAllFetchesFailedError, match="Every candidate PR fetch failed"):
        run_watchdog_scan(broken_client, "org/repo", sample_config, dry_run=True, now=NOW)


def test_watchdog_scan_no_verdict_stranding_signature(
    fake_client: FakeGitHubClient,
    sample_config: Config,
) -> None:
    """First-review stranding: ai-pr + no loop labels + NO bot verdict at all
    (R-13) must be flagged after the grace window, not silently ignored."""
    fake_client.prs[30] = _stuck_pr(30)
    fake_client.reviews[30] = []  # no verdict ever submitted
    fake_client.workflow_runs_by_sha["sha-30"] = []
    fake_client.workflow_runs_by_branch["agent/issue-30"] = []
    fake_client.check_runs["sha-30"] = []
    fake_client.issue_events[30] = []
    fake_client.comments[30] = []

    report = run_watchdog_scan(fake_client, "org/repo", sample_config, dry_run=True, now=NOW)
    cand = next(c for c in report.candidates if c.pr_number == 30)
    assert cand.stuck is True
    assert cand.reason == "stuck_no_verdict"
    assert report.flagged_prs == (30,)


def test_watchdog_scan_fails_loudly_on_mutation_errors(
    fake_client: FakeGitHubClient,
    sample_config: Config,
) -> None:
    """A flagged PR whose needs-human label mutation fails must fail the scan
    (exit non-zero upstream) instead of silently losing the escalation (R-18)."""
    fake_client.prs[40] = _stuck_pr(40)
    fake_client.reviews[40] = _cr_reviews(OLD_TS)
    fake_client.workflow_runs_by_sha["sha-40"] = []
    fake_client.workflow_runs_by_branch["agent/issue-40"] = []
    fake_client.check_runs["sha-40"] = []
    fake_client.issue_events[40] = []
    fake_client.comments[40] = []
    fake_client.label_errors[40] = GitHubAPIError("403 resource not accessible")

    with pytest.raises(WatchdogAllFetchesFailedError, match="mutation"):
        run_watchdog_scan(fake_client, "org/repo", sample_config, dry_run=False, now=NOW)
