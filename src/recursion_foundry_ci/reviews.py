"""Unified paginated bot-review analysis, approval freshness, and staleness checks."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any


@dataclass(frozen=True)
class ReviewVerdict:
    review_id: int | None
    state: str
    commit_id: str
    submitted_at: str
    author_login: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "review_id": self.review_id,
            "state": self.state,
            "commit_id": self.commit_id,
            "submitted_at": self.submitted_at,
            "author_login": self.author_login,
        }


def _review_author(review: dict[str, Any]) -> str:
    user = review.get("user")
    if isinstance(user, dict):
        login = user.get("login")
        if isinstance(login, str):
            return login
    return ""


def _review_state(review: dict[str, Any]) -> str:
    state = review.get("state")
    return str(state).upper() if isinstance(state, str) else ""


def parse_iso8601_utc(value: str | None) -> datetime | None:
    """Parse an ISO-8601 timestamp into a timezone-aware UTC datetime, or None if invalid."""
    if not value or not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def has_verdict_for_sha(
    reviews: Sequence[dict[str, Any]],
    reviewer_login: str,
    sha: str,
    *,
    after_review_id: int | None = None,
) -> bool:
    """Return True if `reviewer_login` submitted a substantive verdict review for `sha`.

    Substantive verdicts are `APPROVED` and `CHANGES_REQUESTED` only. `COMMENTED`
    reviews (in-thread hygiene replies) never satisfy the verdict check, and
    `DISMISSED` reviews are excluded too: a dismissed review is no longer a live
    verdict (W4 dismisses stale/failed approvals), and counting it made W2 report
    `action=none` on a PR with no actual verdict, deadlocking the loop silently.

    With `after_review_id`, only reviews with a higher id count, so a re-review
    of an unchanged commit is not satisfied by its earlier verdict.
    """
    if not sha:
        return False
    for review in reviews:
        if _review_author(review) != reviewer_login:
            continue
        if str(review.get("commit_id") or "") != sha:
            continue
        if after_review_id is not None:
            review_id = review.get("id")
            if not isinstance(review_id, int) or review_id <= after_review_id:
                continue
        state = _review_state(review)
        if state in {"APPROVED", "CHANGES_REQUESTED"}:
            return True
    return False


def finished_reviews(
    reviews: Sequence[dict[str, Any]], reviewer_login: str
) -> list[dict[str, Any]]:
    """The verdicts from `reviewer_login`, including those dismissed since."""
    return [
        review
        for review in reviews
        if _review_author(review) == reviewer_login
        and _review_state(review) in {"APPROVED", "CHANGES_REQUESTED", "DISMISSED"}
    ]


def latest_finished_review_at(
    reviews: Sequence[dict[str, Any]], reviewer_login: str
) -> datetime | None:
    """When `reviewer_login` last finished a review, including one dismissed since."""
    times = [
        parse_iso8601_utc(review.get("submitted_at"))
        for review in finished_reviews(reviews, reviewer_login)
    ]
    return max((t for t in times if t is not None), default=None)


def count_changes_requested(
    reviews: Sequence[dict[str, Any]],
    reviewer_login: str,
) -> int:
    """Count all `CHANGES_REQUESTED` reviews authored by `reviewer_login` (paginated list)."""
    return sum(
        1
        for review in reviews
        if _review_author(review) == reviewer_login and _review_state(review) == "CHANGES_REQUESTED"
    )


def latest_substantive_verdict(
    reviews: Sequence[dict[str, Any]],
    reviewer_login: str,
) -> ReviewVerdict | None:
    """Return the latest live verdict review from `reviewer_login`.

    Strictly ignores `COMMENTED` reviews (which GitHub generates for in-thread
    hygiene replies submitted *after* a verdict), `PENDING` unsubmitted reviews,
    and `DISMISSED` reviews (no longer a live verdict), and ignores reviews
    lacking `submitted_at`.
    """
    candidates: list[tuple[datetime, int, dict[str, Any]]] = []
    for idx, review in enumerate(reviews):
        if _review_author(review) != reviewer_login:
            continue
        state = _review_state(review)
        if not state or state in {"COMMENTED", "PENDING", "DISMISSED"}:
            continue
        submitted_raw = review.get("submitted_at")
        dt = parse_iso8601_utc(submitted_raw if isinstance(submitted_raw, str) else None)
        if dt is None:
            continue
        review_id = review.get("id")
        tie_breaker = int(review_id) if isinstance(review_id, int) else idx
        candidates.append((dt, tie_breaker, review))

    if not candidates:
        return None

    _, _, latest = max(candidates, key=lambda item: (item[0], item[1]))
    raw_id = latest.get("id")
    return ReviewVerdict(
        review_id=int(raw_id) if isinstance(raw_id, int) else None,
        state=_review_state(latest),
        commit_id=str(latest.get("commit_id") or ""),
        submitted_at=str(latest.get("submitted_at") or ""),
        author_login=reviewer_login,
    )


def validate_approval_freshness(
    live_head_sha: str,
    review_commit_id: str,
) -> bool:
    """W4 SHA-equality gate: return True iff the approval matches the live PR head SHA."""
    if not live_head_sha or not review_commit_id:
        return False
    return live_head_sha.strip() == review_commit_id.strip()


def approves_commit(reviews: Sequence[dict[str, Any]], reviewer_login: str, sha: str) -> bool:
    """True if the latest live verdict from `reviewer_login` approves exactly this commit."""
    verdict = latest_substantive_verdict(reviews, reviewer_login)
    return (
        verdict is not None
        and verdict.state == "APPROVED"
        and validate_approval_freshness(sha, verdict.commit_id)
    )


def latest_approval(
    reviews: Sequence[dict[str, Any]],
    reviewer_login: str,
) -> ReviewVerdict | None:
    """Return the most recent `APPROVED` review from `reviewer_login`."""
    candidates: list[tuple[datetime, int, dict[str, Any]]] = []
    for idx, review in enumerate(reviews):
        if _review_author(review) != reviewer_login:
            continue
        if _review_state(review) != "APPROVED":
            continue
        submitted_raw = review.get("submitted_at")
        dt = parse_iso8601_utc(submitted_raw if isinstance(submitted_raw, str) else None)
        if dt is None:
            continue
        review_id = review.get("id")
        tie_breaker = int(review_id) if isinstance(review_id, int) else idx
        candidates.append((dt, tie_breaker, review))

    if not candidates:
        return None

    _, _, latest = max(candidates, key=lambda item: (item[0], item[1]))
    raw_id = latest.get("id")
    return ReviewVerdict(
        review_id=int(raw_id) if isinstance(raw_id, int) else None,
        state="APPROVED",
        commit_id=str(latest.get("commit_id") or ""),
        submitted_at=str(latest.get("submitted_at") or ""),
        author_login=reviewer_login,
    )


def is_approved_label_stale(
    reviews: Sequence[dict[str, Any]],
    reviewer_login: str,
    head_committed_at: str | None,
    live_head_sha: str = "",
) -> bool:
    """W5 UTC ISO-8601 timestamp check for `ai-approved` label staleness.

    Returns True (stale — fail-closed) if any of:
    - `live_head_sha` is provided and the latest approval's `commit_id` does not
      exactly match it (approval pinned to an older commit, or missing commit_id),
    - the latest live verdict from `reviewer_login` is not `APPROVED` (e.g. a later
      `CHANGES_REQUESTED` supersedes the approval),
    - no `APPROVED` review from `reviewer_login` with a valid `submitted_at` exists,
    - `head_committed_at` is missing or unparseable, OR
    - the latest approval timestamp is strictly earlier than `head_committed_at`
      (catches commits pushed after the approval even when the committer date was
      forged/backdated is handled by the exact commit_id match above).
    """
    head_dt = parse_iso8601_utc(head_committed_at)
    if head_dt is None:
        return True

    approval = latest_approval(reviews, reviewer_login)
    if approval is None:
        return True

    if live_head_sha and approval.commit_id != live_head_sha:
        return True

    # A later non-comment verdict (e.g. CHANGES_REQUESTED) supersedes the approval.
    latest = latest_substantive_verdict(reviews, reviewer_login)
    if latest is None or latest.state != "APPROVED":
        return True

    approval_dt = parse_iso8601_utc(approval.submitted_at)
    if approval_dt is None:
        return True

    return approval_dt < head_dt


def extract_commit_timestamp(commit_obj: dict[str, Any]) -> str | None:
    """Extract `commit.committer.date` (fallback `commit.author.date`) from a commit API payload."""
    commit = commit_obj.get("commit")
    if not isinstance(commit, dict):
        return None
    for role in ("committer", "author"):
        info = commit.get(role)
        if isinstance(info, dict):
            date_val = info.get("date")
            if isinstance(date_val, str) and date_val.strip():
                return date_val.strip()
    return None
