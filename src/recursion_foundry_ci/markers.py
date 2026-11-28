"""HTML marker constants and deterministic comment-marker utilities."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

# Hidden HTML comment markers used for idempotent state tracking across runs.
MARKER_DEFERRED_WORKFLOWS = "<!-- ai-deferred-workflows -->"
MARKER_REVIEW_ATTEMPT = "<!-- ai-review-attempt -->"
MARKER_REVIEW_ESCALATED = "<!-- ai-review-escalated -->"
MARKER_TEST_FIX_ATTEMPT = "<!-- ai-test-fix-attempt -->"
MARKER_TEST_FIX_ESCALATED = "<!-- ai-test-fix-escalated -->"
MARKER_NOOP_ROUND_RECOVERY = "<!-- ai-noop-round-recovery -->"
MARKER_NOOP_ROUND_STALLED = "<!-- ai-noop-round-stalled -->"
MARKER_WATCHDOG_FLAGGED = "<!-- ai-watchdog-flagged -->"


def _comment_author(comment: dict[str, Any]) -> str:
    user = comment.get("user")
    if isinstance(user, dict):
        login = user.get("login")
        if isinstance(login, str):
            return login
    return ""


def _comment_body(comment: dict[str, Any]) -> str:
    body = comment.get("body")
    return body if isinstance(body, str) else ""


def _comment_timestamp(comment: dict[str, Any]) -> str:
    ts = comment.get("created_at")
    return ts if isinstance(ts, str) else ""


def count_marker(
    comments: Sequence[dict[str, Any]],
    marker: str,
    *,
    author_login: str | None = None,
) -> int:
    """Count comments containing `marker`, optionally filtered by exact author login."""
    total = 0
    for comment in comments:
        if author_login is not None and _comment_author(comment) != author_login:
            continue
        if marker in _comment_body(comment):
            total += 1
    return total


def has_marker_from_author(
    comments: Sequence[dict[str, Any]],
    marker: str,
    author_login: str,
) -> bool:
    """Return True if any comment authored by `author_login` contains `marker`."""
    return count_marker(comments, marker, author_login=author_login) > 0


def latest_marker_comment(
    comments: Sequence[dict[str, Any]],
    marker: str,
    *,
    author_login: str | None = None,
) -> dict[str, Any] | None:
    """Return the most recent comment containing `marker` (by `created_at`, else list order)."""
    matches = [
        comment
        for comment in comments
        if (author_login is None or _comment_author(comment) == author_login)
        and marker in _comment_body(comment)
    ]
    if not matches:
        return None
    if any(_comment_timestamp(c) for c in matches):
        return max(matches, key=_comment_timestamp)
    return matches[-1]


def latest_marker_timestamp(
    comments: Sequence[dict[str, Any]],
    marker: str,
    *,
    author_login: str | None = None,
) -> str | None:
    """Return the `created_at` ISO-8601 timestamp of the latest matching marker comment."""
    comment = latest_marker_comment(comments, marker, author_login=author_login)
    if comment is None:
        return None
    ts = _comment_timestamp(comment)
    return ts or None


def extract_post_marker_section(body: str, marker: str) -> str:
    """Extract all lines strictly following the first line containing `marker`.

    Matches the `awk '/marker/{found=1; next} found'` semantics used for
    deferred-work disclosure sections.
    """
    lines = body.splitlines()
    found = False
    collected: list[str] = []
    for line in lines:
        if found:
            collected.append(line)
        elif marker in line:
            found = True
    return "\n".join(collected).strip()
