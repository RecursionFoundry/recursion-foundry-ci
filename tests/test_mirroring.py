"""Tests for REC-41 outcome mirroring (`tracker-mirror-outcome` helpers)."""

from __future__ import annotations

from dataclasses import replace

import pytest

from recursion_foundry_ci.config import LinearConfig, TrackerConfig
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
    return replace(
        sample_config,
        tracker=TrackerConfig(backend="linear"),
        linear=LinearConfig(
            team_key="REC",
            worker_author_name="rf-ci-worker",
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
