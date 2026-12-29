"""Tests for W6 flag-only idempotent watchdog evaluation and client-wired scanning."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from recursion_foundry_ci.config import (
    Config,
    JiraConfig,
    LinearConfig,
    PrAdmissionConfig,
    TrackerConfig,
)
from recursion_foundry_ci.github import GitHubAPIError
from recursion_foundry_ci.linear import LinearAPIError
from recursion_foundry_ci.markers import (
    MARKER_MIRROR_NEEDS_HUMAN,
    MARKER_MIRROR_REQUEUED,
    MARKER_TEST_FIX_ATTEMPT,
    MARKER_WATCHDOG_FLAGGED,
)
from recursion_foundry_ci.preflight import check_pr_preflight
from recursion_foundry_ci.tracker import TrackerAPIError
from recursion_foundry_ci.watchdog import (
    WatchdogAllFetchesFailedError,
    _has_active_label_events,
    evaluate_watchdog_candidate,
    format_watchdog_comment,
    run_orphan_sweep,
    run_watchdog_scan,
)
from tests.conftest import FakeGitHubClient, FakeIssueTrackerClient, make_tracker_issue

NOW = datetime(2026, 10, 10, 12, 0, 0, tzinfo=UTC)
OLD_TS = "2026-10-10T06:00:00Z"  # 6h ago (> 180 min grace window)
RECENT_TS = "2026-10-10T11:30:00Z"  # 30m ago (< 180 min grace window)


def _stuck_pr(pr_number: int = 10, state: str = "OPEN") -> dict[str, object]:
    return {
        "number": pr_number,
        "state": state,
        "head": {
            "ref": f"agent/issue-{pr_number}",
            "sha": f"sha-{pr_number}",
            "repo": {"full_name": "org/repo"},
        },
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
        repo="org/repo",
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


def test_watchdog_surfaces_merge_conflict_in_flag_comment(sample_config: Config) -> None:
    """REC-88: a stuck candidate whose head cannot be merged into its base is
    surfaced as CONFLICTING in the flag comment (both REST and GraphQL payload
    shapes), and unresolved/mergeable heads keep the comment unchanged."""
    # REST payload shape: mergeable=false + mergeable_state="dirty".
    rest_pr = {**_stuck_pr(10), "mergeable": False, "mergeable_state": "dirty"}
    ev_rest = evaluate_watchdog_candidate(
        repo="org/repo",
        pr_number=10,
        branch="agent/issue-10",
        pr_data=rest_pr,
        reviews=_cr_reviews(OLD_TS),
        workflow_runs=[],
        check_runs=[],
        issue_events=[],
        comments=[],
        config=sample_config,
        now=NOW,
    )
    assert ev_rest.stuck is True
    assert ev_rest.mergeable_conflicting is True
    comment = format_watchdog_comment(ev_rest, sample_config, OLD_TS)
    assert "CONFLICTING with the base branch" in comment
    assert "needs-human" in comment and "re-add the trigger label" in comment

    # GraphQL payload shape: enum mergeable/mergeableState, AND mergeable
    # alone ("CONFLICTING" without mergeableState).
    gql_pr = {
        "number": 10,
        "state": "OPEN",
        "headRefOid": "sha-10",
        "headRefName": "agent/issue-10",
        "head": {"repo": {"full_name": "org/repo"}},
        "labels": [{"name": "ai-pr"}],
        "mergeable": "CONFLICTING",
        "mergeableState": "DIRTY",
    }
    ev_gql = evaluate_watchdog_candidate(
        repo="org/repo",
        pr_number=10,
        branch="agent/issue-10",
        pr_data=gql_pr,
        reviews=_cr_reviews(OLD_TS),
        workflow_runs=[],
        check_runs=[],
        issue_events=[],
        comments=[],
        config=sample_config,
        now=NOW,
    )
    assert ev_gql.mergeable_conflicting is True

    gql_mergeable_only = {k: v for k, v in gql_pr.items() if k != "mergeableState"}
    ev_gql_only = evaluate_watchdog_candidate(
        repo="org/repo",
        pr_number=10,
        branch="agent/issue-10",
        pr_data=gql_mergeable_only,
        reviews=_cr_reviews(OLD_TS),
        workflow_runs=[],
        check_runs=[],
        issue_events=[],
        comments=[],
        config=sample_config,
        now=NOW,
    )
    assert ev_gql_only.mergeable_conflicting is True

    # Unresolved mergeable state (async computation in flight) is NOT a
    # conflict — detection never escalates on unknown data.
    unknown_pr = {**_stuck_pr(10), "mergeable": None, "mergeable_state": "unknown"}
    ev_unknown = evaluate_watchdog_candidate(
        repo="org/repo",
        pr_number=10,
        branch="agent/issue-10",
        pr_data=unknown_pr,
        reviews=_cr_reviews(OLD_TS),
        workflow_runs=[],
        check_runs=[],
        issue_events=[],
        comments=[],
        config=sample_config,
        now=NOW,
    )
    assert ev_unknown.mergeable_conflicting is False

    # Mergeable head: the legacy comment body stays byte-identical (no
    # conflict line inserted).
    ev_plain = evaluate_watchdog_candidate(
        repo="org/repo",
        pr_number=10,
        branch="agent/issue-10",
        pr_data=_stuck_pr(10),
        reviews=_cr_reviews(OLD_TS),
        workflow_runs=[],
        check_runs=[],
        issue_events=[],
        comments=[],
        config=sample_config,
        now=NOW,
    )
    assert ev_plain.mergeable_conflicting is False
    plain_comment = format_watchdog_comment(ev_plain, sample_config, OLD_TS)
    assert "CONFLICTING with the base branch" not in plain_comment
    assert (
        format_watchdog_comment(
            replace(ev_plain, mergeable_conflicting=False), sample_config, OLD_TS
        )
        == plain_comment
    )


def test_watchdog_scan_surfaces_merge_conflict_in_hitl_and_tracker_mirror(
    fake_client: FakeGitHubClient, sample_config: Config
) -> None:
    """REC-88: a conflicting stuck candidate surfaces the merge conflict in
    the HITL notification message and the mirrored tracker comment reason."""
    config = _linear_config(sample_config)
    tracker = FakeIssueTrackerClient()
    tracker.issues["REC-10"] = make_tracker_issue("REC-10", labels=("ai-pr",))

    pr_data = {
        **_stuck_pr(10),
        "head": {"ref": "agent/issue-REC-10", "sha": "sha-10", "repo": {"full_name": "org/repo"}},
        "mergeable": False,
        "mergeable_state": "dirty",
    }
    fake_client.prs[10] = pr_data
    fake_client.reviews[10] = _cr_reviews(OLD_TS)

    notifications: list[tuple[int, str]] = []
    report = run_watchdog_scan(
        fake_client,
        "org/repo",
        config,
        dry_run=False,
        now=NOW,
        notify_callback=lambda pr_num, msg: notifications.append((pr_num, msg)),
        tracker_client=tracker,
    )

    assert report.flagged_prs == (10,)
    assert report.candidates[0].mergeable_conflicting is True
    assert len(notifications) == 1
    assert "conflicts with the base branch" in notifications[0][1]
    assert len(tracker.posted_comments) == 1
    assert "conflicts with the base branch" in tracker.posted_comments[0][1]


def test_watchdog_blocks_on_recent_check_runs_w5_proxy_and_label_events(
    sample_config: Config,
) -> None:
    # Recent check run -> proxy for W5 workflow_run still acting
    ev_check = evaluate_watchdog_candidate(
        repo="org/repo",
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
        repo="org/repo",
        pr_number=10,
        branch="agent/issue-10",
        pr_data=_stuck_pr(10),
        reviews=_cr_reviews(OLD_TS),
        workflow_runs=[],
        check_runs=[],
        issue_events=[
            {"event": "unlabeled", "label": {"name": "AI-Review-Pending"}, "created_at": RECENT_TS}
        ],
        comments=[],
        config=sample_config,
        now=NOW,
    )
    assert ev_lbl.stuck is False
    assert "label_events=True" in ev_lbl.reason

    event = {"event": "labeled", "label": {"name": "needs-human"}, "created_at": RECENT_TS}
    assert _has_active_label_events([event], ["Needs-Human"], NOW - timedelta(hours=3))


def test_watchdog_idempotency_and_reflag_after_new_bot_review(sample_config: Config) -> None:
    # Already flagged AFTER latest review -> ensure label only, do NOT re-notify
    ev_idem = evaluate_watchdog_candidate(
        repo="org/repo",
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
        repo="org/repo",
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


def test_watchdog_scan_survives_active_pr_without_verdict(
    fake_client: FakeGitHubClient,
    sample_config: Config,
) -> None:
    """A fresh PR (recent activity, no verdict yet) is not stuck, and must not
    abort the scan before other stuck PRs are evaluated."""
    for number in (30, 31):
        fake_client.prs[number] = _stuck_pr(number)
        fake_client.reviews[number] = []
        fake_client.workflow_runs_by_sha[f"sha-{number}"] = []
        fake_client.workflow_runs_by_branch[f"agent/issue-{number}"] = []
        fake_client.check_runs[f"sha-{number}"] = []
        fake_client.issue_events[number] = []
        fake_client.comments[number] = []
    fake_client.workflow_runs_by_sha["sha-30"] = [{"name": "CI", "status": "in_progress"}]

    report = run_watchdog_scan(fake_client, "org/repo", sample_config, dry_run=True, now=NOW)

    active = next(c for c in report.candidates if c.pr_number == 30)
    assert active.stuck is False
    assert active.reason.startswith("recent_activity:")
    assert active.latest_verdict_state == ""
    assert active.latest_verdict_id is None
    assert report.flagged_prs == (31,)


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


# ---------------------------------------------------------------------------
# REC-41: Linear mirror of the needs-human outcome + orphan sweep
# ---------------------------------------------------------------------------


def _linear_config(sample_config: Config) -> Config:
    return replace(
        sample_config,
        tracker=TrackerConfig(backend="linear"),
        linear=LinearConfig(
            team_key="REC",
            worker_author_name="rf-ci-worker",
            state_needs_human="Needs Human",
            # The dispatchable state the sweep restores on re-qualification.
            state_ready="Backlog",
        ),
    )


def _stuck_pr_linear(pr_number: int, ident: str = "REC-42") -> dict[str, object]:
    return {
        "number": pr_number,
        "state": "OPEN",
        "head": {
            "ref": f"agent/issue-{ident}",
            "sha": f"sha-{pr_number}",
            "repo": {"full_name": "org/repo"},
        },
        "labels": [{"name": "ai-pr"}],
    }


def _seed_stuck(fake_client: FakeGitHubClient, pr_number: int, ident: str) -> None:
    fake_client.prs[pr_number] = _stuck_pr_linear(pr_number, ident)
    fake_client.reviews[pr_number] = _cr_reviews(OLD_TS)
    fake_client.workflow_runs_by_sha[f"sha-{pr_number}"] = []
    fake_client.workflow_runs_by_branch[f"agent/issue-{ident}"] = []
    fake_client.check_runs[f"sha-{pr_number}"] = []
    fake_client.issue_events[pr_number] = []
    fake_client.comments[pr_number] = []


def test_watchdog_scan_github_backend_report_shape_unchanged(
    fake_client: FakeGitHubClient, sample_config: Config
) -> None:
    """Adversarial-review L1: on the default GitHub backend, the REC-41
    fields stay neutral — no mirror target derivation, no sweep, and no
    tracker_mirror_error — so existing JSON consumers see the legacy shape."""
    fake_client.prs[10] = _stuck_pr(10)
    fake_client.reviews[10] = _cr_reviews(OLD_TS)
    fake_client.workflow_runs_by_sha["sha-10"] = []
    fake_client.workflow_runs_by_branch["agent/issue-10"] = []
    fake_client.check_runs["sha-10"] = []
    fake_client.issue_events[10] = []
    fake_client.comments[10] = []

    report = run_watchdog_scan(fake_client, "org/repo", sample_config, dry_run=False, now=NOW)
    cand = next(c for c in report.candidates if c.pr_number == 10)
    assert cand.linked_issue_id is None
    assert cand.tracker_mirror_error is None
    assert report.orphan_sweep is None
    payload = report.to_dict()
    assert payload["orphan_sweep"] is None
    for c in payload["candidates"]:
        assert c["linked_issue_id"] is None
        assert c["tracker_mirror_error"] is None


def test_watchdog_linear_sync_mirrors_stuck_pr_to_tracker_issue(
    fake_client: FakeGitHubClient, sample_config: Config
) -> None:
    config = _linear_config(sample_config)
    tracker = FakeIssueTrackerClient()
    tracker.issues["REC-42"] = make_tracker_issue("REC-42", labels=("ai-pr",))
    _seed_stuck(fake_client, 10, "REC-42")

    report = run_watchdog_scan(
        fake_client,
        "org/repo",
        config,
        dry_run=False,
        now=NOW,
        tracker_client=tracker,
    )

    cand = next(c for c in report.candidates if c.pr_number == 10)
    assert cand.linked_issue_id == "REC-42"
    assert cand.tracker_mirror_error is None
    # GitHub-side escalation happened as before...
    assert fake_client.added_labels == [("org/repo", 10, ["needs-human"])]
    # ...and the outcome was mirrored add-only to the tracker issue.
    assert tracker.added_labels == [("REC-42", ["needs-human"])]
    assert tracker.state_transitions == [("REC-42", "Needs Human")]
    assert len(tracker.posted_comments) == 1
    assert tracker.posted_comments[0][1].startswith(MARKER_MIRROR_NEEDS_HUMAN)
    assert "PR [#10](https://github.com/org/repo/pull/10)" in tracker.posted_comments[0][1]


def test_watchdog_linear_sync_rerun_does_not_duplicate_tracker_comment(
    fake_client: FakeGitHubClient, sample_config: Config
) -> None:
    config = _linear_config(sample_config)
    tracker = FakeIssueTrackerClient()
    tracker.issues["REC-42"] = make_tracker_issue("REC-42", labels=("ai-pr",))
    _seed_stuck(fake_client, 10, "REC-42")

    for _ in range(2):
        run_watchdog_scan(
            fake_client, "org/repo", config, dry_run=False, now=NOW, tracker_client=tracker
        )
    # The mirror comment is marker-gated; the label re-assertion is idempotent.
    assert len(tracker.posted_comments) == 1
    assert tracker.added_labels == [("REC-42", ["needs-human"])] * 2


def test_watchdog_linear_sync_dry_run_performs_zero_tracker_mutations(
    fake_client: FakeGitHubClient, sample_config: Config
) -> None:
    config = _linear_config(sample_config)
    tracker = FakeIssueTrackerClient()
    tracker.issues["REC-42"] = make_tracker_issue("REC-42", labels=("ai-pr",))
    _seed_stuck(fake_client, 10, "REC-42")

    report = run_watchdog_scan(
        fake_client, "org/repo", config, dry_run=True, now=NOW, tracker_client=tracker
    )
    cand = next(c for c in report.candidates if c.pr_number == 10)
    assert cand.stuck is True
    assert cand.linked_issue_id == "REC-42"
    assert tracker.posted_comments == []
    assert tracker.added_labels == []
    assert tracker.state_transitions == []
    assert fake_client.added_labels == []


def test_watchdog_linear_sync_failure_is_fail_loud(
    fake_client: FakeGitHubClient, sample_config: Config
) -> None:
    config = _linear_config(sample_config)
    tracker = FakeIssueTrackerClient()
    tracker.issues["REC-42"] = make_tracker_issue("REC-42", labels=("ai-pr",))
    _seed_stuck(fake_client, 10, "REC-42")
    tracker.errors["add_labels"] = LinearAPIError("Linear rate limited", errors=[])

    with pytest.raises(WatchdogAllFetchesFailedError, match="mutation"):
        run_watchdog_scan(
            fake_client, "org/repo", config, dry_run=False, now=NOW, tracker_client=tracker
        )


def test_watchdog_linear_sync_skipped_without_linked_issue(
    fake_client: FakeGitHubClient, sample_config: Config
) -> None:
    """A stuck PR whose branch does not match <prefix><TEAM-N> (e.g. a manual
    PR carrying ai-pr) has no mirror target — the scan escalates on GitHub
    and skips the tracker mirror without erroring."""
    config = _linear_config(sample_config)
    tracker = FakeIssueTrackerClient()
    pr = dict(_stuck_pr_linear(11))
    pr["head"] = {
        "ref": "maintainer/manual-fix",
        "sha": "sha-11",
        "repo": {"full_name": "org/repo"},
    }  # type: ignore[assignment]
    fake_client.prs[11] = pr  # type: ignore[arg-type]
    fake_client.reviews[11] = _cr_reviews(OLD_TS)
    fake_client.workflow_runs_by_sha["sha-11"] = []
    fake_client.workflow_runs_by_branch["maintainer/manual-fix"] = []
    fake_client.check_runs["sha-11"] = []
    fake_client.issue_events[11] = []
    fake_client.comments[11] = []

    report = run_watchdog_scan(
        fake_client, "org/repo", config, dry_run=False, now=NOW, tracker_client=tracker
    )
    cand = next(c for c in report.candidates if c.pr_number == 11)
    assert cand.stuck is True
    assert cand.linked_issue_id is None
    assert cand.tracker_mirror_error is None
    assert tracker.added_labels == []


def _orphan_response(
    open_count: int, merged_count: int, closed_count: int = 0
) -> dict[str, object]:
    return {
        "data": {
            "repository": {
                "openPrs": {"totalCount": open_count},
                "mergedPrs": {"totalCount": merged_count},
                "closedPrs": {"totalCount": closed_count},
            }
        }
    }


def test_orphan_sweep_requeues_stranded_claim_once(
    fake_client: FakeGitHubClient, sample_config: Config
) -> None:
    config = _linear_config(sample_config)
    tracker = FakeIssueTrackerClient()
    tracker.issues["REC-42"] = make_tracker_issue("REC-42", labels=("ai-pr",))
    # Model a real Linear workspace: setting "Backlog" moves the issue to a
    # backlog-type (dispatchable) state (adversarial-review N4 fidelity).
    tracker.state_types = {"Backlog": "backlog"}
    fake_client.graphql_responses = [_orphan_response(0, 0)]

    report = run_orphan_sweep(fake_client, tracker, "org/repo", config, dry_run=False, now=NOW)

    assert report.skipped_reason == ""
    cand = report.candidates[0]
    assert cand.action == "requeue"
    assert cand.state_reset is True
    # Adversarial-review H1: the claim lives in a *started* state (W1's claim
    # mirror) that the poller will never dispatch — re-qualification MUST
    # restore a dispatchable state, or the issue strands permanently,
    # poller-invisible and sweep-blind. Assert the real invariant: the issue
    # is dispatchable again after the sweep.
    assert tracker.issues["REC-42"].state_type == "backlog"
    assert tracker.state_transitions == [("REC-42", "Backlog")]
    # Adversarial-review M1/M2 ordering (fake records one list per mutation
    # type, so ordering is asserted by the count of each): ready label added,
    # loop-bound marker comment posted, `ai_pr` claim marker removed last.
    assert tracker.added_labels == [("REC-42", ["Ready for work"])]
    assert tracker.removed_labels == [("REC-42", "ai-pr")]
    assert len(tracker.posted_comments) == 1
    assert tracker.posted_comments[0][1].startswith(MARKER_MIRROR_REQUEUED)


def test_orphan_sweep_second_detection_escalates_not_loops(
    fake_client: FakeGitHubClient, sample_config: Config
) -> None:
    config = _linear_config(sample_config)
    tracker = FakeIssueTrackerClient()
    tracker.issues["REC-42"] = make_tracker_issue("REC-42", labels=("ai-pr",))
    tracker.comments["REC-42"] = [
        {
            "id": 1,
            "body": f"{MARKER_MIRROR_REQUEUED}\nprevious requeue",
            "user": {"login": "rf-ci-worker"},
        }
    ]
    fake_client.graphql_responses = [_orphan_response(0, 0)]

    report = run_orphan_sweep(fake_client, tracker, "org/repo", config, dry_run=False, now=NOW)

    assert report.candidates[0].action == "escalate"
    assert report.candidates[0].requeue_marker_count == 1
    # The intake label is NEVER re-applied on a repeat detection.
    assert tracker.added_labels == [("REC-42", ["needs-human"])]
    assert tracker.state_transitions == [("REC-42", "Needs Human")]
    assert tracker.posted_comments[0][1].startswith(MARKER_MIRROR_NEEDS_HUMAN)


def test_orphan_sweep_skips_open_and_merged_prs(
    fake_client: FakeGitHubClient, sample_config: Config
) -> None:
    config = _linear_config(sample_config)
    tracker = FakeIssueTrackerClient()
    tracker.issues["REC-42"] = make_tracker_issue("REC-42", labels=("ai-pr",))
    tracker.issues["REC-43"] = make_tracker_issue("REC-43", labels=("ai-pr",))
    fake_client.graphql_responses = [
        _orphan_response(1, 0),  # REC-42: healthy open PR
        _orphan_response(0, 1),  # REC-43: merged PR
    ]

    report = run_orphan_sweep(fake_client, tracker, "org/repo", config, dry_run=False, now=NOW)

    assert [c.action for c in report.candidates] == ["skip_open_pr", "skip_merged_pr"]
    assert tracker.added_labels == []
    assert tracker.removed_labels == []


def test_orphan_sweep_skips_deliberately_closed_pr(
    fake_client: FakeGitHubClient, sample_config: Config
) -> None:
    """Adversarial-review H2: a closed-unmerged PR is a deliberate human
    decision (W4 approved-then-closed, maintainer abandoned the attempt);
    `ai_pr` is documented to never be removed for exactly this reason, so the
    sweep must skip instead of re-qualifying over it."""
    config = _linear_config(sample_config)
    tracker = FakeIssueTrackerClient()
    tracker.issues["REC-42"] = make_tracker_issue("REC-42", labels=("ai-pr", "ai-approved"))
    fake_client.graphql_responses = [_orphan_response(0, 0, closed_count=1)]

    report = run_orphan_sweep(fake_client, tracker, "org/repo", config, dry_run=False, now=NOW)

    assert report.candidates[0].action == "skip_closed_pr"
    assert report.candidates[0].closed_prs == 1
    assert tracker.added_labels == []
    assert tracker.removed_labels == []
    assert tracker.posted_comments == []


def test_orphan_sweep_skips_blocking_labels(
    fake_client: FakeGitHubClient, sample_config: Config
) -> None:
    """Blocking labels mean a human or the state machine already owns the
    issue (needs-human escalation, workflow-changes hold, container rollup);
    auto re-qualification must never override them."""
    config = _linear_config(sample_config)
    tracker = FakeIssueTrackerClient()
    tracker.issues["REC-42"] = make_tracker_issue("REC-42", labels=("ai-pr", "needs-human"))
    tracker.issues["REC-43"] = make_tracker_issue("REC-43", labels=("ai-pr", "workflow-changes"))
    tracker.issues["REC-44"] = make_tracker_issue("REC-44", labels=("ai-pr", "epic"))
    fake_client.graphql_responses = [_orphan_response(0, 0)] * 3

    report = run_orphan_sweep(fake_client, tracker, "org/repo", config, dry_run=False, now=NOW)

    assert [c.action for c in report.candidates] == ["skip_blocking_label"] * 3
    assert tracker.added_labels == []
    assert tracker.removed_labels == []


def test_orphan_sweep_skips_already_escalated_marker(
    fake_client: FakeGitHubClient, sample_config: Config
) -> None:
    """A needs-human mirror marker means the issue was already escalated
    through the mirroring channel (a label removal by a human must not
    trigger a re-queue override of that escalation)."""
    config = _linear_config(sample_config)
    tracker = FakeIssueTrackerClient()
    tracker.issues["REC-42"] = make_tracker_issue("REC-42", labels=("ai-pr",))
    tracker.comments["REC-42"] = [
        {
            "id": 1,
            "body": f"{MARKER_MIRROR_NEEDS_HUMAN}\nprevious escalation",
            "user": {"login": "rf-ci-worker"},
        }
    ]
    fake_client.graphql_responses = [_orphan_response(0, 0)]

    report = run_orphan_sweep(fake_client, tracker, "org/repo", config, dry_run=False, now=NOW)

    assert report.candidates[0].action == "skip_already_escalated"
    assert tracker.added_labels == []
    assert tracker.removed_labels == []


def test_orphan_sweep_escalates_when_no_dispatchable_state_is_configured(
    fake_client: FakeGitHubClient, sample_config: Config
) -> None:
    """Adversarial-review H1 fail-safe: re-queuing an issue stuck in a
    *started* state WITHOUT `[linear].state_ready` would strand it
    permanently (poller-invisible, sweep-blind) — escalate instead."""
    config = replace(
        _linear_config(sample_config),
        linear=LinearConfig(
            team_key="REC", worker_author_name="rf-ci-worker", state_needs_human="Needs Human"
        ),
    )
    tracker = FakeIssueTrackerClient()
    tracker.issues["REC-42"] = make_tracker_issue("REC-42", labels=("ai-pr",))
    fake_client.graphql_responses = [_orphan_response(0, 0)]

    report = run_orphan_sweep(fake_client, tracker, "org/repo", config, dry_run=False, now=NOW)

    assert report.candidates[0].action == "escalate_no_dispatchable_state"
    assert tracker.added_labels == [("REC-42", ["needs-human"])]
    assert tracker.removed_labels == []  # ai_pr stays: keeps blocking intake
    assert tracker.state_transitions == [("REC-42", "Needs Human")]


def test_orphan_sweep_escalates_when_state_reset_is_ineffective(
    fake_client: FakeGitHubClient, sample_config: Config
) -> None:
    """Adversarial-review N1: `state_ready` naming a state whose *type* is
    still non-intake (a plausible copy-paste of the in-progress state) must
    not silently reintroduce the H1 strand — the sweep verifies the reset at
    runtime and escalates, never removing `ai_pr`."""
    config = _linear_config(sample_config)
    tracker = FakeIssueTrackerClient()
    tracker.issues["REC-42"] = make_tracker_issue("REC-42", labels=("ai-pr",))
    # Misconfiguration: "Backlog" actually maps to a started-type state.
    tracker.state_types = {"Backlog": "started"}
    fake_client.graphql_responses = [_orphan_response(0, 0)]

    report = run_orphan_sweep(fake_client, tracker, "org/repo", config, dry_run=False, now=NOW)

    assert report.candidates[0].action == "escalate_state_reset_ineffective"
    assert tracker.state_transitions == [
        ("REC-42", "Backlog"),
        ("REC-42", "Needs Human"),
    ]
    # The claim marker stays (sweep keeps visibility) and the intake label is
    # never applied to an issue the poller would filter out anyway.
    assert tracker.added_labels == [("REC-42", ["needs-human"])]
    assert tracker.removed_labels == []
    assert tracker.posted_comments[0][1].startswith(MARKER_MIRROR_NEEDS_HUMAN)


def test_orphan_sweep_continues_after_mid_sweep_mutation_failure(
    fake_client: FakeGitHubClient, sample_config: Config
) -> None:
    """Adversarial-review M3: a per-candidate tracker mutation failure is
    recorded on that candidate and the sweep continues with the rest."""
    config = _linear_config(sample_config)
    tracker = FakeIssueTrackerClient()
    tracker.issues["REC-42"] = make_tracker_issue("REC-42", labels=("ai-pr",))
    tracker.issues["REC-43"] = make_tracker_issue("REC-43", labels=("ai-pr",))
    # REC-42's tracker mutations fail (issue-keyed); REC-43 requeues fine.
    tracker.issue_errors["REC-42"] = LinearAPIError("Linear 429 rate limited")
    tracker.state_types = {"Backlog": "backlog"}
    fake_client.graphql_responses = [_orphan_response(0, 0)] * 2

    report = run_orphan_sweep(fake_client, tracker, "org/repo", config, dry_run=False, now=NOW)

    assert [c.action for c in report.candidates] == ["error", "requeue"]
    assert "rate limited" in (report.candidates[0].error or "")
    # REC-43 was still evaluated and re-qualified.
    assert ("REC-43", ["Ready for work"]) in tracker.added_labels
    assert tracker.removed_labels == [("REC-43", "ai-pr")]


def test_orphan_sweep_skipped_after_just_finished_long_w1_run(
    fake_client: FakeGitHubClient, sample_config: Config
) -> None:
    """Adversarial-review L3b: a long W1 run that JUST finished has a recent
    `updated_at` even though `created_at` is older than the grace window —
    the sweep pauses instead of racing W1's failure escalation."""
    config = _linear_config(sample_config)
    tracker = FakeIssueTrackerClient()
    tracker.issues["REC-42"] = make_tracker_issue("REC-42", labels=("ai-pr",))
    fake_client.workflow_runs_by_branch[config.repo.default_branch] = [
        {
            "path": ".github/workflows/issue-to-pr.yml",
            "status": "completed",
            "conclusion": "failure",
            # Created before the grace cutoff, updated moments ago.
            "created_at": OLD_TS,
            "updated_at": RECENT_TS,
        }
    ]

    report = run_orphan_sweep(fake_client, tracker, "org/repo", config, dry_run=False, now=NOW)

    assert report.skipped_reason == "recent_w1_activity"
    assert tracker.added_labels == []


def test_orphan_sweep_skipped_on_recent_w1_activity(
    fake_client: FakeGitHubClient, sample_config: Config
) -> None:
    config = _linear_config(sample_config)
    tracker = FakeIssueTrackerClient()
    tracker.issues["REC-42"] = make_tracker_issue("REC-42", labels=("ai-pr",))
    # An in-flight W1 run on the default branch pauses the sweep conservatively:
    # its PR may not exist yet for this very issue.
    fake_client.workflow_runs_by_branch[config.repo.default_branch] = [
        {
            "path": ".github/workflows/issue-to-pr.yml",
            "status": "in_progress",
            "conclusion": None,
            "created_at": OLD_TS,
        }
    ]

    report = run_orphan_sweep(fake_client, tracker, "org/repo", config, dry_run=False, now=NOW)

    assert report.skipped_reason == "recent_w1_activity"
    assert report.candidates == ()
    assert tracker.added_labels == []


def test_orphan_sweep_dry_run_reports_without_mutations(
    fake_client: FakeGitHubClient, sample_config: Config
) -> None:
    config = _linear_config(sample_config)
    tracker = FakeIssueTrackerClient()
    tracker.issues["REC-42"] = make_tracker_issue("REC-42", labels=("ai-pr",))
    fake_client.graphql_responses = [_orphan_response(0, 0)]

    report = run_orphan_sweep(fake_client, tracker, "org/repo", config, dry_run=True, now=NOW)

    assert report.candidates[0].action == "requeue"
    assert report.candidates[0].state_reset is True
    assert report.dry_run is True
    assert tracker.added_labels == []
    assert tracker.removed_labels == []
    assert tracker.posted_comments == []
    assert tracker.state_transitions == []


def test_orphan_sweep_fail_closed_on_non_canonical_identifier(
    fake_client: FakeGitHubClient, sample_config: Config
) -> None:
    config = _linear_config(sample_config)
    tracker = FakeIssueTrackerClient()
    tracker.issues["weird id"] = make_tracker_issue("weird id", labels=("ai-pr",))

    report = run_orphan_sweep(fake_client, tracker, "org/repo", config, dry_run=False, now=NOW)

    assert report.candidates[0].action == "skip_non_canonical"
    # Fail-closed: no GraphQL lookup was queued or consumed.
    assert fake_client.graphql_responses == []


# ---------------------------------------------------------------------------
# REC-62: Jira backend (escalation mirroring + orphan sweep, called directly
# — the CLI's tracker-client build gate is REC-57's scope)
# ---------------------------------------------------------------------------


def _jira_config(sample_config: Config) -> Config:
    """Jira backend config whose state names mirror the Linear fixtures so
    assertions transfer, with a distinct project key for branch linking."""
    return replace(
        sample_config,
        tracker=TrackerConfig(backend="jira"),
        # Jira label constraint (architecture contract §3): labels must be
        # space-free (<= 255 chars) — override the space-containing Linear
        # fixture default so the fixtures stay faithful to a real workspace.
        labels=replace(sample_config.labels, ready_for_work="ready-for-work"),
        jira=JiraConfig(
            base_url="https://jira.example.com",
            project_key="PROJ",
            worker_author_id="acc-123",
            state_needs_human="Needs Human",
            # The dispatchable state the sweep restores on re-qualification.
            state_ready="Backlog",
        ),
    )


def test_watchdog_scan_jira_sync_mirrors_stuck_pr_to_tracker_issue(
    fake_client: FakeGitHubClient, sample_config: Config
) -> None:
    """W6 branch-to-issue linking and escalation mirroring run for jira:
    the branch parses via `jira_project_key` and the needs-human outcome is
    mirrored through the same marker-gated channel as Linear."""
    config = _jira_config(sample_config)
    tracker = FakeIssueTrackerClient()
    tracker.issues["PROJ-42"] = make_tracker_issue(
        "PROJ-42", labels=("ai-pr",), state_type="indeterminate"
    )
    _seed_stuck(fake_client, 10, "PROJ-42")

    report = run_watchdog_scan(
        fake_client,
        "org/repo",
        config,
        dry_run=False,
        now=NOW,
        tracker_client=tracker,
    )

    cand = next(c for c in report.candidates if c.pr_number == 10)
    assert cand.linked_issue_id == "PROJ-42"
    assert cand.tracker_mirror_error is None
    # GitHub-side escalation happened as before...
    assert fake_client.added_labels == [("org/repo", 10, ["needs-human"])]
    # ...and the outcome was mirrored add-only to the Jira issue.
    assert tracker.added_labels == [("PROJ-42", ["needs-human"])]
    assert tracker.state_transitions == [("PROJ-42", "Needs Human")]
    assert len(tracker.posted_comments) == 1
    assert tracker.posted_comments[0][1].startswith(MARKER_MIRROR_NEEDS_HUMAN)
    assert "PR [#10](https://github.com/org/repo/pull/10)" in tracker.posted_comments[0][1]


def test_watchdog_scan_jira_sync_rerun_does_not_duplicate_tracker_comment(
    fake_client: FakeGitHubClient, sample_config: Config
) -> None:
    config = _jira_config(sample_config)
    tracker = FakeIssueTrackerClient()
    tracker.issues["PROJ-42"] = make_tracker_issue("PROJ-42", labels=("ai-pr",))
    _seed_stuck(fake_client, 10, "PROJ-42")

    for _ in range(2):
        run_watchdog_scan(
            fake_client, "org/repo", config, dry_run=False, now=NOW, tracker_client=tracker
        )
    # The mirror comment is marker-gated; the label re-assertion is idempotent.
    assert len(tracker.posted_comments) == 1
    assert tracker.added_labels == [("PROJ-42", ["needs-human"])] * 2


def test_watchdog_scan_jira_sync_failure_is_fail_loud(
    fake_client: FakeGitHubClient, sample_config: Config
) -> None:
    config = _jira_config(sample_config)
    tracker = FakeIssueTrackerClient()
    tracker.issues["PROJ-42"] = make_tracker_issue("PROJ-42", labels=("ai-pr",))
    _seed_stuck(fake_client, 10, "PROJ-42")
    tracker.errors["add_labels"] = TrackerAPIError("Jira 429 rate limited")

    with pytest.raises(WatchdogAllFetchesFailedError, match="mutation"):
        run_watchdog_scan(
            fake_client, "org/repo", config, dry_run=False, now=NOW, tracker_client=tracker
        )


def test_watchdog_scan_jira_sync_dry_run_performs_zero_tracker_mutations(
    fake_client: FakeGitHubClient, sample_config: Config
) -> None:
    config = _jira_config(sample_config)
    tracker = FakeIssueTrackerClient()
    tracker.issues["PROJ-42"] = make_tracker_issue("PROJ-42", labels=("ai-pr",))
    _seed_stuck(fake_client, 10, "PROJ-42")

    report = run_watchdog_scan(
        fake_client, "org/repo", config, dry_run=True, now=NOW, tracker_client=tracker
    )
    cand = next(c for c in report.candidates if c.pr_number == 10)
    assert cand.stuck is True
    assert cand.linked_issue_id == "PROJ-42"
    assert tracker.posted_comments == []
    assert tracker.added_labels == []
    assert tracker.state_transitions == []
    assert fake_client.added_labels == []


def test_watchdog_scan_jira_unmatched_branch_keeps_link_none(
    fake_client: FakeGitHubClient, sample_config: Config
) -> None:
    """A stuck PR whose branch does not match <prefix><PROJ>-N has no mirror
    target — the scan escalates on GitHub and skips the mirror without
    erroring (project-key-scoped, fail-closed)."""
    config = _jira_config(sample_config)
    tracker = FakeIssueTrackerClient()
    pr = dict(_stuck_pr_linear(11))
    pr["head"] = {
        "ref": "maintainer/manual-fix",
        "sha": "sha-11",
        "repo": {"full_name": "org/repo"},
    }  # type: ignore[assignment]
    fake_client.prs[11] = pr  # type: ignore[arg-type]
    fake_client.reviews[11] = _cr_reviews(OLD_TS)
    fake_client.workflow_runs_by_sha["sha-11"] = []
    fake_client.workflow_runs_by_branch["maintainer/manual-fix"] = []
    fake_client.check_runs["sha-11"] = []
    fake_client.issue_events[11] = []
    fake_client.comments[11] = []

    report = run_watchdog_scan(
        fake_client, "org/repo", config, dry_run=False, now=NOW, tracker_client=tracker
    )
    cand = next(c for c in report.candidates if c.pr_number == 11)
    assert cand.stuck is True
    assert cand.linked_issue_id is None
    assert cand.tracker_mirror_error is None
    assert tracker.added_labels == []


def test_orphan_sweep_jira_requeues_stranded_claim_once(
    fake_client: FakeGitHubClient, sample_config: Config
) -> None:
    config = _jira_config(sample_config)
    tracker = FakeIssueTrackerClient()
    tracker.issues["PROJ-42"] = make_tracker_issue(
        "PROJ-42", labels=("ai-pr",), state_type="indeterminate"
    )
    # Model a real Jira workspace: setting "Backlog" moves the issue to a
    # dispatchable *category* (`new` — architecture contract §8).
    tracker.state_types = {"Backlog": "new"}
    fake_client.graphql_responses = [_orphan_response(0, 0)]

    report = run_orphan_sweep(fake_client, tracker, "org/repo", config, dry_run=False, now=NOW)

    assert report.skipped_reason == ""
    cand = report.candidates[0]
    assert cand.action == "requeue"
    assert cand.state_reset is True
    # Dispatchability is re-verified against the Jira *category* vocabulary.
    assert tracker.issues["PROJ-42"].state_type == "new"
    assert tracker.state_transitions == [("PROJ-42", "Backlog")]
    assert tracker.added_labels == [("PROJ-42", ["ready-for-work"])]
    assert tracker.removed_labels == [("PROJ-42", "ai-pr")]
    assert len(tracker.posted_comments) == 1
    assert tracker.posted_comments[0][1].startswith(MARKER_MIRROR_REQUEUED)


def test_orphan_sweep_jira_second_detection_escalates_not_loops(
    fake_client: FakeGitHubClient, sample_config: Config
) -> None:
    config = _jira_config(sample_config)
    tracker = FakeIssueTrackerClient()
    tracker.issues["PROJ-42"] = make_tracker_issue("PROJ-42", labels=("ai-pr",))
    tracker.comments["PROJ-42"] = [
        {
            "id": 1,
            "body": f"{MARKER_MIRROR_REQUEUED}\nprevious requeue",
            "user": {"login": "acc-123"},
        }
    ]
    fake_client.graphql_responses = [_orphan_response(0, 0)]

    report = run_orphan_sweep(fake_client, tracker, "org/repo", config, dry_run=False, now=NOW)

    assert report.candidates[0].action == "escalate"
    assert report.candidates[0].requeue_marker_count == 1
    # The intake label is NEVER re-applied on a repeat detection.
    assert tracker.added_labels == [("PROJ-42", ["needs-human"])]
    assert tracker.state_transitions == [("PROJ-42", "Needs Human")]
    assert tracker.posted_comments[0][1].startswith(MARKER_MIRROR_NEEDS_HUMAN)


def test_orphan_sweep_jira_escalates_when_state_ready_unconfigured(
    fake_client: FakeGitHubClient, sample_config: Config
) -> None:
    """Fail-safe on jira: re-queuing an issue stuck in a non-dispatchable
    *category* WITHOUT `[jira].state_ready` would strand it permanently —
    escalate, with a reason quoting the jira section verbatim."""
    config = replace(
        _jira_config(sample_config),
        jira=JiraConfig(
            base_url="https://jira.example.com",
            project_key="PROJ",
            worker_author_id="acc-123",
            state_needs_human="Needs Human",
        ),
    )
    tracker = FakeIssueTrackerClient()
    tracker.issues["PROJ-42"] = make_tracker_issue(
        "PROJ-42", labels=("ai-pr",), state_type="indeterminate"
    )
    fake_client.graphql_responses = [_orphan_response(0, 0)]

    report = run_orphan_sweep(fake_client, tracker, "org/repo", config, dry_run=False, now=NOW)

    assert report.candidates[0].action == "escalate_no_dispatchable_state"
    assert tracker.added_labels == [("PROJ-42", ["needs-human"])]
    assert tracker.removed_labels == []  # ai_pr stays: keeps blocking intake
    assert tracker.state_transitions == [("PROJ-42", "Needs Human")]
    # The escalation comment quotes the jira-scoped setting names, not Linear's.
    escalation = tracker.posted_comments[0][1]
    assert "[jira].state_ready" in escalation
    assert "[linear]" not in escalation


def test_orphan_sweep_jira_escalates_when_state_reset_is_ineffective(
    fake_client: FakeGitHubClient, sample_config: Config
) -> None:
    """`[jira].state_ready` naming a state whose *category* is still
    non-dispatchable must not silently reintroduce the strand — the sweep
    verifies the reset against `intake_allowed_state_categories` and
    escalates, never removing `ai_pr`."""
    config = _jira_config(sample_config)
    tracker = FakeIssueTrackerClient()
    tracker.issues["PROJ-42"] = make_tracker_issue(
        "PROJ-42", labels=("ai-pr",), state_type="indeterminate"
    )
    # Misconfiguration: "Backlog" actually maps to a done-category state.
    tracker.state_types = {"Backlog": "done"}
    fake_client.graphql_responses = [_orphan_response(0, 0)]

    report = run_orphan_sweep(fake_client, tracker, "org/repo", config, dry_run=False, now=NOW)

    assert report.candidates[0].action == "escalate_state_reset_ineffective"
    assert tracker.state_transitions == [
        ("PROJ-42", "Backlog"),
        ("PROJ-42", "Needs Human"),
    ]
    assert tracker.added_labels == [("PROJ-42", ["needs-human"])]
    assert tracker.removed_labels == []
    escalation = tracker.posted_comments[0][1]
    assert "[jira].state_ready" in escalation
    # The jira vocabulary uses *category* wording and its own setting name.
    assert "*category*" in escalation
    assert "intake_allowed_state_categories" in escalation
    assert "intake_allowed_state_types" not in escalation
    assert "[linear]" not in escalation


def test_orphan_sweep_jira_skips_open_pr_and_non_canonical_ids(
    fake_client: FakeGitHubClient, sample_config: Config
) -> None:
    """Jira shares the Linear sweep gates: healthy claims are skipped and
    non-canonical identifiers never reach a GraphQL lookup or mutation."""
    config = _jira_config(sample_config)
    tracker = FakeIssueTrackerClient()
    tracker.issues["PROJ-42"] = make_tracker_issue("PROJ-42", labels=("ai-pr",))
    tracker.issues["weird id"] = make_tracker_issue("weird id", labels=("ai-pr",))
    fake_client.graphql_responses = [_orphan_response(1, 0)]

    report = run_orphan_sweep(fake_client, tracker, "org/repo", config, dry_run=False, now=NOW)

    assert [c.action for c in report.candidates] == ["skip_open_pr", "skip_non_canonical"]
    assert tracker.added_labels == []
    assert tracker.removed_labels == []


def test_orphan_sweep_jira_dry_run_reports_without_mutations(
    fake_client: FakeGitHubClient, sample_config: Config
) -> None:
    config = _jira_config(sample_config)
    tracker = FakeIssueTrackerClient()
    tracker.issues["PROJ-42"] = make_tracker_issue(
        "PROJ-42", labels=("ai-pr",), state_type="indeterminate"
    )
    tracker.state_types = {"Backlog": "new"}
    fake_client.graphql_responses = [_orphan_response(0, 0)]

    report = run_orphan_sweep(fake_client, tracker, "org/repo", config, dry_run=True, now=NOW)

    assert report.candidates[0].action == "requeue"
    assert report.candidates[0].state_reset is True
    assert report.dry_run is True
    assert tracker.added_labels == []
    assert tracker.removed_labels == []
    assert tracker.posted_comments == []
    assert tracker.state_transitions == []


# ---------------------------------------------------------------------------
# [pr_admission] policy and scan cap (REC-99)
# ---------------------------------------------------------------------------


def _open_pr(
    number: int,
    *labels: str,
    author: str = "octocat",
    draft: bool = False,
    head_repo: str | None = "org/repo",
) -> dict[str, object]:
    return {
        "number": number,
        "state": "open",
        "draft": draft,
        "mergeable": True,
        "user": {"login": author},
        "labels": [{"name": label} for label in labels],
        "head": {
            "ref": f"feature/{number}",
            "sha": f"sha-{number}",
            "repo": {"full_name": head_repo} if head_repo else None,
        },
        "base": {"ref": "main", "repo": {"full_name": "org/repo"}},
    }


def _review(state: str, commit: str | None = "sha-1", ts: str = OLD_TS) -> dict[str, object]:
    return {**_cr_reviews(ts)[0], "state": state, "commit_id": commit}


def _capped(config: Config, cap: int, **admission: object) -> Config:
    return replace(
        config,
        limits=replace(config.limits, watchdog_max_prs=cap),
        pr_admission=PrAdmissionConfig(**admission),  # type: ignore[arg-type]
    )


@pytest.mark.parametrize("allow_fork_prs", [False, True])
@pytest.mark.parametrize(
    "policy",
    [
        PrAdmissionConfig(),
        PrAdmissionConfig(include_drafts=True, exclude_labels=("wip",)),
        PrAdmissionConfig(mode="authors", allowed_authors=("Copilot",), exclude_labels=("wip",)),
        PrAdmissionConfig(mode="same_repo", exclude_labels=("wip",)),
        PrAdmissionConfig(mode="same_repo", include_drafts=True),
    ],
)
def test_preflight_and_watchdog_agree_on_admission(
    fake_client: FakeGitHubClient,
    sample_config: Config,
    policy: PrAdmissionConfig,
    allow_fork_prs: bool,
) -> None:
    config = replace(
        sample_config,
        repo=replace(sample_config.repo, allow_fork_prs=allow_fork_prs),
        pr_admission=policy,
    )
    prs = [
        _open_pr(1, "ai-pr"),
        _open_pr(2),
        _open_pr(3, author="copilot"),
        _open_pr(4, "ai-pr", draft=True),
        _open_pr(5, "ai-pr", "wip"),
        _open_pr(6, "ai-pr", author="ci-reviewer[bot]"),
        _open_pr(7, "ai-pr", head_repo="attacker/repo"),
        _open_pr(8, "ai-pr", head_repo=None),
        _open_pr(9, author="Copilot", draft=True),
    ]
    fake_client.prs = {int(str(pr["number"])): pr for pr in prs}

    preflight = {n: check_pr_preflight(fake_client, "org/repo", n, config) for n in fake_client.prs}
    admitted = {n for n, res in preflight.items() if res.proceed}
    assert 1 in admitted

    report = run_watchdog_scan(fake_client, "org/repo", config, dry_run=True, now=NOW)
    assert set(report.flagged_prs) == admitted

    for number, pr in fake_client.prs.items():
        evaluation = evaluate_watchdog_candidate(
            repo="org/repo",
            pr_number=number,
            branch=f"feature/{number}",
            pr_data=pr,
            reviews=[],
            workflow_runs=[],
            check_runs=[],
            issue_events=[],
            comments=[],
            config=config,
            now=NOW,
        )
        assert evaluation.stuck is (number in admitted)
        if not evaluation.stuck:
            assert evaluation.reason == f"not_admitted:{preflight[number].reason}"


@pytest.mark.parametrize(
    ("admission", "expected_label"),
    [
        ({}, "ai-pr"),
        ({"mode": "authors", "allowed_authors": ("Copilot",)}, None),
        ({"mode": "same_repo"}, None),
    ],
)
def test_watchdog_lists_by_label_only_in_label_mode(
    fake_client: FakeGitHubClient,
    sample_config: Config,
    admission: dict[str, object],
    expected_label: str | None,
) -> None:
    run_watchdog_scan(fake_client, "org/repo", _capped(sample_config, 25, **admission), now=NOW)
    assert fake_client.pr_list_labels == [expected_label]


def test_watchdog_same_repo_finds_stuck_pr_behind_newer_non_admitted_prs(
    fake_client: FakeGitHubClient, sample_config: Config
) -> None:
    fake_client.prs[1] = _open_pr(1)
    for number in range(2, 12):
        fake_client.prs[number] = _open_pr(number, draft=True)
    report = run_watchdog_scan(
        fake_client, "org/repo", _capped(sample_config, 3, mode="same_repo"), now=NOW
    )
    assert report.flagged_prs == (1,)
    assert report.scanned == 1


@pytest.mark.parametrize("mode", ["label", "same_repo"])
@pytest.mark.parametrize(
    "blocker",
    [
        {"labels": ("ai-pr", "needs-human")},
        {"labels": ("ai-pr", "ai-approved", "needs-human")},
        {"labels": ("ai-pr", "Needs-Human")},
        {"labels": ("ai-pr",), "head_repo": "attacker/repo"},
        {"labels": ("ai-pr",), "draft": True},
    ],
)
def test_watchdog_older_ineligible_prs_do_not_starve_stuck_pr(
    fake_client: FakeGitHubClient,
    sample_config: Config,
    mode: str,
    blocker: dict[str, object],
) -> None:
    kwargs = dict(blocker)
    labels = kwargs.pop("labels")
    for number in range(1, 11):
        fake_client.prs[number] = _open_pr(number, *labels, **kwargs)  # type: ignore[misc,arg-type]
    fake_client.prs[50] = _open_pr(50, "ai-pr")
    report = run_watchdog_scan(
        fake_client, "org/repo", _capped(sample_config, 3, mode=mode), now=NOW
    )
    assert report.flagged_prs == (50,)


def test_watchdog_older_approved_prs_do_not_starve_stuck_pr(
    fake_client: FakeGitHubClient,
    sample_config: Config,
) -> None:
    """PRs awaiting merge are only recognisable after fetching reviews."""
    fake_client.prs = {n: _open_pr(n, "ai-pr", "ai-approved") for n in range(1, 4)}
    fake_client.prs[4] = _open_pr(4, "ai-pr")
    for number in (1, 2, 3):
        fake_client.reviews[number] = [_review("APPROVED", f"sha-{number}")]

    config = _capped(sample_config, 2)
    report = run_watchdog_scan(fake_client, "org/repo", config, dry_run=True, now=NOW)

    assert report.flagged_prs == (4,)
    assert [c.reason for c in report.candidates[:3]] == ["latest_verdict:APPROVED"] * 3


def test_watchdog_cap_keeps_oldest_admitted_prs(
    fake_client: FakeGitHubClient, sample_config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_client.prs = {n: _open_pr(n, "ai-pr") for n in range(1, 7)}
    listing = list(reversed(fake_client.list_open_pull_requests("org/repo", label="ai-pr")))
    monkeypatch.setattr(fake_client, "list_open_pull_requests", lambda *_a, **_k: listing)
    report = run_watchdog_scan(fake_client, "org/repo", _capped(sample_config, 2), now=NOW)
    assert report.flagged_prs == (1, 2)


def test_watchdog_rechecks_admission_on_the_full_payload(
    fake_client: FakeGitHubClient, sample_config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A PR converted to draft after the listing is not flagged."""
    fake_client.prs[1] = _open_pr(1, "ai-pr")
    listing = fake_client.list_open_pull_requests("org/repo", label="ai-pr")
    monkeypatch.setattr(fake_client, "list_open_pull_requests", lambda *_a, **_k: listing)
    fake_client.prs[1] = _open_pr(1, "ai-pr", draft=True)
    report = run_watchdog_scan(fake_client, "org/repo", sample_config, dry_run=False, now=NOW)
    assert [c.reason for c in report.candidates] == ["not_admitted:pr_is_draft"]
    assert fake_client.added_labels == []


def test_watchdog_malformed_listing_items_count_as_fetch_errors(
    fake_client: FakeGitHubClient, sample_config: Config
) -> None:
    fake_client.malformed_pr_items = [{"number": "abc"}, {"labels": []}, None]
    with pytest.raises(WatchdogAllFetchesFailedError, match="3/3"):
        run_watchdog_scan(fake_client, "org/repo", sample_config, now=NOW)

    fake_client.prs[1] = _open_pr(1, "ai-pr")
    report = run_watchdog_scan(fake_client, "org/repo", _capped(sample_config, 1), now=NOW)
    assert (report.scanned, report.fetch_errors) == (4, 3)
    assert report.flagged_prs == (1,)


@pytest.mark.parametrize(
    ("mode", "expected_fetches"),
    # Label mode lists through the Issues API, where forks are not detectable yet.
    [("label", [2, 4, 5]), ("same_repo", [2, 5])],
)
def test_watchdog_fetches_only_prs_that_pass_the_listing_filter(
    fake_client: FakeGitHubClient,
    sample_config: Config,
    mode: str,
    expected_fetches: list[int],
) -> None:
    fake_client.prs = {
        1: _open_pr(1, "ai-pr", "needs-human"),
        2: _open_pr(2, "ai-pr", "ai-review-requested"),
        3: _open_pr(3, "ai-pr", draft=True),
        4: _open_pr(4, "ai-pr", head_repo="attacker/repo"),
        5: _open_pr(5, "ai-pr"),
    }
    report = run_watchdog_scan(
        fake_client, "org/repo", _capped(sample_config, 25, mode=mode), now=NOW
    )
    assert fake_client.pr_fetches == expected_fetches
    assert report.flagged_prs == (2, 5)


# ---------------------------------------------------------------------------
# Approvals that no longer match the PR (REC-109)
# ---------------------------------------------------------------------------

LABELLED = ("ai-pr", "ai-approved")
PENDING = ("ai-pr", "ai-review-pending")
OUTDATED = "stuck_outdated_approval"
NOT_LABELLED = "stuck_approval_not_labelled"
UNBACKED = "stuck_unbacked_approved_label"

APPROVAL_CASES = [
    pytest.param(("ai-pr",), [_review("APPROVED", "sha-old")], OUTDATED, id="outdated"),
    pytest.param(LABELLED, [_review("APPROVED", "sha-old")], OUTDATED, id="outdated-labelled"),
    pytest.param(LABELLED, [_review("APPROVED", None)], OUTDATED, id="no-commit"),
    pytest.param(("ai-pr",), [_review("APPROVED")], NOT_LABELLED, id="not-labelled"),
    pytest.param(LABELLED, [_review("DISMISSED")], UNBACKED, id="dismissed"),
    pytest.param(LABELLED, [], UNBACKED, id="no-review"),
    pytest.param(LABELLED, [_review("CHANGES_REQUESTED")], UNBACKED, id="changes-requested"),
    # W2 leaves ai-review-pending on after its verdict; only W3/W4 remove it.
    pytest.param(PENDING, [_review("APPROVED")], NOT_LABELLED, id="pending-w4-never-ran"),
    pytest.param(PENDING, [_review("APPROVED", "sha-old")], OUTDATED, id="pending-outdated"),
    pytest.param((*LABELLED, "ai-review-pending"), [], UNBACKED, id="pending-unbacked"),
]


@pytest.mark.parametrize(("labels", "reviews", "reason"), APPROVAL_CASES)
def test_watchdog_flags_approval_mismatch_once(
    fake_client: FakeGitHubClient,
    sample_config: Config,
    labels: tuple[str, ...],
    reviews: list[dict[str, object]],
    reason: str,
) -> None:
    fake_client.prs[1] = _open_pr(1, *labels)
    fake_client.reviews[1] = reviews
    notified: list[str] = []

    def scan() -> tuple[str, bool, bool]:
        report = run_watchdog_scan(
            fake_client,
            "org/repo",
            sample_config,
            dry_run=False,
            now=NOW,
            notify_callback=lambda _pr, msg: notified.append(msg),
        )
        (cand,) = report.candidates
        return cand.reason, cand.stuck, cand.should_notify

    assert scan() == (reason, True, True)
    assert fake_client.added_labels == [("org/repo", 1, ["needs-human"])]
    assert fake_client.removed_labels == []

    body = fake_client.posted_comments[0][2]
    blocking = "`needs-human` (from the linked issue too, if set there)"
    if "ai-approved" in labels:
        blocking += " and `ai-approved`"
    assert (
        f"remove {blocking}, then add `ai-review-requested` (remove it first if already present)."
    ) in body
    if reason == OUTDATED:
        approved = reviews[0]["commit_id"] or "unknown"
        assert f"for commit `{approved}`, but the current head is `sha-1`" in body
    elif reason == NOT_LABELLED:
        assert "(W4) did not run or finish, or the label was removed." in body
    else:
        live = bool(reviews) and reviews[0]["state"] == "CHANGES_REQUESTED"
        state = "CHANGES_REQUESTED" if live else "missing or dismissed"
        assert f"latest live bot verdict is {state}, so no approval backs the label." in body
    problem = body.split("- Problem: ", 1)[1].splitlines()[0]
    assert f"silent dead-end. {problem} Latest bot verdict" in notified[0]
    present = ", ".join(labels[1:])
    assert f"no loop labels{' except ' + present if present else ''};" in notified[0]

    # Next scan, after the fake records the flag the way GitHub would.
    fake_client.comments[1] = [
        {"body": body, "created_at": RECENT_TS, "user": {"login": "github-actions[bot]"}}
    ]
    assert scan() == (reason, True, False)
    assert len(fake_client.posted_comments) == len(notified) == 1


@pytest.mark.parametrize(("labels", "reviews", "reason"), APPROVAL_CASES)
def test_watchdog_approval_mismatch_waits_for_grace_window(
    fake_client: FakeGitHubClient,
    sample_config: Config,
    labels: tuple[str, ...],
    reviews: list[dict[str, object]],
    reason: str,
) -> None:
    fake_client.prs[1] = _open_pr(1, *labels)
    fake_client.reviews[1] = reviews
    fake_client.check_runs["sha-1"] = [{"status": "completed", "completed_at": RECENT_TS}]
    report = run_watchdog_scan(fake_client, "org/repo", sample_config, now=NOW)
    assert [c.reason for c in report.candidates] == [
        "recent_activity:runs=False,checks=True,label_events=False"
    ]


@pytest.mark.parametrize("commit", ["sha-1", "sha-old"])
def test_watchdog_recent_approval_counts_as_activity(
    fake_client: FakeGitHubClient, sample_config: Config, commit: str
) -> None:
    fake_client.prs[1] = _open_pr(1, "ai-pr")
    fake_client.reviews[1] = [_review("APPROVED", commit, RECENT_TS)]
    report = run_watchdog_scan(fake_client, "org/repo", sample_config, now=NOW)
    assert [(c.stuck, c.reason) for c in report.candidates] == [
        (False, "recent_activity:runs=False,checks=False,label_events=False,approval=True")
    ]


def test_watchdog_needs_human_still_hides_approved_pr(
    fake_client: FakeGitHubClient, sample_config: Config
) -> None:
    fake_client.prs[1] = _open_pr(1, *LABELLED, "needs-human")
    fake_client.reviews[1] = [_review("APPROVED", "sha-old")]
    report = run_watchdog_scan(fake_client, "org/repo", sample_config, now=NOW)
    assert (report.candidates, fake_client.pr_fetches) == ((), [])

    evaluation = evaluate_watchdog_candidate(
        repo="org/repo",
        pr_number=1,
        branch="feature/1",
        pr_data=fake_client.prs[1],
        reviews=fake_client.reviews[1],
        workflow_runs=[],
        check_runs=[],
        issue_events=[],
        comments=[],
        config=sample_config,
        now=NOW,
    )
    assert (evaluation.stuck, evaluation.reason) == (False, "labels_not_stuck_signature")


@pytest.mark.parametrize("labels", [("ai-pr",), PENDING])
@pytest.mark.parametrize("workflows", [{}, {"pr-approved.yml": "disabled_manually"}])
def test_watchdog_without_w4_treats_unlabelled_approval_as_healthy(
    fake_client: FakeGitHubClient,
    sample_config: Config,
    workflows: dict[str, str],
    labels: tuple[str, ...],
) -> None:
    """W2 + W6 is a supported install: approved PRs rest there without `ai-approved`."""
    fake_client.workflows = workflows
    fake_client.prs = {n: _open_pr(n, *labels) for n in range(1, 5)}
    for number in (1, 2, 3):
        fake_client.reviews[number] = [_review("APPROVED", f"sha-{number}")]
    fake_client.reviews[4] = [_review("APPROVED", "sha-old")]

    report = run_watchdog_scan(fake_client, "org/repo", _capped(sample_config, 1), now=NOW)

    assert [c.reason for c in report.candidates] == ["latest_verdict:APPROVED"] * 3 + [OUTDATED]
    assert report.flagged_prs == (4,)
    assert fake_client.workflow_lookups == ["pr-approved.yml"]

    evaluation = evaluate_watchdog_candidate(
        repo="org/repo",
        pr_number=1,
        branch="feature/1",
        pr_data=fake_client.prs[1],
        reviews=fake_client.reviews[1],
        workflow_runs=[],
        check_runs=[],
        issue_events=[],
        comments=[],
        config=sample_config,
        w4_installed=False,
        now=NOW,
    )
    assert (evaluation.stuck, evaluation.reason) == (False, "latest_verdict:APPROVED")


def test_watchdog_looks_up_w4_only_when_needed(
    fake_client: FakeGitHubClient, sample_config: Config
) -> None:
    fake_client.prs = {1: _open_pr(1, "ai-pr"), 2: _open_pr(2, *LABELLED), 3: _open_pr(3, "ai-pr")}
    fake_client.reviews = {
        1: _cr_reviews(),
        2: [_review("APPROVED", "sha-2")],
        3: [_review("APPROVED", "sha-old")],
    }
    run_watchdog_scan(fake_client, "org/repo", sample_config, now=NOW)
    assert fake_client.workflow_lookups == []

    fake_client.prs |= {n: _open_pr(n, "ai-pr") for n in (4, 5)}
    fake_client.reviews |= {n: [_review("APPROVED", f"sha-{n}")] for n in (4, 5)}
    report = run_watchdog_scan(fake_client, "org/repo", sample_config, now=NOW)
    assert [c.reason for c in report.candidates[3:]] == [NOT_LABELLED] * 2
    assert fake_client.workflow_lookups == ["pr-approved.yml"]


def test_watchdog_w4_lookup_failure_is_a_fetch_error(
    fake_client: FakeGitHubClient, sample_config: Config
) -> None:
    fake_client.errors["is_workflow_active"] = GitHubAPIError("403 forbidden", status_code=403)
    fake_client.prs = {n: _open_pr(n, "ai-pr") for n in (1, 2)}
    fake_client.reviews = {n: [_review("APPROVED", f"sha-{n}")] for n in (1, 2)}
    with pytest.raises(WatchdogAllFetchesFailedError, match="2/2"):
        run_watchdog_scan(fake_client, "org/repo", sample_config, now=NOW)
    assert fake_client.workflow_lookups == ["pr-approved.yml"]

    fake_client.prs[3] = _open_pr(3, "ai-pr")
    report = run_watchdog_scan(fake_client, "org/repo", sample_config, now=NOW)
    assert [c.fetch_error for c in report.candidates] == ["403 forbidden"] * 2 + [None]
    assert report.flagged_prs == (3,)


@pytest.mark.parametrize(
    ("before", "after"),
    [
        # Flagged as not labelled; a human labels it, then a push makes it outdated.
        (
            ("sha-1", ("ai-pr",), [_review("APPROVED")]),
            ("sha-2", LABELLED, [_review("APPROVED")]),
        ),
        # Outdated, then outdated again at a newer head.
        (
            ("sha-2", ("ai-pr",), [_review("APPROVED")]),
            ("sha-3", ("ai-pr",), [_review("APPROVED")]),
        ),
        # Dismissed again at a newer head.
        (
            ("sha-1", LABELLED, [_review("DISMISSED")]),
            ("sha-2", LABELLED, [_review("DISMISSED")]),
        ),
        # Flagged for a stalled fix; later approved, dismissed, and left labelled.
        (
            ("sha-1", ("ai-pr",), [_review("CHANGES_REQUESTED")]),
            ("sha-2", LABELLED, [_review("DISMISSED")]),
        ),
    ],
    ids=[
        "not-labelled-to-outdated",
        "outdated-at-new-head",
        "unbacked-at-new-head",
        "old-flag-to-unbacked",
    ],
)
def test_watchdog_explains_a_new_approval_problem_once(
    fake_client: FakeGitHubClient,
    sample_config: Config,
    before: tuple[str, tuple[str, ...], list[dict[str, object]]],
    after: tuple[str, tuple[str, ...], list[dict[str, object]]],
) -> None:
    def scan(state: tuple[str, tuple[str, ...], list[dict[str, object]]]) -> tuple[bool, bool]:
        head_sha, labels, reviews = state
        pr = _open_pr(1, *labels)
        pr["head"] = {**pr["head"], "sha": head_sha}  # type: ignore[dict-item]
        fake_client.prs[1] = pr
        fake_client.reviews[1] = reviews
        report = run_watchdog_scan(fake_client, "org/repo", sample_config, dry_run=False, now=NOW)
        # The fake records no author; GitHub would record the workflow token's.
        for comment in fake_client.comments[1]:
            comment |= {"user": {"login": "github-actions[bot]"}, "created_at": RECENT_TS}
        return report.candidates[0].should_notify, report.candidates[0].reflag

    assert scan(before) == (True, False)
    assert scan(after) == (True, True)
    assert "- Problem: " in fake_client.posted_comments[1][2]
    assert scan(after) == (False, False)
    assert len(fake_client.posted_comments) == 2


def test_watchdog_spoofed_problem_comment_does_not_silence_flag(
    fake_client: FakeGitHubClient, sample_config: Config
) -> None:
    fake_client.prs[1] = _open_pr(1, *LABELLED)
    run_watchdog_scan(fake_client, "org/repo", sample_config, dry_run=False, now=NOW)
    body = fake_client.posted_comments[0][2]
    fake_client.comments[1] = [
        {"body": body, "created_at": RECENT_TS, "user": {"login": "mallory"}},
        {
            "body": f"{MARKER_WATCHDOG_FLAGGED}\nolder flag",
            "created_at": RECENT_TS,
            "user": {"login": "github-actions[bot]"},
        },
    ]
    report = run_watchdog_scan(fake_client, "org/repo", sample_config, now=NOW)
    assert report.flagged_prs == (1,)


# ---------------------------------------------------------------------------
# Leftover ai-review-pending / ai-review-requested (REC-111)
# ---------------------------------------------------------------------------

REQUESTED = ("ai-pr", "ai-review-requested")


@pytest.mark.parametrize(
    ("labels", "reviews", "reason"),
    [
        pytest.param(PENDING, [], "stuck_no_verdict", id="pending-no-verdict"),
        pytest.param(PENDING, [_review("DISMISSED")], "stuck_no_verdict", id="pending-dismissed"),
        pytest.param(PENDING, _cr_reviews(), "stuck_new", id="pending-changes-requested"),
        pytest.param(REQUESTED, [], "stuck_no_verdict", id="requested-no-verdict"),
        pytest.param(REQUESTED, _cr_reviews(), "stuck_new", id="requested-changes-requested"),
        pytest.param(
            REQUESTED, [_review("APPROVED", "sha-old")], OUTDATED, id="requested-outdated"
        ),
        pytest.param(REQUESTED, [_review("APPROVED")], NOT_LABELLED, id="requested-not-labelled"),
        pytest.param((*REQUESTED, "ai-approved"), [], UNBACKED, id="requested-unbacked"),
    ],
)
def test_watchdog_leftover_review_label_does_not_hide_stuck_pr(
    fake_client: FakeGitHubClient,
    sample_config: Config,
    labels: tuple[str, ...],
    reviews: list[dict[str, object]],
    reason: str,
) -> None:
    fake_client.prs[1] = _open_pr(1, *labels)
    fake_client.reviews[1] = reviews
    notified: list[str] = []

    def scan(event_at: str) -> tuple[str, bool]:
        fake_client.issue_events[1] = [
            {"event": "labeled", "label": {"name": labels[1]}, "created_at": event_at}
        ]
        report = run_watchdog_scan(
            fake_client,
            "org/repo",
            sample_config,
            dry_run=False,
            now=NOW,
            notify_callback=lambda _pr, msg: notified.append(msg),
        )
        (cand,) = report.candidates
        return cand.reason, cand.stuck

    # The label was only just added: a review may be starting or running.
    assert scan(RECENT_TS) == ("recent_activity:runs=False,checks=False,label_events=True", False)
    assert (fake_client.added_labels, notified) == ([], [])

    assert scan(OLD_TS) == (reason, True)
    assert fake_client.added_labels == [("org/repo", 1, ["needs-human"])]
    body = fake_client.posted_comments[0][2]
    assert (
        f"- Still labelled `{labels[1]}`, but no active review run was found on this head.\n- To restart"
        in body
    )
    assert "then add `ai-review-requested` (remove it first if already present)" in body
    assert f"no loop labels except {', '.join(sorted(labels[1:]))};" in notified[0]


def test_watchdog_comment_without_leftover_label_has_no_restart_steps(
    fake_client: FakeGitHubClient, sample_config: Config
) -> None:
    fake_client.prs[1] = _open_pr(1, "ai-pr")
    fake_client.reviews[1] = _cr_reviews()
    run_watchdog_scan(fake_client, "org/repo", sample_config, dry_run=False, now=NOW)
    body = fake_client.posted_comments[0][2]
    assert "Still labelled" not in body and "To restart the review" not in body


@pytest.mark.parametrize("status", ["queued", "in_progress"])
def test_watchdog_leaves_a_queued_or_running_review_alone(
    fake_client: FakeGitHubClient, sample_config: Config, status: str
) -> None:
    fake_client.prs = {1: _open_pr(1, *REQUESTED), 2: _open_pr(2, *PENDING)}
    fake_client.workflow_runs_by_sha = {f"sha-{n}": [{"status": status}] for n in (1, 2)}
    report = run_watchdog_scan(fake_client, "org/repo", sample_config, now=NOW)
    assert report.flagged_prs == ()


@pytest.mark.parametrize("workflows", [{}, {"address-feedback.yml": "disabled_manually"}])
@pytest.mark.parametrize("state", ["CHANGES_REQUESTED", "DISMISSED"])
def test_watchdog_without_w3_a_finished_review_waits_for_its_author(
    fake_client: FakeGitHubClient, sample_config: Config, state: str, workflows: dict[str, str]
) -> None:
    """W2 + W6 is a supported install: W2's pending label rests there after a review."""
    fake_client.workflows = workflows
    fake_client.prs = {n: _open_pr(n, *PENDING) for n in (1, 2, 3)}
    fake_client.prs[4] = _open_pr(4, *PENDING, "ai-review-requested")
    fake_client.reviews = {n: [_review(state, f"sha-{n}")] for n in (1, 2, 4)}
    fake_client.issue_events[4] = [REVIEW_STARTED]
    report = run_watchdog_scan(fake_client, "org/repo", _capped(sample_config, 2), now=NOW)
    assert [c.reason for c in report.candidates[:2]] == ["waiting_without_w3"] * 2
    # A review that never finished, or a new one that never started, is still stuck.
    assert report.flagged_prs == (3, 4)
    assert fake_client.workflow_lookups == ["address-feedback.yml"]
    # Nothing beyond the PR and its reviews is fetched for the waiting PRs.
    assert {sha for sha, _ in fake_client.workflow_run_queries if sha} == {"sha-3", "sha-4"}

    evaluation = evaluate_watchdog_candidate(
        repo="org/repo",
        pr_number=1,
        branch="feature/1",
        pr_data=fake_client.prs[1],
        reviews=fake_client.reviews[1],
        workflow_runs=[],
        check_runs=[],
        issue_events=[],
        comments=[],
        config=sample_config,
        w3_installed=False,
        now=NOW,
    )
    assert (evaluation.stuck, evaluation.reason) == (False, "waiting_without_w3")


@pytest.mark.parametrize("label", ["ai-review-pending", "ai-review-requested"])
@pytest.mark.parametrize("state", ["CHANGES_REQUESTED", "DISMISSED"])
def test_watchdog_without_w3_flags_a_newer_review_that_died(
    fake_client: FakeGitHubClient, sample_config: Config, state: str, label: str
) -> None:
    fake_client.workflows = {}
    fake_client.prs = {n: _open_pr(n, *PENDING) for n in (1, 2)}
    fake_client.reviews = {n: [_review(state, f"sha-{n}")] for n in (1, 2)}

    def labelled(at: str) -> list[dict[str, object]]:
        return [{"event": "labeled", "label": {"name": label}, "created_at": at}]

    fake_client.issue_events = {
        1: labelled("2026-10-10T05:59:00Z"),  # the review that finished at 06:00
        2: labelled("2026-10-10T06:01:00Z"),
    }
    report = run_watchdog_scan(fake_client, "org/repo", sample_config, now=NOW)
    assert report.flagged_prs == (2,)
    assert report.candidates[0].reason == "waiting_without_w3"


@pytest.mark.parametrize("workflows", [{}, {"ci-review-gate.yml": "active"}])
@pytest.mark.parametrize("state", ["CHANGES_REQUESTED", "DISMISSED"])
def test_watchdog_without_w3_a_push_ends_the_wait_for_the_author(
    fake_client: FakeGitHubClient, sample_config: Config, state: str, workflows: dict[str, str]
) -> None:
    """The leftover pending label must not hide a pushed fix that nobody reviews."""
    fake_client.workflows = workflows
    fake_client.prs[1] = _open_pr(1, *PENDING)
    fake_client.reviews[1] = [_review(state, "sha-old")]
    fake_client.check_runs["sha-1"] = GREEN
    report = run_watchdog_scan(fake_client, "org/repo", sample_config, dry_run=False, now=NOW)
    assert report.flagged_prs == (1,)
    ((_, _, body),) = fake_client.posted_comments
    assert "Still labelled `ai-review-pending`" in body and "To restart the review" in body


def test_watchdog_without_w3_judges_by_the_last_finished_review(
    fake_client: FakeGitHubClient, sample_config: Config
) -> None:
    fake_client.workflows = {}
    fake_client.prs = {n: _open_pr(n, *PENDING) for n in (1, 2)}
    first = _review("CHANGES_REQUESTED", "sha-old", "2026-10-10T04:00:00Z")
    fake_client.reviews = {
        1: [first, _review("CHANGES_REQUESTED", "sha-1")],
        # The second review only left a comment before it died.
        2: [first, _review("COMMENTED", "sha-2")],
    }
    started = {
        "event": "labeled",
        "label": {"name": "ai-review-pending"},
        "created_at": "2026-10-10T05:00:00Z",
    }
    fake_client.issue_events = {1: [started], 2: [started]}
    report = run_watchdog_scan(fake_client, "org/repo", sample_config, now=NOW)
    assert report.flagged_prs == (2,)


def test_watchdog_without_w3_ignores_a_dismissed_human_review(
    fake_client: FakeGitHubClient, sample_config: Config
) -> None:
    fake_client.workflows = {}
    fake_client.prs[1] = _open_pr(1, *PENDING)
    fake_client.reviews[1] = [{**_review("DISMISSED"), "user": {"login": "octocat"}}]
    report = run_watchdog_scan(fake_client, "org/repo", sample_config, now=NOW)
    assert report.flagged_prs == (1,)


@pytest.mark.parametrize(
    "reviews",
    [[], _cr_reviews("2026-10-10T01:00:00Z"), [_review("APPROVED", "sha-old")]],
    ids=["no-verdict", "changes-requested", "outdated-approval"],
)
def test_watchdog_explains_again_only_when_a_restarted_review_dies(
    fake_client: FakeGitHubClient, sample_config: Config, reviews: list[dict[str, object]]
) -> None:
    fake_client.prs[1] = _open_pr(1, "ai-pr")
    fake_client.reviews[1] = reviews

    def scan() -> bool:
        report = run_watchdog_scan(fake_client, "org/repo", sample_config, dry_run=False, now=NOW)
        (cand,) = report.candidates
        assert cand.stuck
        return cand.should_notify

    def flagged(at: str) -> None:
        body = fake_client.posted_comments[-1][2]
        fake_client.comments[1] = [
            {"body": body, "created_at": at, "user": {"login": "github-actions[bot]"}}
        ]

    assert scan() is True
    flagged("2026-10-10T07:00:00Z")
    # Only needs-human was removed: nothing new to say.
    fake_client.issue_events[1] = [
        {
            "event": "unlabeled",
            "label": {"name": name},
            "created_at": "2026-10-10T08:00:00Z",
        }
        for name in ("needs-human", "ai-review-requested")
    ]
    assert scan() is False
    fake_client.issue_events[1].append(
        {
            "event": "labeled",
            "label": {"name": "ai-review-requested"},
            "created_at": "2026-10-10T08:00:00Z",
        }
    )
    assert scan() is True
    flagged("2026-10-10T08:30:00Z")
    assert scan() is False


def test_watchdog_without_w3_still_flags_requested_changes_without_pending_label(
    fake_client: FakeGitHubClient, sample_config: Config
) -> None:
    fake_client.workflows = {}
    fake_client.prs[1] = _open_pr(1, "ai-pr")
    fake_client.reviews[1] = _cr_reviews()
    report = run_watchdog_scan(fake_client, "org/repo", sample_config, now=NOW)
    assert report.flagged_prs == (1,)
    assert fake_client.workflow_lookups == []


def test_watchdog_failed_w3_lookup_is_a_fetch_error(
    fake_client: FakeGitHubClient, sample_config: Config
) -> None:
    fake_client.errors["is_workflow_active"] = GitHubAPIError("403 forbidden", status_code=403)
    fake_client.prs = {n: _open_pr(n, *PENDING) for n in (1, 2, 3)}
    fake_client.reviews = {n: [_review("CHANGES_REQUESTED", f"sha-{n}")] for n in (1, 2)}
    report = run_watchdog_scan(fake_client, "org/repo", sample_config, now=NOW)
    assert [c.fetch_error for c in report.candidates] == ["403 forbidden"] * 2 + [None]
    assert report.flagged_prs == (3,)
    assert fake_client.workflow_lookups == ["address-feedback.yml"]


def test_watchdog_healthy_pending_prs_do_not_starve_stuck_pr(
    fake_client: FakeGitHubClient, sample_config: Config
) -> None:
    fake_client.prs = {n: _open_pr(n, *LABELLED, "ai-review-pending") for n in (1, 2)}
    fake_client.reviews = {n: [_review("APPROVED", f"sha-{n}")] for n in (1, 2)}
    fake_client.prs[3] = _open_pr(3, "ai-pr")
    report = run_watchdog_scan(fake_client, "org/repo", _capped(sample_config, 1), now=NOW)
    assert [c.reason for c in report.candidates[:2]] == ["latest_verdict:APPROVED"] * 2
    assert report.flagged_prs == (3,)


@pytest.mark.parametrize("commit", ["sha-1", "sha-old"])
def test_watchdog_leaves_a_running_re_review_alone(
    fake_client: FakeGitHubClient, sample_config: Config, commit: str
) -> None:
    fake_client.prs[1] = _open_pr(1, *PENDING)
    fake_client.reviews[1] = [_review("APPROVED", commit)]
    fake_client.issue_events[1] = [
        {"event": "labeled", "label": {"name": "ai-review-pending"}, "created_at": RECENT_TS}
    ]
    report = run_watchdog_scan(fake_client, "org/repo", sample_config, now=NOW)
    assert [c.reason for c in report.candidates] == [
        "recent_activity:runs=False,checks=False,label_events=True"
    ]


def test_watchdog_restart_steps_unblock_w2_with_linked_issue(
    fake_client: FakeGitHubClient, sample_config: Config
) -> None:
    config = _linear_config(sample_config)
    tracker = FakeIssueTrackerClient()
    tracker.issues["REC-42"] = make_tracker_issue("REC-42", labels=("ai-pr",))
    pr = _open_pr(1, *LABELLED, "ai-review-pending")
    pr["head"] = {**pr["head"], "ref": "agent/issue-REC-42"}  # type: ignore[dict-item]
    fake_client.prs[1] = pr
    fake_client.reviews[1] = [_review("APPROVED", "sha-old")]

    def w2_preflight(*labels: str) -> tuple[bool, str]:
        fake_client.prs[1] = {**pr, "labels": [{"name": label} for label in labels]}
        res = check_pr_preflight(fake_client, "org/repo", 1, config, tracker_client=tracker)
        return res.proceed, res.reason

    run_watchdog_scan(
        fake_client, "org/repo", config, dry_run=False, now=NOW, tracker_client=tracker
    )
    body = fake_client.posted_comments[0][2]
    assert "`needs-human` (from the linked issue too, if set there) and `ai-approved`" in body

    # Steps followed on the PR only: the mirrored label on the issue still blocks W2.
    restarted = (*PENDING, "ai-review-requested")
    assert w2_preflight(*restarted) == (False, "linked_issue_blocked:REC-42:needs-human")
    tracker.remove_label("REC-42", "needs-human")
    assert w2_preflight(*restarted, "ai-approved") == (False, "blocked_label:ai-approved")
    # A leftover ai-review-pending does not block it.
    assert w2_preflight(*restarted) == (True, "ok")


@pytest.mark.parametrize("key", ["updated_at", "updatedAt"])
@pytest.mark.parametrize(("labels", "reviews", "reason"), APPROVAL_CASES)
def test_watchdog_recent_pr_update_delays_only_approval_flags(
    fake_client: FakeGitHubClient,
    sample_config: Config,
    labels: tuple[str, ...],
    reviews: list[dict[str, object]],
    reason: str,
    key: str,
) -> None:
    """A push or dismissal is not flagged before CI has had time to register."""
    fake_client.prs = {
        1: {**_open_pr(1, *labels), key: RECENT_TS},
        2: {**_open_pr(2, *labels), key: OLD_TS},
        3: {**_open_pr(3, "ai-pr"), key: RECENT_TS},
        4: {**_open_pr(4, "ai-pr"), key: RECENT_TS},
    }
    on_two = [{**r, "commit_id": "sha-2"} if r["commit_id"] == "sha-1" else r for r in reviews]
    fake_client.reviews = {1: reviews, 2: on_two, 4: _cr_reviews()}
    report = run_watchdog_scan(fake_client, "org/repo", sample_config, now=NOW)
    assert [c.reason for c in report.candidates] == [
        "recent_activity:runs=False,checks=False,label_events=False,pr_updated=True",
        reason,
        "stuck_no_verdict",
        "stuck_new",
    ]


def test_watchdog_recent_changes_requested_is_not_activity(
    fake_client: FakeGitHubClient, sample_config: Config
) -> None:
    fake_client.prs = {1: _open_pr(1, "ai-pr"), 2: _open_pr(2, *LABELLED)}
    fake_client.reviews = {1: _cr_reviews(RECENT_TS), 2: _cr_reviews(RECENT_TS)}
    report = run_watchdog_scan(fake_client, "org/repo", sample_config, now=NOW)
    assert [c.reason for c in report.candidates] == ["stuck_new", UNBACKED]


@pytest.mark.parametrize(
    ("reviews", "reasons"),
    [
        ([], ("stuck_no_verdict", "stuck_no_verdict")),
        ([_review("CHANGES_REQUESTED")], ("stuck_new", "stuck_already_flagged")),
    ],
    ids=["no-verdict", "changes-requested"],
)
def test_watchdog_approval_flag_does_not_silence_a_later_problem(
    fake_client: FakeGitHubClient,
    sample_config: Config,
    reviews: list[dict[str, object]],
    reasons: tuple[str, str],
) -> None:
    fake_client.prs[1] = _open_pr(1, "ai-pr")

    def scan() -> tuple[str, bool]:
        report = run_watchdog_scan(fake_client, "org/repo", sample_config, dry_run=False, now=NOW)
        for comment in fake_client.comments[1]:
            comment |= {"user": {"login": "github-actions[bot]"}, "created_at": RECENT_TS}
        return report.candidates[0].reason, report.candidates[0].should_notify

    fake_client.reviews[1] = [_review("APPROVED")]
    assert scan() == (NOT_LABELLED, True)
    fake_client.reviews[1] = reviews
    assert scan() == (reasons[0], True)
    assert scan() == (reasons[1], False)
    assert len(fake_client.posted_comments) == 2


def test_watchdog_approval_flag_does_not_count_as_last_flag_time(
    fake_client: FakeGitHubClient, sample_config: Config
) -> None:
    """Old flag, newer CHANGES_REQUESTED, then an approval flag: still a reflag."""
    fake_client.prs[1] = _open_pr(1, "ai-pr")
    fake_client.reviews[1] = _cr_reviews("2026-10-10T06:00:00Z")
    fake_client.comments[1] = [
        {
            "body": f"{MARKER_WATCHDOG_FLAGGED}\n{text}",
            "created_at": ts,
            "user": {"login": "github-actions[bot]"},
        }
        for text, ts in (
            ("old flag", "2026-10-10T05:00:00Z"),
            ("- Problem: approval", "2026-10-10T07:00:00Z"),
        )
    ]
    (cand,) = run_watchdog_scan(fake_client, "org/repo", sample_config, now=NOW).candidates
    assert (cand.reason, cand.should_notify) == ("stuck_reflag", True)
    assert (cand.flag_count, cand.last_flag_at) == (1, "2026-10-10T05:00:00Z")


# ---------------------------------------------------------------------------
# Review-only PRs: admitted by `same_repo` without `ai-pr` (REC-102)
# ---------------------------------------------------------------------------


def _checks(conclusion: str = "success", *, skip: str = "") -> list[dict[str, object]]:
    """Old, finished runs of every required check; `Lint` ends with `conclusion`."""
    return [
        {
            "name": name,
            "status": "completed",
            "conclusion": conclusion if name == "Lint" else "success",
            "started_at": OLD_TS,
            "completed_at": OLD_TS,
        }
        for name in ("Unit Tests", "Lint", "Secret Scan")
        if name != skip
    ]


RED, GREEN, NO_LINT = _checks("failure"), _checks(), _checks(skip="Lint")
CR_HEAD = [_review("CHANGES_REQUESTED")]
CR_OLD = [_review("CHANGES_REQUESTED", "sha-old")]
APPROVED_OLD = [_review("APPROVED", "sha-old")]
REVIEW_STARTED = {
    "event": "labeled",
    "label": {"name": "ai-review-requested"},
    "created_at": "2026-10-10T07:00:00Z",
}


@pytest.mark.parametrize(
    ("reviews", "checks", "events", "labels", "conflict", "waits"),
    [
        pytest.param(CR_HEAD, GREEN, [], (), False, True, id="changes-requested"),
        pytest.param(CR_HEAD, GREEN, [REVIEW_STARTED], (), False, False, id="re-review-died"),
        pytest.param(CR_HEAD, RED, [REVIEW_STARTED], (), False, True, id="re-review-ci-red"),
        # W4 failed and dismissed a later approval of the same commit.
        pytest.param(
            [*CR_HEAD, _review("DISMISSED", ts="2026-10-10T06:30:00Z")],
            GREEN,
            [],
            (),
            False,
            False,
            id="later-approval-dismissed",
        ),
        pytest.param(CR_OLD, GREEN, [], (), False, False, id="fix-pushed-never-reviewed"),
        pytest.param(CR_OLD, RED, [], (), False, True, id="fix-pushed-ci-red"),
        pytest.param([], GREEN, [], (), False, False, id="green-never-reviewed"),
        pytest.param([], RED, [], (), False, True, id="ci-red"),
        pytest.param([], [], [], (), False, False, id="ci-never-ran"),
        pytest.param([], [RED[1]], [], (), False, True, id="ci-red-and-incomplete"),
        pytest.param([], _checks("neutral"), [], (), False, False, id="green-with-neutral"),
        pytest.param([], [], [], (), True, True, id="conflict-blocks-ci"),
        pytest.param([], [], [], (), None, True, id="mergeable-not-computed-yet"),
        pytest.param([], GREEN, [], (), None, False, id="mergeable-unknown-but-green"),
        pytest.param([], NO_LINT, [], (), True, True, id="conflict-ci-incomplete"),
        pytest.param([], GREEN, [], (), True, False, id="conflict-but-green"),
        pytest.param(APPROVED_OLD, RED, [], (), False, True, id="outdated-approval-ci-red"),
        pytest.param(APPROVED_OLD, GREEN, [], (), False, False, id="outdated-approval-green"),
        # The label claims an approval this head does not have.
        pytest.param(APPROVED_OLD, RED, [], ("ai-approved",), False, False, id="outdated-label"),
        pytest.param(CR_HEAD, RED, [], ("ai-approved",), False, False, id="unbacked-label"),
        pytest.param([_review("APPROVED")], RED, [], (), False, False, id="approval-unlabelled"),
    ],
)
def test_watchdog_review_only_pr_may_wait_for_its_author(
    fake_client: FakeGitHubClient,
    sample_config: Config,
    reviews: list[dict[str, object]],
    checks: list[dict[str, object]],
    events: list[dict[str, object]],
    labels: tuple[str, ...],
    conflict: bool | None,
    waits: bool,
) -> None:
    config = _capped(sample_config, 25, mode="same_repo")
    fake_client.reviews[1] = reviews
    fake_client.check_runs["sha-1"] = checks
    fake_client.issue_events[1] = events

    def scan(*extra: str) -> tuple[bool, bool]:
        pr = {
            **_open_pr(1, *labels, *extra),
            "mergeable": None if conflict is None else not conflict,
        }
        fake_client.prs[1] = pr
        (cand,) = run_watchdog_scan(fake_client, "org/repo", config, now=NOW).candidates
        evaluation = evaluate_watchdog_candidate(
            repo="org/repo",
            pr_number=1,
            branch="feature/1",
            pr_data=pr,
            reviews=reviews,
            workflow_runs=[],
            check_runs=checks,
            issue_events=events,
            comments=[],
            config=config,
            now=NOW,
        )
        # The scan's short cut and the full evaluation must agree.
        assert (evaluation.stuck, evaluation.reason) == (cand.stuck, cand.reason)
        return cand.stuck, cand.reason == "waiting_for_author"

    assert scan() == (not waits, waits)
    # W3 and W5 own fixes once the PR has opted in, so it is stuck in every case.
    assert scan("ai-pr") == (True, False)


def test_watchdog_waiting_review_only_prs_do_not_starve_stuck_pr(
    fake_client: FakeGitHubClient, sample_config: Config
) -> None:
    fake_client.prs = {n: _open_pr(n) for n in (1, 2, 3)}
    fake_client.reviews = {1: [_review("CHANGES_REQUESTED", "sha-1")]}
    fake_client.check_runs = {"sha-2": RED, "sha-3": GREEN}
    config = _capped(sample_config, 1, mode="same_repo")
    report = run_watchdog_scan(fake_client, "org/repo", config, now=NOW)
    assert report.flagged_prs == (3,)
    # Nothing beyond what the decision needs is fetched for the waiting PRs. For the red
    # one that includes its workflow runs, because a newer run may replace the failure.
    assert {sha for sha, _ in fake_client.workflow_run_queries if sha} == {"sha-2", "sha-3"}


def test_watchdog_tells_review_only_author_how_to_restart(
    fake_client: FakeGitHubClient, sample_config: Config
) -> None:
    fake_client.prs = {1: _open_pr(1), 2: _open_pr(2, "ai-pr")}
    fake_client.check_runs = {"sha-1": GREEN, "sha-2": GREEN}
    config = _capped(sample_config, 5, mode="same_repo")
    run_watchdog_scan(fake_client, "org/repo", config, dry_run=False, now=NOW)
    bodies = {number: body for _, number, body in fake_client.posted_comments}
    assert "then add `ai-review-requested`" in bodies[1]
    assert "If none started, start CI" in bodies[1]
    assert "To restart the review" not in bodies[2] and "start CI" not in bodies[2]


def test_watchdog_review_only_uses_configured_green_conclusions(
    fake_client: FakeGitHubClient, sample_config: Config
) -> None:
    fake_client.prs[1] = _open_pr(1)
    fake_client.check_runs["sha-1"] = _checks("neutral")
    config = _capped(sample_config, 5, mode="same_repo")
    strict = replace(config, checks=replace(config.checks, green_conclusions=("success",)))
    (cand,) = run_watchdog_scan(fake_client, "org/repo", strict, now=NOW).candidates
    assert cand.reason == "waiting_for_author"


def test_watchdog_review_only_reopened_pr_no_longer_waits_for_its_author(
    fake_client: FakeGitHubClient, sample_config: Config
) -> None:
    """W6 can read workflow runs, so it sees that the reopened PR replaced the failure."""
    fake_client.prs[1] = {**_open_pr(1), "mergeable": True}
    failed, passed = _checks("failure"), _checks("success")
    for suite, checks in ((1, failed), (2, passed)):
        for check in checks:
            check |= {"id": suite, "check_suite": {"id": suite}}
    fake_client.check_runs["sha-1"] = failed + passed
    # More runs than the 30 that W6 used to read; the oldest are listed last.
    runs = [{"check_suite_id": n, "workflow_id": n, "event": "push"} for n in range(100, 140)]
    runs += [{"check_suite_id": n, "workflow_id": 1, "event": "pull_request"} for n in (2, 1)]
    fake_client.workflow_runs_by_sha["sha-1"] = [
        {**run, "status": "completed", "updated_at": OLD_TS} for run in runs
    ]
    config = _capped(sample_config, 5, mode="same_repo")
    report = run_watchdog_scan(fake_client, "org/repo", config, now=NOW)
    assert report.flagged_prs == (1,)
    assert fake_client.workflow_run_queries == [("sha-1", None)]


def test_watchdog_flags_pr_whose_required_check_never_registers(
    fake_client: FakeGitHubClient, sample_config: Config
) -> None:
    """W5 only reports this, so W6 has to pick it up."""
    fake_client.prs[1] = _open_pr(1, "ai-pr")
    fake_client.check_runs["sha-1"] = _checks("success")[:1]
    config = _capped(sample_config, 5)
    required = replace(config.checks, required=("Unit Tests", "Never Registers"))
    config = replace(config, checks=required)
    assert run_watchdog_scan(fake_client, "org/repo", config, now=NOW).flagged_prs == (1,)


@pytest.mark.parametrize("status", ["queued", "in_progress", "waiting"])
@pytest.mark.parametrize(("hours", "flagged"), [(23, ()), (25, (1,))])
def test_watchdog_flags_pr_whose_check_does_not_finish_within_a_day(
    fake_client: FakeGitHubClient,
    sample_config: Config,
    status: str,
    hours: int,
    flagged: tuple[int, ...],
) -> None:
    """W5 only reports this, so W6 has to pick it up."""
    since = (NOW - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
    fake_client.prs[1] = _open_pr(1, "ai-pr")
    config = _capped(sample_config, 5)
    unfinished = {"name": "Lint", "status": status, "conclusion": None, "started_at": since}
    fake_client.check_runs["sha-1"] = [*NO_LINT, unfinished]
    assert run_watchdog_scan(fake_client, "org/repo", config, now=NOW).flagged_prs == flagged
    # An approval gate registers no check run until someone approves.
    fake_client.check_runs["sha-1"] = NO_LINT
    fake_client.workflow_runs_by_sha["sha-1"] = [{"status": status, "updated_at": since}]
    assert run_watchdog_scan(fake_client, "org/repo", config, now=NOW).flagged_prs == flagged
    # A longer grace window still applies, and an unknown start is no proof of age.
    fake_client.check_runs["sha-1"] = []
    patient = replace(config, limits=replace(config.limits, watchdog_grace_minutes=48 * 60))
    assert run_watchdog_scan(fake_client, "org/repo", patient, now=NOW).flagged_prs == ()
    fake_client.workflow_runs_by_sha.clear()
    fake_client.check_runs["sha-1"] = [*NO_LINT, {**unfinished, "started_at": None}]
    assert run_watchdog_scan(fake_client, "org/repo", config, now=NOW).flagged_prs == ()


@pytest.mark.parametrize(
    ("reviews", "labels", "stuck"),
    [
        pytest.param([], (), True, id="no-verdict"),
        pytest.param([_review("CHANGES_REQUESTED")], (), True, id="changes-requested"),
        pytest.param([_review("APPROVED", "sha-0")], (), True, id="outdated-approval"),
        pytest.param([_review("APPROVED")], (), True, id="approval-not-labelled"),
        pytest.param([], ("ai-approved",), True, id="unbacked-label"),
        pytest.param([_review("APPROVED")], ("ai-approved",), False, id="done"),
    ],
)
def test_watchdog_unfinished_run_hides_no_problem_for_more_than_a_day(
    fake_client: FakeGitHubClient,
    sample_config: Config,
    reviews: list[dict[str, object]],
    labels: tuple[str, ...],
    stuck: bool,
) -> None:
    """For example a deployment that waits for an approval, which can take 30 days."""
    fake_client.prs[1] = _open_pr(1, "ai-pr", *labels)
    fake_client.reviews[1] = reviews
    fake_client.check_runs["sha-1"] = GREEN
    for hours, flagged in ((23, False), (25, stuck)):
        since = (NOW - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
        fake_client.workflow_runs_by_sha["sha-1"] = [{"status": "waiting", "updated_at": since}]
        report = run_watchdog_scan(fake_client, "org/repo", _capped(sample_config, 5), now=NOW)
        assert report.flagged_prs == ((1,) if flagged else ())


def test_watchdog_authors_mode_expects_fixes_for_allowed_authors(
    fake_client: FakeGitHubClient, sample_config: Config
) -> None:
    fake_client.prs[1] = _open_pr(1, author="claude[bot]")
    fake_client.reviews[1] = CR_HEAD
    config = _capped(sample_config, 5, mode="authors", allowed_authors=("claude[bot]",))
    report = run_watchdog_scan(fake_client, "org/repo", config, now=NOW)
    assert report.flagged_prs == (1,)


@pytest.mark.parametrize("workflows", [{}, {"address-feedback.yml": "disabled_manually"}])
@pytest.mark.parametrize("mode", ["label", "authors"])
@pytest.mark.parametrize("leftover", [(), ("ai-review-pending",)], ids=["clean", "pending"])
@pytest.mark.parametrize(
    ("reviews", "checks", "conflict", "waits"),
    [
        pytest.param([], RED, False, True, id="ci-red"),
        pytest.param(CR_OLD, RED, False, True, id="fix-pushed-ci-red"),
        pytest.param(APPROVED_OLD, RED, False, True, id="outdated-approval-ci-red"),
        pytest.param([], [], True, True, id="conflict-blocks-ci"),
        pytest.param(CR_HEAD, GREEN, False, True, id="changes-requested"),
        # The author is done, but nobody requested a review.
        pytest.param(CR_OLD, GREEN, False, False, id="fix-pushed-ci-green"),
        pytest.param([], GREEN, False, False, id="ci-green"),
    ],
)
def test_watchdog_without_w3_and_w5_every_pr_may_wait_for_its_author(
    fake_client: FakeGitHubClient,
    sample_config: Config,
    workflows: dict[str, str],
    mode: str,
    leftover: tuple[str, ...],
    reviews: list[dict[str, object]],
    checks: list[dict[str, object]],
    conflict: bool,
    waits: bool,
) -> None:
    """REC-110: `needs-human` would block the review of the author's next push."""
    authors = {"allowed_authors": ("claude[bot]",)} if mode == "authors" else {}
    config = _capped(sample_config, 5, mode=mode, **authors)
    label = leftover if mode == "authors" else ("ai-pr", *leftover)
    fake_client.prs[1] = {**_open_pr(1, *label, author="claude[bot]"), "mergeable": not conflict}
    fake_client.reviews[1] = reviews
    fake_client.check_runs["sha-1"] = checks

    def flagged(installed: dict[str, str]) -> bool:
        fake_client.workflows = {"pr-approved.yml": "active", **installed}
        fake_client.workflow_lookups.clear()
        (cand,) = run_watchdog_scan(fake_client, "org/repo", config, now=NOW).candidates
        assert cand.stuck or cand.reason in ("waiting_for_author", "waiting_without_w3")
        return cand.stuck

    assert flagged(workflows) is not waits
    assert flagged({"address-feedback.yml": "active"})
    # W5 alone still pushes CI fixes, but does not answer a review.
    rests = bool(leftover) and reviews is CR_HEAD
    assert flagged({"ci-review-gate.yml": "active"}) is not rests


@pytest.mark.parametrize(
    ("workflows", "lookup_fails", "explained"),
    [
        ({}, False, True),
        ({"address-feedback.yml": "active"}, False, False),
        ({"ci-review-gate.yml": "active"}, False, False),
        ({}, True, False),
    ],
)
def test_watchdog_tells_every_author_how_to_restart_without_w3_and_w5(
    fake_client: FakeGitHubClient,
    sample_config: Config,
    workflows: dict[str, str],
    lookup_fails: bool,
    explained: bool,
) -> None:
    fake_client.workflows = workflows
    if lookup_fails:
        fake_client.errors["is_workflow_active"] = GitHubAPIError("503", status_code=503)
    fake_client.prs[1] = _open_pr(1, "ai-pr")
    fake_client.check_runs["sha-1"] = GREEN
    report = run_watchdog_scan(fake_client, "org/repo", sample_config, dry_run=False, now=NOW)
    # The lookup only changes the wording, so its failure must not stop the flag.
    assert (report.flagged_prs, report.fetch_errors) == ((1,), 0)
    assert fake_client.added_labels == [("org/repo", 1, ["needs-human"])]
    ((_, _, body),) = fake_client.posted_comments
    assert ("then add `ai-review-requested`" in body) is explained


@pytest.mark.parametrize("reviews", [[], CR_HEAD], ids=["ci-red", "changes-requested"])
def test_watchdog_never_waits_for_the_worker_bot(
    fake_client: FakeGitHubClient, sample_config: Config, reviews: list[dict[str, object]]
) -> None:
    """W3 and W5 may be renamed or disabled, and the bot does nothing without them."""
    fake_client.workflows = {}
    fake_client.prs = {
        1: _open_pr(1, "ai-pr", author="CI-Worker[bot]"),
        2: _open_pr(2, "ai-pr"),
    }
    fake_client.check_runs = {"sha-1": RED, "sha-2": RED}
    fake_client.reviews[1] = reviews
    report = run_watchdog_scan(fake_client, "org/repo", sample_config, now=NOW)
    assert report.flagged_prs == (1,)


@pytest.mark.parametrize(
    ("minutes_ago", "author", "active"),
    [(100, "github-actions[bot]", True), (200, "github-actions[bot]", False), (100, "x", False)],
)
def test_watchdog_leaves_a_pr_alone_while_w5_fixes_ci(
    fake_client: FakeGitHubClient,
    sample_config: Config,
    minutes_ago: int,
    author: str,
    active: bool,
) -> None:
    """REC-136: W5 waits for its previous run, so CI can be over for hours when a fix starts."""
    fake_client.prs[1] = _open_pr(1, "ai-pr")
    fake_client.comments[1] = [
        {
            "body": f"{MARKER_TEST_FIX_ATTEMPT}\nStarting",
            "user": {"login": author},
            "created_at": (NOW - timedelta(minutes=minutes_ago)).isoformat(),
        }
    ]
    report = run_watchdog_scan(fake_client, "org/repo", sample_config, now=NOW)
    assert report.flagged_prs == (() if active else (1,))
    assert ("ci_fix=True" in report.candidates[0].reason) is active
