"""HTML marker constants and deterministic comment-marker utilities."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

# Hidden HTML comment markers used for idempotent state tracking across runs.
MARKER_DEFERRED_WORKFLOWS = "<!-- ai-deferred-workflows -->"

# Login that posts workflow-orchestration marker comments (retry budgets, escalations,
# watchdog flags). All orchestration marker comments are intentionally posted with the
# per-job `GITHUB_TOKEN` (never a GitHub App token) so their author identity is fixed
# and recovery/watchdog marker counting can strictly filter on it. Spoofed markers
# posted by any other account are ignored (see recovery.py / watchdog.py).
ORCHESTRATION_LOGIN = "github-actions[bot]"
MARKER_REVIEW_ATTEMPT = "<!-- ai-review-attempt -->"
MARKER_REVIEW_ESCALATED = "<!-- ai-review-escalated -->"
MARKER_TEST_FIX_ATTEMPT = "<!-- ai-test-fix-attempt -->"
MARKER_TEST_FIX_ESCALATED = "<!-- ai-test-fix-escalated -->"
MARKER_TEST_FIX_INTERRUPTED = "<!-- ai-test-fix-interrupted -->"
MARKER_PROTECTED_PATHS_FLAGGED = "<!-- ai-protected-paths-flagged -->"
MARKER_NOOP_ROUND_RECOVERY = "<!-- ai-noop-round-recovery -->"
MARKER_NOOP_ROUND_STALLED = "<!-- ai-noop-round-stalled -->"
MARKER_WATCHDOG_FLAGGED = "<!-- ai-watchdog-flagged -->"

# Linear-side outcome-mirror markers (REC-41). Deliberately DISTINCT from the
# GitHub-side escalation markers above: the GitHub marker lives on the PR and
# is author-filtered to `github-actions[bot]`, while mirror markers live on the
# linked tracker issue — mirroring the GitHub markers blindly would both leak
# GitHub semantics into the tracker and let marker counts from unrelated
# escalations silence a fresh mirror. Counted WITHOUT author filtering on the
# tracker (see mirroring.py). Trade-off (weaker than the GitHub-side filter):
# ANY workspace member with comment access can post a marker and (a) suppress
# future mirror COMMENTS (label/state mutations stay unconditional and
# idempotent, so an escalation can never be silenced) or (b) flip one
# orphan-sweep requeue into a needs-human escalation — both effects are
# advisory/conservative and require interactive tracker write access.
MARKER_MIRROR_NEEDS_HUMAN = "<!-- rf-ci-mirror-needs-human -->"
MARKER_MIRROR_APPROVED = "<!-- rf-ci-mirror-approved -->"
# Orphan-sweep (W6) markers on the linked tracker issue: the re-queue marker
# gates the one-shot auto re-qualification (a second detection escalates to
# needs-human instead of looping), and the escalation reuses the needs-human
# mirror marker so re-runs stay idempotent.
MARKER_MIRROR_REQUEUED = "<!-- rf-ci-mirror-requeued -->"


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


def _parse_comment_timestamp(value: str) -> float:
    """Best-effort parse of an ISO-8601 timestamp into an epoch float (-inf when unparseable).

    Sorting raw ISO strings misorders timestamps that carry sub-second precision or
    non-UTC offsets; comparing parsed instants is deterministic.
    """
    if not value:
        return float("-inf")
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return float("-inf")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.timestamp()


def latest_marker_comment(
    comments: Sequence[dict[str, Any]],
    marker: str,
    *,
    author_login: str | None = None,
) -> dict[str, Any] | None:
    """Return the most recent comment containing `marker` (by parsed timestamp, else list order)."""
    matches = [
        comment
        for comment in comments
        if (author_login is None or _comment_author(comment) == author_login)
        and marker in _comment_body(comment)
    ]
    if not matches:
        return None
    if any(_comment_timestamp(c) for c in matches):
        return max(matches, key=lambda c: (_parse_comment_timestamp(_comment_timestamp(c)),))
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
    """Extract all lines strictly following `marker` when it appears on the FIRST line.

    The prompt contract requires the marker comment to start with the marker on its
    own first line (`w1-implement.md`, `w3-address-feedback.md`). Anchoring to the
    first line prevents a marker echoed mid-body (in LLM-generated or attacker-
    influenced text) from splicing an arbitrary trailing section into the PR body.
    """
    lines = body.splitlines()
    if not lines or marker not in lines[0]:
        return ""
    return "\n".join(lines[1:]).strip()
