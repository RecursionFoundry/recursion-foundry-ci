"""Tests for W1 PR body, W2 two-tier no-verdict, W3 no-op round, and W5 CI remediation."""

from __future__ import annotations

from typing import Any

import pytest

from recursion_foundry_ci.checks import CheckEvaluation, evaluate_checks
from recursion_foundry_ci.config import Config
from recursion_foundry_ci.markers import (
    MARKER_DEFERRED_WORKFLOWS,
    MARKER_PROTECTED_PATHS_FLAGGED,
    MARKER_REVIEW_ATTEMPT,
    MARKER_REVIEW_ESCALATED,
    MARKER_TEST_FIX_ATTEMPT,
    MARKER_TEST_FIX_ESCALATED,
    MARKER_TEST_FIX_INTERRUPTED,
)
from recursion_foundry_ci.pushes import NO_PUSHES, Pushes
from recursion_foundry_ci.recovery import (
    JIRA_ISSUE_ID_RE,
    ci_fix_needs_scan,
    decide_ci_remediation_budget,
    decide_ci_remediation_post_run,
    decide_no_verdict_recovery,
    decide_noop_round_recovery,
    decide_pr_body,
)

ORCH = "github-actions[bot]"
GREEN, RED, UNFINISHED = (
    CheckEvaluation(all_complete=green or red, all_green=green, any_failed=red, checks=())
    for green, red in ((True, False), (False, True), (False, False))
)


def test_recovery_markers_ignore_spoofed_authors() -> None:
    """Any commenter can post HTML marker text; only the orchestration identity counts."""
    spoofed = [
        {"body": f"{MARKER_REVIEW_ATTEMPT}\nx", "user": {"login": "random-user"}},
        {"body": f"{MARKER_REVIEW_ATTEMPT}\ny", "user": {"login": "random-user"}},
    ]
    decision = decide_no_verdict_recovery(
        has_verdict=False,
        primary_exit_code=1,
        in_job_retry_attempted=True,
        comments=spoofed,
        max_retries=2,
        retry_token_available=True,
    )
    # Spoofed markers do NOT exhaust the retry budget.
    assert decision.action == "retrigger"
    assert decision.prior_attempts == 0
    assert decision.next_attempt == 1

    w5_spoofed = decide_ci_remediation_budget(
        [
            {"body": f"{MARKER_TEST_FIX_ATTEMPT}\nx", "user": {"login": "random-user"}},
            {"body": f"{MARKER_TEST_FIX_ATTEMPT}\ny", "user": {"login": "random-user"}},
        ],
        max_retries=2,
    )
    assert w5_spoofed.action == "run_fix"
    assert w5_spoofed.prior_attempts == 0

    trusted = decide_ci_remediation_budget(
        [
            {"body": f"{MARKER_TEST_FIX_ATTEMPT}\nx", "user": {"login": ORCH}},
            {"body": f"{MARKER_TEST_FIX_ATTEMPT}\ny", "user": {"login": ORCH}},
        ],
        max_retries=2,
    )
    assert trusted.action == "escalate"
    assert trusted.prior_attempts == 2


def test_w1_pr_body_complete_vs_worker_crash_vs_authenticated_deferred_marker() -> None:
    # 1. Normal success, no marker -> Closes #N
    normal = decide_pr_body(
        issue_number=42,
        worker_outcome="success",
        comments=[],
        worker_login="ci-worker[bot]",
    )
    assert normal.closes_issue is True
    assert normal.body.startswith("Closes #42.")

    # 2. Spoofed marker from non-worker user must be ignored -> still Closes #N
    spoofed = decide_pr_body(
        issue_number=42,
        worker_outcome="success",
        comments=[
            {
                "user": {"login": "untrusted-user"},
                "body": f"{MARKER_DEFERRED_WORKFLOWS}\nFake deferred note",
            }
        ],
        worker_login="ci-worker[bot]",
    )
    assert spoofed.closes_issue is True
    assert "Fake deferred note" not in spoofed.body

    # 3. Authenticated deferred-workflows marker -> Part of #N + disclosure section
    deferred = decide_pr_body(
        issue_number=42,
        worker_outcome="success",
        comments=[
            {
                "user": {"login": "ci-worker[bot]"},
                "body": (
                    f"{MARKER_DEFERRED_WORKFLOWS}\n"
                    "### Deferred (requires workflows scope)\n"
                    "- Tracked in #99"
                ),
            }
        ],
        worker_login="ci-worker[bot]",
    )
    assert deferred.closes_issue is False
    assert deferred.body.startswith("Part of #42.")
    assert "Tracked in #99" in deferred.body

    # 4. Crashed/OOM worker -> Part of #N, never auto-closes
    crashed = decide_pr_body(
        issue_number=42,
        worker_outcome="failure",
        comments=[],
        worker_login="ci-worker[bot]",
    )
    assert crashed.closes_issue is False
    assert crashed.body.startswith("Part of #42.")


def test_w2_two_tier_no_verdict_recovery() -> None:
    # Verdict already present -> none
    ok = decide_no_verdict_recovery(
        has_verdict=True,
        primary_exit_code=0,
        in_job_retry_attempted=False,
        comments=[],
        max_retries=2,
        retry_token_available=True,
    )
    assert ok.action == "none"

    # Tier 1: exit 0 with no verdict -> free in-job retry (does not consume budget)
    tier1 = decide_no_verdict_recovery(
        has_verdict=False,
        primary_exit_code=0,
        in_job_retry_attempted=False,
        comments=[],
        max_retries=2,
        retry_token_available=False,
    )
    assert tier1.action == "in_job_retry"
    assert tier1.consume_budget is False

    # Tier 2 without retry token -> fail_no_token WITHOUT burning budget!
    no_tok = decide_no_verdict_recovery(
        has_verdict=False,
        primary_exit_code=0,
        in_job_retry_attempted=True,
        comments=[],
        max_retries=2,
        retry_token_available=False,
    )
    assert no_tok.action == "fail_no_token"
    assert no_tok.consume_budget is False

    # Tier 2 with token and remaining budget -> retrigger (consumes 1 attempt)
    retrigger = decide_no_verdict_recovery(
        has_verdict=False,
        primary_exit_code=1,
        in_job_retry_attempted=False,
        comments=[
            {
                "body": f"{MARKER_REVIEW_ATTEMPT}\nAttempt 1",
                "user": {"login": "github-actions[bot]"},
            }
        ],
        max_retries=2,
        retry_token_available=True,
    )
    assert retrigger.action == "retrigger"
    assert retrigger.next_attempt == 2
    assert retrigger.consume_budget is True

    # Budget exhausted -> escalate (tracks already_escalated for idempotency)
    escalate = decide_no_verdict_recovery(
        has_verdict=False,
        primary_exit_code=1,
        in_job_retry_attempted=True,
        comments=[
            {"body": f"{MARKER_REVIEW_ATTEMPT}\n1", "user": {"login": "github-actions[bot]"}},
            {"body": f"{MARKER_REVIEW_ATTEMPT}\n2", "user": {"login": "github-actions[bot]"}},
            {"body": f"{MARKER_REVIEW_ESCALATED}\ndone", "user": {"login": "github-actions[bot]"}},
        ],
        max_retries=2,
        retry_token_available=True,
    )
    assert escalate.action == "escalate"
    assert escalate.already_escalated is True


def test_w2_without_worker_app_hands_a_dead_review_to_a_human() -> None:
    """REC-110: nothing can re-trigger W2 there, so failing quietly would strand the PR."""

    def decide(**changes: Any) -> tuple[str, str]:
        options: dict[str, Any] = {
            "has_verdict": False,
            "primary_exit_code": 0,
            "in_job_retry_attempted": True,
            "comments": [],
            "max_retries": 2,
            "retry_token_available": False,
            "has_worker_app": False,
            **changes,
        }
        decision = decide_no_verdict_recovery(**options)
        assert decision.consume_budget is False
        assert (decision.marker == MARKER_REVIEW_ESCALATED) is (decision.action == "escalate")
        return decision.action, decision.reason

    assert decide() == ("escalate", "no_worker_app")
    assert decide(primary_exit_code=1, in_job_retry_attempted=False)[0] == "escalate"
    assert decide(in_job_retry_attempted=False)[0] == "in_job_retry"
    assert decide(head_moved=True) == ("none", "head_moved")
    assert decide(blocked_by="not_open") == ("none", "not_open")
    assert decide(has_verdict=True) == ("none", "verdict_present")
    # A Worker App whose token could not be minted is an outage, not a review-only install.
    assert decide(has_worker_app=True)[0] == "fail_no_token"
    assert decide(has_worker_app=True, head_moved=True)[0] == "fail_no_token"


def test_w3_noop_round_recovery_bot_vs_human_and_green_vs_red(sample_config: Config) -> None:
    green_ci = evaluate_checks(
        [
            {
                "name": "Unit Tests",
                "status": "completed",
                "conclusion": "success",
                "started_at": "2026-10-01T00:00:00Z",
            },
            {
                "name": "Lint",
                "status": "completed",
                "conclusion": "success",
                "started_at": "2026-10-01T00:00:00Z",
            },
            {
                "name": "Secret Scan",
                "status": "completed",
                "conclusion": "success",
                "started_at": "2026-10-01T00:00:00Z",
            },
        ],
        sample_config.checks.required,
    )
    red_ci = evaluate_checks(
        [
            {
                "name": "Unit Tests",
                "status": "completed",
                "conclusion": "failure",
                "started_at": "2026-10-01T00:00:00Z",
            },
            {
                "name": "Lint",
                "status": "completed",
                "conclusion": "success",
                "started_at": "2026-10-01T00:00:00Z",
            },
            {
                "name": "Secret Scan",
                "status": "completed",
                "conclusion": "success",
                "started_at": "2026-10-01T00:00:00Z",
            },
        ],
        sample_config.checks.required,
    )

    # Human review -> never auto-reclaimed
    human = decide_noop_round_recovery(
        reviewer_login="human-reviewer",
        expected_bot_reviewer=sample_config.bots.reviewer_login,
        before_sha="sha1",
        live_head_sha="sha1",
        live_labels=["ai-pr"],
        checks_evaluation=green_ci,
        config=sample_config,
    )
    assert human.action == "none"

    # Commits pushed -> W5 handles it
    pushed = decide_noop_round_recovery(
        reviewer_login=sample_config.bots.reviewer_login,
        expected_bot_reviewer=sample_config.bots.reviewer_login,
        before_sha="sha1",
        live_head_sha="sha2",
        live_labels=["ai-pr"],
        checks_evaluation=green_ci,
        config=sample_config,
    )
    assert pushed.action == "none"

    # Unchanged head + bot reviewer + green CI -> reclaim
    reclaim = decide_noop_round_recovery(
        reviewer_login=sample_config.bots.reviewer_login,
        expected_bot_reviewer=sample_config.bots.reviewer_login,
        before_sha="sha1",
        live_head_sha="sha1",
        live_labels=["ai-pr"],
        checks_evaluation=green_ci,
        config=sample_config,
    )
    assert reclaim.action == "reclaim"

    # Unchanged head + bot reviewer + red CI -> stall_escalate
    stall = decide_noop_round_recovery(
        reviewer_login=sample_config.bots.reviewer_login,
        expected_bot_reviewer=sample_config.bots.reviewer_login,
        before_sha="sha1",
        live_head_sha="sha1",
        live_labels=["ai-pr"],
        checks_evaluation=red_ci,
        config=sample_config,
    )
    assert stall.action == "stall_escalate"
    assert "Unit Tests=failure" in stall.check_details

    # Missing SHA -> fail closed
    with pytest.raises(ValueError, match="fail-closed"):
        decide_noop_round_recovery(
            reviewer_login=sample_config.bots.reviewer_login,
            expected_bot_reviewer=sample_config.bots.reviewer_login,
            before_sha="",
            live_head_sha="sha1",
            live_labels=["ai-pr"],
            checks_evaluation=green_ci,
            config=sample_config,
        )


@pytest.mark.parametrize(
    ("comments", "needed"),
    [
        pytest.param([], False, id="no-fix"),
        pytest.param([("flag", ORCH, "02")], False, id="flag-without-fix"),
        pytest.param([("fix", ORCH, "01")], True, id="fix"),
        pytest.param([("fix", "someone", "01")], False, id="fix-by-someone-else"),
        pytest.param([("fix", ORCH, "01"), ("flag", ORCH, "02")], False, id="flagged"),
        pytest.param([("fix", ORCH, "01"), ("flag", "ci-worker[bot]", "02")], True, id="forged"),
        pytest.param(
            [("fix", ORCH, "01"), ("flag", ORCH, "02"), ("fix", ORCH, "03")], True, id="fixed-again"
        ),
        pytest.param([("fix", ORCH, "01"), ("flag", ORCH, "01")], True, id="same-second"),
        pytest.param([("fix", ORCH, "01"), ("flag", ORCH, "")], True, id="flag-without-time"),
        pytest.param([("fix", ORCH, ""), ("flag", ORCH, "02")], True, id="fix-without-time"),
    ],
)
def test_ci_fix_needs_scan_until_a_newer_flag(
    comments: list[tuple[str, str, str]], needed: bool
) -> None:
    markers = {"fix": MARKER_TEST_FIX_ATTEMPT, "flag": MARKER_PROTECTED_PATHS_FLAGGED}
    raw = [
        {
            "body": f"{markers[kind]}\ntext",
            "user": {"login": author},
            "created_at": f"2026-12-29T03:00:{second}Z" if second else None,
        }
        for kind, author, second in comments
    ]
    assert ci_fix_needs_scan(raw) is needed


def test_w5_ci_remediation_budget_and_unchanged_sha_escalation(sample_config: Config) -> None:
    d1 = decide_ci_remediation_budget([], max_retries=2)
    assert d1.action == "run_fix"
    assert d1.next_attempt == 1

    d_cap = decide_ci_remediation_budget(
        [
            {"body": f"{MARKER_TEST_FIX_ATTEMPT}\n1", "user": {"login": "github-actions[bot]"}},
            {"body": f"{MARKER_TEST_FIX_ATTEMPT}\n2", "user": {"login": "github-actions[bot]"}},
            {
                "body": f"{MARKER_TEST_FIX_ESCALATED}\nprior",
                "user": {"login": "github-actions[bot]"},
            },
        ],
        max_retries=2,
    )
    assert d_cap.action == "escalate"
    assert d_cap.already_escalated is True

    # Post-run: unchanged SHA escalates even when worker exited 0
    post_unchanged = decide_ci_remediation_post_run(
        worker_outcome="success",
        before_sha="sha1",
        after_sha="sha1",
        live_labels=["ai-pr"],
        comments=[],
        config=sample_config,
        evaluate_head=lambda: RED,
    )
    assert post_unchanged.action == "escalate"
    assert post_unchanged.reason == "unchanged_head_sha"

    # Post-run: pushed new commit -> no escalation
    post_progress = decide_ci_remediation_post_run(
        worker_outcome="success",
        before_sha="sha1",
        after_sha="sha2",
        live_labels=["ai-pr"],
        comments=[],
        config=sample_config,
        evaluate_head=pytest.fail,
    )
    assert post_progress.action == "none"


# ---------------------------------------------------------------------------
# String issue identifiers / tracker-aware PR bodies (REC-37 / Phase 2)
# ---------------------------------------------------------------------------


def test_w1_pr_body_linear_identifiers() -> None:
    # Success -> Closes REC-42. (Linear's native GitHub integration closes on it.)
    linear = decide_pr_body(
        issue_number="REC-42",
        worker_outcome="success",
        comments=[],
        worker_login="rf-ci-worker",
        tracker_backend="linear",
    )
    assert linear.closes_issue is True
    assert linear.body.startswith("Closes REC-42.")
    assert linear.issue_number is None
    assert linear.issue_id == "REC-42"
    assert linear.to_dict()["issue_id"] == "REC-42"
    assert linear.to_dict()["issue_number"] is None

    # Worker crash -> Part of REC-42. (never auto-closes)
    crashed = decide_pr_body(
        issue_number="REC-42",
        worker_outcome="timeout",
        comments=[],
        worker_login="rf-ci-worker",
        tracker_backend="linear",
    )
    assert crashed.closes_issue is False
    assert crashed.body.startswith("Part of REC-42.")
    assert crashed.reason == "worker_outcome:timeout"

    # Authenticated deferred-workflows marker (Linear worker author) -> Part of.
    deferred = decide_pr_body(
        issue_number="REC-42",
        worker_outcome="success",
        comments=[
            {
                "user": {"login": "random-user"},
                "body": f"{MARKER_DEFERRED_WORKFLOWS}\nSpoofed",
            },
            {
                "user": {"login": "rf-ci-worker"},
                "body": f"{MARKER_DEFERRED_WORKFLOWS}\n### Deferred\n- Add CI step\n",
            },
        ],
        worker_login="rf-ci-worker",
        tracker_backend="linear",
    )
    assert deferred.closes_issue is False
    assert deferred.body.startswith("Part of REC-42.")
    assert "### Deferred\n- Add CI step" in deferred.body


def test_w1_pr_body_github_backward_compat_unchanged() -> None:
    # Default tracker_backend="github" keeps `#42` formatting and int identity.
    body = decide_pr_body(42, "success", [], "ci-worker[bot]")
    assert body.closes_issue is True
    assert body.body.startswith("Closes #42.")
    assert body.issue_number == 42
    assert body.issue_id == ""
    assert body.to_dict()["issue_number"] == 42


def test_w1_pr_body_unknown_tracker_backend_fails_closed() -> None:
    # "jira" is now a supported backend; "gitlab" (programmatic garbage) raises.
    with pytest.raises(ValueError, match="Unknown"):
        decide_pr_body(42, "success", [], "ci-worker[bot]", tracker_backend="gitlab")


def test_w1_pr_body_linear_requires_canonical_identifier() -> None:
    # Decimal string with linear backend -> rejected (ambiguous/dead link).
    with pytest.raises(ValueError):
        decide_pr_body("42", "success", [], "rf-ci-worker", tracker_backend="linear")
    # Lowercase team key -> rejected (Linear identifiers are uppercase).
    with pytest.raises(ValueError):
        decide_pr_body("rec-42", "success", [], "rf-ci-worker", tracker_backend="linear")
    # Zero-padded number -> rejected (canonical numbers only).
    with pytest.raises(ValueError):
        decide_pr_body("REC-007", "success", [], "rf-ci-worker", tracker_backend="linear")
    # Canonical identifier still passes.
    ok = decide_pr_body("REC-42", "success", [], "rf-ci-worker", tracker_backend="linear")
    assert ok.body.startswith("Closes REC-42.")


# ---------------------------------------------------------------------------
# Jira PR body decisions (REC-60)
# ---------------------------------------------------------------------------


def test_w1_pr_body_jira_magic_keywords_and_identity() -> None:
    # Clean completion -> Closes PROJ-42. with string identity, no number.
    jira = decide_pr_body(
        issue_number="PROJ-42",
        worker_outcome="success",
        comments=[],
        worker_login="acct-123",
        tracker_backend="jira",
    )
    assert jira.closes_issue is True
    assert jira.body.startswith("Closes PROJ-42.")
    assert jira.issue_number is None
    assert jira.issue_id == "PROJ-42"
    assert jira.to_dict()["issue_id"] == "PROJ-42"
    assert jira.to_dict()["issue_number"] is None

    # Worker crash -> Part of PROJ-42. (never auto-closes)
    crashed = decide_pr_body(
        issue_number="PROJ-42",
        worker_outcome="timeout",
        comments=[],
        worker_login="acct-123",
        tracker_backend="jira",
    )
    assert crashed.closes_issue is False
    assert crashed.body.startswith("Part of PROJ-42.")
    assert crashed.reason == "worker_outcome:timeout"

    # Authenticated deferred-workflows marker (Jira worker accountId) -> Part
    # of, with the post-marker disclosure section spliced in.
    deferred = decide_pr_body(
        issue_number="PROJ-42",
        worker_outcome="success",
        comments=[
            {
                "user": {"login": "spoofed-account"},
                "body": f"{MARKER_DEFERRED_WORKFLOWS}\nSpoofed",
            },
            {
                "user": {"login": "acct-123"},
                "body": f"{MARKER_DEFERRED_WORKFLOWS}\n### Deferred\n- .github/ deferral\n",
            },
        ],
        worker_login="acct-123",
        tracker_backend="jira",
    )
    assert deferred.closes_issue is False
    assert deferred.body.startswith("Part of PROJ-42.")
    assert "### Deferred\n- .github/ deferral" in deferred.body


def test_w1_pr_body_jira_requires_canonical_identifier() -> None:
    # Decimal number with jira backend -> rejected (ambiguous/dead link).
    with pytest.raises(ValueError):
        decide_pr_body("42", "success", [], "acct-123", tracker_backend="jira")
    # Lowercase project key -> rejected (Jira identifiers are uppercase).
    with pytest.raises(ValueError):
        decide_pr_body("proj-42", "success", [], "acct-123", tracker_backend="jira")
    # Zero-padded number -> rejected (canonical numbers only).
    with pytest.raises(ValueError):
        decide_pr_body("PROJ-007", "success", [], "acct-123", tracker_backend="jira")
    # Zero issue number -> rejected.
    with pytest.raises(ValueError):
        decide_pr_body("PROJ-0", "success", [], "acct-123", tracker_backend="jira")
    # Multi-hyphen (malformed) key -> rejected.
    with pytest.raises(ValueError):
        decide_pr_body("MY-PROJ-42", "success", [], "acct-123", tracker_backend="jira")
    # Canonical identifier still passes (underscore keys are legal).
    ok = decide_pr_body("PROJ_1-42", "success", [], "acct-123", tracker_backend="jira")
    assert ok.body.startswith("Closes PROJ_1-42.")
    assert ok.issue_id == "PROJ_1-42"


def test_w1_pr_body_empty_worker_login_fails_closed() -> None:
    """Empty/whitespace worker_login must fail closed for every backend: an
    authorless Jira comment normalizes to {"user": {"login": ""}}, which an
    empty identity would otherwise authenticate."""
    for backend in ("github", "linear", "jira"):
        with pytest.raises(ValueError, match="worker_login"):
            decide_pr_body(
                "PROJ-42" if backend == "jira" else ("REC-42" if backend == "linear" else 42),
                "success",
                [],
                "",
                tracker_backend=backend,
            )
        with pytest.raises(ValueError, match="worker_login"):
            decide_pr_body(
                "PROJ-42" if backend == "jira" else ("REC-42" if backend == "linear" else 42),
                "success",
                [],
                "   ",
                tracker_backend=backend,
            )
    # A non-string identity is equally rejected.
    with pytest.raises(ValueError, match="worker_login"):
        decide_pr_body("PROJ-42", "success", [], None, tracker_backend="jira")


def test_w1_pr_body_jira_spoofed_marker_ignored_with_real_identity() -> None:
    # Authorless comments normalize to login "" and can never match a real
    # non-empty identity — the spoofing guard holds end-to-end.
    decision = decide_pr_body(
        issue_number="PROJ-42",
        worker_outcome="success",
        comments=[
            {"user": {"login": ""}, "body": f"{MARKER_DEFERRED_WORKFLOWS}\nSpoofed"},
        ],
        worker_login="acct-123",
        tracker_backend="jira",
    )
    assert decision.closes_issue is True
    assert decision.body.startswith("Closes PROJ-42.")
    assert "Spoofed" not in decision.body


def test_jira_issue_id_re_canonical_shape() -> None:
    """`JIRA_ISSUE_ID_RE` is exported for watchdog/CLI wiring (REC-62, REC-57)."""
    assert JIRA_ISSUE_ID_RE.fullmatch("PROJ-42")
    assert JIRA_ISSUE_ID_RE.fullmatch("PROJ_1-42")
    assert not JIRA_ISSUE_ID_RE.fullmatch("proj-42")
    assert not JIRA_ISSUE_ID_RE.fullmatch("PROJ-0")
    assert not JIRA_ISSUE_ID_RE.fullmatch("PROJ-007")
    assert not JIRA_ISSUE_ID_RE.fullmatch("MY-PROJ-42")


@pytest.mark.parametrize(
    ("started", "interrupted", "max_retries", "used", "action"),
    [
        (1, 1, 2, 0, "run_fix"),
        (2, 1, 2, 1, "run_fix"),
        (3, 1, 2, 2, "escalate"),
        # The free ones run out: this bounds the paid runs, whatever interrupts them.
        (3, 3, 2, 1, "run_fix"),
        (4, 4, 2, 2, "escalate"),
        (1, 1, 1, 0, "run_fix"),
        (2, 2, 1, 1, "escalate"),
        (0, 0, 0, 0, "escalate"),
        # Somebody deleted the attempt's comment.
        (0, 1, 2, 0, "run_fix"),
    ],
)
def test_w5_interrupted_attempts_are_free_up_to_the_limit(
    started: int, interrupted: int, max_retries: int, used: int, action: str
) -> None:
    comments = [
        {"body": f"{marker}\nText", "user": {"login": ORCH}}
        for marker, count in (
            (MARKER_TEST_FIX_ATTEMPT, started),
            (MARKER_TEST_FIX_INTERRUPTED, interrupted),
        )
        for _ in range(count)
    ]
    decision = decide_ci_remediation_budget(comments, max_retries)
    assert (decision.prior_attempts, decision.action) == (used, action)
    # Nobody else can make an attempt free.
    spoofed = [{**c, "user": {"login": "octocat"}} for c in comments[started:]]
    decision = decide_ci_remediation_budget(comments[:started] + spoofed, max_retries)
    assert decision.prior_attempts == started


BOTH = Pushes(by_worker=True, superseded=True)


@pytest.mark.parametrize(
    ("outcome", "pushes", "job_cancelled", "action", "reason"),
    [
        # Somebody else pushed: no escalation, whatever became of the worker.
        ("failure", Pushes(superseded=True), False, "interrupted", "superseded"),
        ("success", Pushes(superseded=True), False, "interrupted", "superseded"),
        ("cancelled", Pushes(superseded=True), True, "interrupted", "superseded"),
        ("failure", BOTH, False, "none", "superseded"),
        ("cancelled", BOTH, True, "none", "superseded"),
        # The run was cancelled.
        ("cancelled", NO_PUSHES, True, "interrupted", "job_cancelled"),
        ("skipped", NO_PUSHES, True, "interrupted", "job_cancelled"),
        ("cancelled", Pushes(by_worker=True), True, "none", "job_cancelled"),
        ("failure", Pushes(by_worker=True), True, "none", "job_cancelled"),
        # As before.
        ("skipped", NO_PUSHES, False, "escalate", "worker_outcome:skipped"),
        ("failure", Pushes(by_worker=True), False, "escalate", "worker_outcome:failure"),
        ("success", Pushes(by_worker=True), False, "none", "progress_made_or_already_flagged"),
        ("success", NO_PUSHES, False, "escalate", "unchanged_head_sha"),
    ],
)
def test_w5_post_run_tells_an_interrupted_fix_from_a_failed_one(
    sample_config: Config,
    outcome: str,
    pushes: Pushes,
    job_cancelled: bool,
    action: str,
    reason: str,
) -> None:
    decision = decide_ci_remediation_post_run(
        worker_outcome=outcome,
        before_sha="sha1",
        after_sha="sha1" if pushes == NO_PUSHES else "sha2",
        live_labels=["ai-pr"],
        comments=[],
        config=sample_config,
        # Asked only if a failed check would mean `needs-human`.
        evaluate_head=(lambda: RED) if action == "escalate" else pytest.fail,
        pushes=pushes,
        job_cancelled=job_cancelled,
    )
    assert (decision.action, decision.reason) == (action, reason)
    assert decision.to_dict()["interrupted"] is (action == "interrupted")
    assert (decision.marker == MARKER_TEST_FIX_INTERRUPTED) is (action == "interrupted")


@pytest.mark.parametrize("outcome", ["success", "failure"])
def test_a_cancellation_after_the_worker_has_ended(sample_config: Config, outcome: str) -> None:
    """The attempt counts if the worker ended by itself, but not if green checks stopped it."""
    actions = [
        decide_ci_remediation_post_run(
            worker_outcome=outcome,
            before_sha="sha1",
            after_sha="sha1",
            live_labels=["ai-pr"],
            comments=[],
            config=sample_config,
            evaluate_head=lambda checks=checks: checks,
            job_cancelled=True,
        ).action
        for checks in (GREEN, RED, UNFINISHED)
    ]
    assert actions == ["interrupted", "none", "none"]


@pytest.mark.parametrize("outcome", ["success", "failure", "cancelled", "skipped", ""])
@pytest.mark.parametrize("by_worker", [False, True])
@pytest.mark.parametrize("superseded", [False, True])
@pytest.mark.parametrize("attempts", [0, 1, 9])
def test_a_cancelled_w5_run_never_escalates(
    sample_config: Config, outcome: str, by_worker: bool, superseded: bool, attempts: int
) -> None:
    comment = {"body": MARKER_TEST_FIX_ATTEMPT, "user": {"login": ORCH}}
    decision = decide_ci_remediation_post_run(
        worker_outcome=outcome,
        before_sha="sha1",
        after_sha="sha2" if by_worker or superseded else "sha1",
        live_labels=["ai-pr"],
        comments=[comment] * attempts,
        config=sample_config,
        evaluate_head=lambda: RED,
        pushes=Pushes(by_worker=by_worker, superseded=superseded),
        job_cancelled=True,
    )
    assert decision.action in ("interrupted", "none")


@pytest.mark.parametrize(
    ("outcome", "by_worker", "checks", "action", "reason"),
    [
        # Somebody re-ran CI, which `wait-for-push` may have noticed.
        ("failure", False, GREEN, "interrupted", "checks_green"),
        ("success", False, GREEN, "interrupted", "checks_green"),
        # A re-run is still going, or has not created its checks yet.
        ("failure", False, UNFINISHED, "none", "checks_not_failed"),
        ("success", False, UNFINISHED, "none", "checks_not_failed"),
        # The worker failed after its push, so CI decides about the new commit.
        ("failure", True, UNFINISHED, "none", "checks_not_failed"),
        ("failure", True, GREEN, "none", "checks_green"),
        ("failure", True, RED, "escalate", "worker_outcome:failure"),
    ],
)
def test_w5_escalates_only_while_a_check_of_the_head_is_red(
    sample_config: Config,
    outcome: str,
    by_worker: bool,
    checks: CheckEvaluation,
    action: str,
    reason: str,
) -> None:
    decision = decide_ci_remediation_post_run(
        worker_outcome=outcome,
        before_sha="sha1",
        after_sha="sha2" if by_worker else "sha1",
        live_labels=["ai-pr"],
        comments=[],
        config=sample_config,
        evaluate_head=lambda: checks,
        pushes=Pushes(by_worker=by_worker),
    )
    assert (decision.action, decision.reason) == (action, reason)
    assert (decision.marker == MARKER_TEST_FIX_INTERRUPTED) is (action == "interrupted")
