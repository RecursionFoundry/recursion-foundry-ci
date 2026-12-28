"""Tests for bot review analysis, COMMENTED thread-hygiene filtering, W4 freshness, and W5 staleness."""

from __future__ import annotations

from recursion_foundry_ci.reviews import (
    count_changes_requested,
    extract_commit_timestamp,
    has_verdict_for_sha,
    is_approved_label_stale,
    latest_substantive_verdict,
    validate_approval_freshness,
)


def test_latest_substantive_verdict_ignores_commented_thread_hygiene_reviews() -> None:
    reviews = [
        {
            "id": 100,
            "user": {"login": "ci-reviewer[bot]"},
            "state": "CHANGES_REQUESTED",
            "commit_id": "sha1",
            "submitted_at": "2026-10-01T10:00:00Z",
        },
        # Thread-hygiene reply submitted *after* the verdict must NOT mask CHANGES_REQUESTED!
        {
            "id": 101,
            "user": {"login": "ci-reviewer[bot]"},
            "state": "COMMENTED",
            "commit_id": "sha1",
            "submitted_at": "2026-10-01T10:00:30Z",
        },
        # Human review must not affect bot verdict selection
        {
            "id": 102,
            "user": {"login": "human-dev"},
            "state": "APPROVED",
            "commit_id": "sha1",
            "submitted_at": "2026-10-01T10:01:00Z",
        },
    ]
    verdict = latest_substantive_verdict(reviews, "ci-reviewer[bot]")
    assert verdict is not None
    assert verdict.state == "CHANGES_REQUESTED"
    assert verdict.review_id == 100
    assert count_changes_requested(reviews, "ci-reviewer[bot]") == 1
    assert has_verdict_for_sha(reviews, "ci-reviewer[bot]", "sha1") is True
    assert has_verdict_for_sha(reviews, "ci-reviewer[bot]", "sha2") is False


def test_verdict_for_sha_after_review_id_ignores_earlier_verdicts() -> None:
    def review(review_id: object, state: str) -> dict[str, object]:
        return {
            "id": review_id,
            "user": {"login": "ci-reviewer[bot]"},
            "state": state,
            "commit_id": "sha1",
            "submitted_at": "2026-10-01T10:00:00Z",
        }

    def has(*reviews: dict[str, object], after: int | None) -> bool:
        return has_verdict_for_sha(reviews, "ci-reviewer[bot]", "sha1", after_review_id=after)

    old = review(100, "CHANGES_REQUESTED")
    assert has(old, after=None) is True
    assert has(old, after=0) is True
    assert has(old, after=100) is False
    assert has(old, review(101, "APPROVED"), after=100) is True
    assert has(old, review(101, "COMMENTED"), after=100) is False
    assert has(old, review(None, "APPROVED"), after=100) is False


def test_commented_review_alone_does_not_count_as_verdict_for_sha() -> None:
    reviews = [
        {
            "id": 200,
            "user": {"login": "ci-reviewer[bot]"},
            "state": "COMMENTED",
            "commit_id": "sha1",
            "submitted_at": "2026-10-01T10:00:00Z",
        }
    ]
    assert has_verdict_for_sha(reviews, "ci-reviewer[bot]", "sha1") is False
    assert latest_substantive_verdict(reviews, "ci-reviewer[bot]") is None


def test_w4_approval_freshness_sha_equality() -> None:
    assert validate_approval_freshness("abc123", "abc123") is True
    assert validate_approval_freshness("abc123", "def456") is False
    assert validate_approval_freshness("", "abc123") is False


def test_w5_approved_label_staleness_utc_timestamps_and_fail_stale() -> None:
    reviews = [
        {
            "id": 1,
            "user": {"login": "ci-reviewer[bot]"},
            "state": "APPROVED",
            "commit_id": "sha-old",
            "submitted_at": "2026-10-01T12:00:00Z",
        }
    ]
    # Fresh: approval is after or equal to head commit
    assert is_approved_label_stale(reviews, "ci-reviewer[bot]", "2026-10-01T11:59:00Z") is False
    assert is_approved_label_stale(reviews, "ci-reviewer[bot]", "2026-10-01T12:00:00Z") is False
    # Stale: new commit pushed after approval (handles explicit timezone offsets too)
    assert is_approved_label_stale(reviews, "ci-reviewer[bot]", "2026-10-01T12:01:00Z") is True
    assert is_approved_label_stale(reviews, "ci-reviewer[bot]", "2026-10-01T14:01:00+02:00") is True
    # Fail-stale when timestamps or approvals are missing
    assert is_approved_label_stale(reviews, "ci-reviewer[bot]", None) is True
    assert is_approved_label_stale(reviews, "ci-reviewer[bot]", "not-a-timestamp") is True
    assert is_approved_label_stale([], "ci-reviewer[bot]", "2026-10-01T11:00:00Z") is True

    assert (
        extract_commit_timestamp({"commit": {"committer": {"date": "2026-10-01T12:00:00Z"}}})
        == "2026-10-01T12:00:00Z"
    )
    assert (
        extract_commit_timestamp({"commit": {"author": {"date": "2026-10-01T11:00:00Z"}}})
        == "2026-10-01T11:00:00Z"
    )


def test_dismissed_reviews_are_not_live_verdicts() -> None:
    reviews = [
        {
            # When W4 dismisses an approval, GitHub keeps the same review object
            # with state DISMISSED — no longer a live verdict.
            "id": 300,
            "user": {"login": "ci-reviewer[bot]"},
            "state": "DISMISSED",
            "commit_id": "sha1",
            "submitted_at": "2026-10-01T10:00:00Z",
        },
    ]
    assert has_verdict_for_sha(reviews, "ci-reviewer[bot]", "sha1") is False
    assert latest_substantive_verdict(reviews, "ci-reviewer[bot]") is None


def test_staleness_requires_approval_pinned_to_live_head() -> None:
    reviews = [
        {
            "id": 1,
            "user": {"login": "ci-reviewer[bot]"},
            "state": "APPROVED",
            "commit_id": "sha-old",
            "submitted_at": "2026-10-01T12:00:00Z",
        }
    ]
    # Approval attached to an older commit is stale even when the committer date of
    # the new head was forged/backdated to predate the approval.
    assert (
        is_approved_label_stale(
            reviews, "ci-reviewer[bot]", "2026-10-01T11:00:00Z", live_head_sha="sha-new"
        )
        is True
    )
    # Pinned to the live head -> not stale.
    assert (
        is_approved_label_stale(
            reviews, "ci-reviewer[bot]", "2026-10-01T11:59:00Z", live_head_sha="sha-old"
        )
        is False
    )
    # Missing commit_id on the approval fails closed when a live head is supplied.
    no_commit = [{**reviews[0], "commit_id": ""}]
    assert (
        is_approved_label_stale(
            no_commit, "ci-reviewer[bot]", "2026-10-01T11:59:00Z", live_head_sha="sha-old"
        )
        is True
    )


def test_staleness_fails_when_later_verdict_supersedes_approval() -> None:
    reviews = [
        {
            "id": 1,
            "user": {"login": "ci-reviewer[bot]"},
            "state": "APPROVED",
            "commit_id": "sha1",
            "submitted_at": "2026-10-01T12:00:00Z",
        },
        {
            "id": 2,
            "user": {"login": "ci-reviewer[bot]"},
            "state": "CHANGES_REQUESTED",
            "commit_id": "sha1",
            "submitted_at": "2026-10-01T12:30:00Z",
        },
    ]
    # A later CHANGES_REQUESTED supersedes the approval regardless of timestamps.
    assert (
        is_approved_label_stale(
            reviews, "ci-reviewer[bot]", "2026-10-01T11:59:00Z", live_head_sha="sha1"
        )
        is True
    )
