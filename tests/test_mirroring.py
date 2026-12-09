"""Tests for REC-41 outcome mirroring (`tracker-mirror-outcome` helpers)."""

from __future__ import annotations

from dataclasses import replace

import pytest

from recursion_foundry_ci.config import JiraConfig, LinearConfig, TrackerConfig
from recursion_foundry_ci.linear import LinearAPIError
from recursion_foundry_ci.markers import MARKER_MIRROR_APPROVED, MARKER_MIRROR_NEEDS_HUMAN
from recursion_foundry_ci.mirroring import (
    MIRROR_OUTCOMES,
    MirrorOutcomeError,
    build_mirror_comment,
    mirror_tracker_outcome,
    resolve_outcome_config,
)
from recursion_foundry_ci.tracker import TrackerAPIError
from tests.conftest import FakeIssueTrackerClient, make_tracker_issue


def _linear_config(sample_config):
    # mirror_pr_lifecycle=True: the approved-outcome mirroring tests exercise
    # the real mirror; the mirror_disabled default is tested separately (REC-79).
    return replace(
        sample_config,
        tracker=TrackerConfig(backend="linear", mirror_pr_lifecycle=True),
        linear=LinearConfig(
            team_key="REC",
            worker_author_name="rf-ci-worker",
            state_needs_human="Needs Human",
            state_in_review="In Review",
        ),
    )


def _jira_config(sample_config):
    """Jira backend config whose state names deliberately differ from the
    Linear section, so any test passing asserts the dispatch (not aliasing)."""
    return replace(
        sample_config,
        tracker=TrackerConfig(backend="jira", mirror_pr_lifecycle=True),
        linear=LinearConfig(
            team_key="REC",
            state_needs_human="Linear Parked",
            state_in_review="Linear In Review",
        ),
        jira=JiraConfig(
            base_url="https://jira.example.com",
            project_key="PROJ",
            worker_author_id="acc-123",
            state_needs_human="Needs Human",
            state_in_review="In Review",
        ),
    )


def _tracker_with_issue() -> FakeIssueTrackerClient:
    tracker = FakeIssueTrackerClient()
    tracker.issues["REC-42"] = make_tracker_issue("REC-42", labels=("ai-pr",), state_type="started")
    return tracker


def test_resolve_outcome_config_maps_labels_and_states(sample_config) -> None:
    cfg = _linear_config(sample_config)
    assert resolve_outcome_config("needs-human", cfg) == (
        MARKER_MIRROR_NEEDS_HUMAN,
        "needs-human",
        "Needs Human",
    )
    assert resolve_outcome_config("approved", cfg) == (
        MARKER_MIRROR_APPROVED,
        "ai-approved",
        "In Review",
    )
    with pytest.raises(MirrorOutcomeError, match="Unknown --outcome"):
        resolve_outcome_config("merged", cfg)
    assert MIRROR_OUTCOMES == ("needs-human", "approved")


def test_mirror_tracker_outcome_needs_human_full_flow(sample_config) -> None:
    cfg = _linear_config(sample_config)
    tracker = _tracker_with_issue()

    result = mirror_tracker_outcome(
        tracker,
        cfg,
        issue_id="REC-42",
        outcome="needs-human",
        pr_number=18,
        pr_url="https://github.com/org/repo/pull/18",
        reason="round limit reached",
    )

    assert result.ok is True
    assert result.noop == ""
    assert result.added_labels == ("needs-human",)
    assert result.state_set == "Needs Human"
    assert result.commented is True
    # Add-only: no label was ever removed, and the intake label is untouched.
    assert tracker.removed_labels == []
    assert tracker.added_labels == [("REC-42", ["needs-human"])]
    assert tracker.state_transitions == [("REC-42", "Needs Human")]
    body = tracker.posted_comments[0][1]
    assert body.startswith(MARKER_MIRROR_NEEDS_HUMAN)
    assert "PR [#18](https://github.com/org/repo/pull/18)" in body
    assert "round limit reached" in body


def test_mirror_tracker_outcome_is_idempotent_on_rerun(sample_config) -> None:
    cfg = _linear_config(sample_config)
    tracker = _tracker_with_issue()
    for _ in range(2):
        mirror_tracker_outcome(tracker, cfg, issue_id="REC-42", outcome="needs-human", pr_number=18)
    # The comment is marker-gated: exactly one, no matter how many re-runs.
    assert len(tracker.posted_comments) == 1
    # Label/state mutations stay unconditional idempotent re-assertions.
    assert tracker.added_labels == [("REC-42", ["needs-human"])] * 2


def test_mirror_tracker_outcome_approved_and_empty_state_noop(sample_config) -> None:
    cfg = replace(
        _linear_config(sample_config),
        linear=LinearConfig(team_key="REC", worker_author_name="rf-ci-worker"),
    )
    tracker = _tracker_with_issue()

    result = mirror_tracker_outcome(
        tracker, cfg, issue_id="REC-42", outcome="approved", pr_number=18
    )
    assert result.added_labels == ("ai-approved",)
    assert result.state_set == ""
    assert tracker.state_transitions == []
    body = tracker.posted_comments[0][1]
    assert body.startswith(MARKER_MIRROR_APPROVED)
    # No --pr-url: the comment degrades to a plain PR reference, never a broken link.
    assert "PR #18" in body
    assert "](" not in body


def test_mirror_tracker_outcome_validates_arguments(sample_config) -> None:
    cfg = _linear_config(sample_config)
    tracker = _tracker_with_issue()
    with pytest.raises(MirrorOutcomeError, match="non-empty issue"):
        mirror_tracker_outcome(tracker, cfg, issue_id="  ", outcome="needs-human", pr_number=18)
    with pytest.raises(MirrorOutcomeError, match="positive integer"):
        mirror_tracker_outcome(tracker, cfg, issue_id="REC-42", outcome="needs-human", pr_number=0)
    with pytest.raises(MirrorOutcomeError, match="Unknown --outcome"):
        mirror_tracker_outcome(tracker, cfg, issue_id="REC-42", outcome="closed", pr_number=18)


def test_mirror_tracker_outcome_sanitizes_control_chars(sample_config) -> None:
    cfg = _linear_config(sample_config)
    tracker = _tracker_with_issue()
    mirror_tracker_outcome(
        tracker,
        cfg,
        issue_id="REC-42",
        outcome="needs-human",
        pr_number=18,
        reason="bad\x1b[31mreason\x7f",
    )
    body = tracker.posted_comments[0][1]
    assert "\x1b" not in body and "\x7f" not in body
    assert "bad[31mreason" in body


def test_mirror_tracker_outcome_propagates_tracker_errors_fail_closed(sample_config) -> None:
    cfg = _linear_config(sample_config)
    tracker = _tracker_with_issue()
    tracker.errors["add_labels"] = LinearAPIError("Linear API down", errors=[])
    with pytest.raises(TrackerAPIError):
        mirror_tracker_outcome(tracker, cfg, issue_id="REC-42", outcome="needs-human", pr_number=18)
    # Nothing was commented: the failure happens before any idempotency work.
    assert tracker.posted_comments == []


def test_build_mirror_comment_marker_stays_on_first_line() -> None:
    body = build_mirror_comment(
        outcome="needs-human", marker=MARKER_MIRROR_NEEDS_HUMAN, pr_number=7, pr_url="u", reason=""
    )
    assert body.splitlines()[0] == MARKER_MIRROR_NEEDS_HUMAN


# ---------------------------------------------------------------------------
# REC-62: Jira backend dispatch
# ---------------------------------------------------------------------------


def test_resolve_outcome_config_jira_dispatches_jira_state_names(sample_config) -> None:
    cfg = _jira_config(sample_config)
    assert resolve_outcome_config("needs-human", cfg) == (
        MARKER_MIRROR_NEEDS_HUMAN,
        "needs-human",
        "Needs Human",
    )
    assert resolve_outcome_config("approved", cfg) == (
        MARKER_MIRROR_APPROVED,
        "ai-approved",
        "In Review",
    )


def test_resolve_outcome_config_jira_ignores_linear_section(sample_config) -> None:
    """A cross-seeded config (backend jira + distinct Linear names) must
    resolve ONLY from `[jira]` — the dispatch, not name coincidence, is the
    contract."""
    cfg = _jira_config(sample_config)
    marker, _, state = resolve_outcome_config("needs-human", cfg)
    assert state == "Needs Human"
    assert state != cfg.linear.state_needs_human
    _, _, state = resolve_outcome_config("approved", cfg)
    assert state == cfg.jira.state_in_review
    assert state != cfg.linear.state_in_review


def test_resolve_outcome_config_non_jira_keeps_linear_names(sample_config) -> None:
    """Linear (and the CLI-gated github no-op) keep resolving from
    `[linear]` — pre-REC-62 behavior unchanged."""
    linear_cfg = _linear_config(sample_config)
    assert linear_cfg.tracker.backend == "linear"
    assert resolve_outcome_config("needs-human", linear_cfg)[2] == "Needs Human"
    assert resolve_outcome_config("approved", linear_cfg)[2] == "In Review"
    # GitHub backend: mirroring is a documented no-op at the CLI gate
    # (REC-57), and the resolution still reads `[linear]` (empty state name
    # by default — never an error).
    github_cfg = replace(
        sample_config,
        linear=LinearConfig(team_key="REC", state_needs_human="Needs Human"),
    )
    assert github_cfg.tracker.backend == "github"
    assert resolve_outcome_config("needs-human", github_cfg)[2] == "Needs Human"


def test_mirror_tracker_outcome_jira_full_flow(sample_config) -> None:
    cfg = _jira_config(sample_config)
    tracker = FakeIssueTrackerClient()
    # Jira-flavored issue: state types are status *categories*
    # (`new` / `indeterminate` / `done`, architecture contract §8).
    tracker.issues["PROJ-42"] = make_tracker_issue(
        "PROJ-42", labels=("ai-pr",), state_type="indeterminate"
    )
    tracker.state_types = {"Needs Human": "indeterminate"}

    result = mirror_tracker_outcome(
        tracker,
        cfg,
        issue_id="PROJ-42",
        outcome="needs-human",
        pr_number=18,
        pr_url="https://github.com/org/repo/pull/18",
        reason="watchdog flagged",
    )

    assert result.ok is True
    assert result.noop == ""
    assert result.added_labels == ("needs-human",)
    assert result.state_set == "Needs Human"
    assert result.commented is True
    # Add-only: no label was ever removed, and the intake label is untouched.
    assert tracker.removed_labels == []
    assert tracker.added_labels == [("PROJ-42", ["needs-human"])]
    assert tracker.state_transitions == [("PROJ-42", "Needs Human")]
    assert tracker.issues["PROJ-42"].state_type == "indeterminate"
    body = tracker.posted_comments[0][1]
    assert body.startswith(MARKER_MIRROR_NEEDS_HUMAN)
    assert "PR [#18](https://github.com/org/repo/pull/18)" in body
    assert "watchdog flagged" in body


def test_mirror_tracker_outcome_jira_idempotent_and_add_only(sample_config) -> None:
    cfg = _jira_config(sample_config)
    tracker = FakeIssueTrackerClient()
    tracker.issues["PROJ-42"] = make_tracker_issue("PROJ-42", labels=("ai-pr",), state_type="new")
    for _ in range(2):
        mirror_tracker_outcome(
            tracker, cfg, issue_id="PROJ-42", outcome="needs-human", pr_number=18
        )
    # The comment is marker-gated: exactly one, no matter how many re-runs.
    assert len(tracker.posted_comments) == 1
    # Label/state mutations stay unconditional idempotent re-assertions.
    assert tracker.added_labels == [("PROJ-42", ["needs-human"])] * 2
    assert tracker.removed_labels == []


def test_mirror_tracker_outcome_jira_empty_state_is_noop(sample_config) -> None:
    """An empty (config-disabled) state name keeps the documented no-op:
    labels + marker-gated comment only, never a transition."""
    cfg = replace(
        _jira_config(sample_config),
        jira=JiraConfig(
            base_url="https://jira.example.com",
            project_key="PROJ",
            worker_author_id="acc-123",
        ),
    )
    tracker = FakeIssueTrackerClient()
    tracker.issues["PROJ-42"] = make_tracker_issue("PROJ-42", labels=("ai-pr",))

    result = mirror_tracker_outcome(
        tracker, cfg, issue_id="PROJ-42", outcome="approved", pr_number=18
    )
    assert result.added_labels == ("ai-approved",)
    assert result.state_set == ""
    assert tracker.state_transitions == []
    assert tracker.posted_comments[0][1].startswith(MARKER_MIRROR_APPROVED)


def test_mirror_tracker_outcome_jira_validates_arguments(sample_config) -> None:
    cfg = _jira_config(sample_config)
    tracker = FakeIssueTrackerClient()
    tracker.issues["PROJ-42"] = make_tracker_issue("PROJ-42", labels=("ai-pr",))
    with pytest.raises(MirrorOutcomeError, match="non-empty issue"):
        mirror_tracker_outcome(tracker, cfg, issue_id="  ", outcome="needs-human", pr_number=18)
    with pytest.raises(MirrorOutcomeError, match="positive integer"):
        mirror_tracker_outcome(tracker, cfg, issue_id="PROJ-42", outcome="needs-human", pr_number=0)
    with pytest.raises(MirrorOutcomeError, match="Unknown --outcome"):
        mirror_tracker_outcome(tracker, cfg, issue_id="PROJ-42", outcome="closed", pr_number=18)


def test_mirror_tracker_outcome_jira_propagates_tracker_errors_fail_closed(sample_config) -> None:
    cfg = _jira_config(sample_config)
    tracker = FakeIssueTrackerClient()
    tracker.issues["PROJ-42"] = make_tracker_issue("PROJ-42", labels=("ai-pr",))
    tracker.errors["add_labels"] = TrackerAPIError("Jira API down")
    with pytest.raises(TrackerAPIError):
        mirror_tracker_outcome(
            tracker, cfg, issue_id="PROJ-42", outcome="needs-human", pr_number=18
        )
    assert tracker.posted_comments == []


# ---------------------------------------------------------------------------
# REC-79: `[tracker].mirror_pr_lifecycle = false` gates the approved mirror
# ---------------------------------------------------------------------------


def test_mirror_tracker_outcome_approved_is_noop_when_mirror_disabled(sample_config) -> None:
    """With the default `mirror_pr_lifecycle = false`, approved mirroring is a
    successful no-op (`noop="mirror_disabled"`) with ZERO tracker calls:
    routine lifecycle transitions belong to the native Linear/Jira GitHub
    integrations. Needs-human escalations still run."""
    cfg = _linear_config(sample_config)
    cfg = replace(cfg, tracker=TrackerConfig(backend="linear"))  # default: disabled
    assert cfg.tracker.mirror_pr_lifecycle is False
    tracker = _tracker_with_issue()

    result = mirror_tracker_outcome(
        tracker, cfg, issue_id="REC-42", outcome="approved", pr_number=18
    )
    assert result.ok is True
    assert result.noop == "mirror_disabled"
    assert result.added_labels == ()
    assert result.state_set == ""
    assert result.commented is False
    assert tracker.added_labels == []
    assert tracker.state_transitions == []
    assert tracker.posted_comments == []

    # Needs-human escalations remain active on the same config.
    result = mirror_tracker_outcome(
        tracker, cfg, issue_id="REC-42", outcome="needs-human", pr_number=18
    )
    assert result.ok is True
    assert result.noop == ""
    assert result.added_labels == ("needs-human",)
    assert result.state_set == "Needs Human"
    assert tracker.added_labels == [("REC-42", ["needs-human"])]


def test_mirror_tracker_outcome_approved_jira_mirror_disabled_noop(sample_config) -> None:
    cfg = _jira_config(sample_config)
    cfg = replace(cfg, tracker=TrackerConfig(backend="jira"))  # default: disabled
    assert cfg.tracker.mirror_pr_lifecycle is False
    tracker = _tracker_with_issue()

    result = mirror_tracker_outcome(
        tracker, cfg, issue_id="REC-42", outcome="approved", pr_number=18
    )
    assert result.ok is True
    assert result.noop == "mirror_disabled"
    assert tracker.added_labels == []
    assert tracker.state_transitions == []
    assert tracker.posted_comments == []
