"""W6 flag-only idempotent watchdog evaluator for silently dead-ended review loops."""

from __future__ import annotations

import contextlib
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any

from recursion_foundry_ci.config import Config
from recursion_foundry_ci.github import GitHubAPIError, GitHubClient
from recursion_foundry_ci.markers import (
    MARKER_WATCHDOG_FLAGGED,
    ORCHESTRATION_LOGIN,
    count_marker,
    latest_marker_timestamp,
)
from recursion_foundry_ci.preflight import extract_label_names
from recursion_foundry_ci.reviews import latest_substantive_verdict, parse_iso8601_utc


class WatchdogAllFetchesFailedError(RuntimeError):
    """Raised when every candidate PR fetch failed so the backstop never fails silently."""


@dataclass(frozen=True)
class WatchdogCandidateEvaluation:
    pr_number: int
    branch: str
    stuck: bool
    should_ensure_label: bool
    should_notify: bool
    reflag: bool
    reason: str
    head_sha: str = ""
    labels: tuple[str, ...] = field(default_factory=tuple)
    latest_verdict_state: str = ""
    latest_verdict_at: str = ""
    latest_verdict_id: int | None = None
    last_flag_at: str = ""
    flag_count: int = 0
    recent_runs_summary: tuple[str, ...] = field(default_factory=tuple)
    fetch_error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "pr_number": self.pr_number,
            "branch": self.branch,
            "stuck": self.stuck,
            "should_ensure_label": self.should_ensure_label,
            "should_notify": self.should_notify,
            "reflag": self.reflag,
            "reason": self.reason,
            "head_sha": self.head_sha,
            "labels": list(self.labels),
            "latest_verdict_state": self.latest_verdict_state,
            "latest_verdict_at": self.latest_verdict_at,
            "latest_verdict_id": self.latest_verdict_id,
            "last_flag_at": self.last_flag_at,
            "flag_count": self.flag_count,
            "recent_runs_summary": list(self.recent_runs_summary),
            "fetch_error": self.fetch_error,
        }


@dataclass(frozen=True)
class WatchdogScanReport:
    cutoff_iso: str
    grace_minutes: int
    scanned: int
    fetch_errors: int
    mutation_errors: int
    dry_run: bool
    candidates: tuple[WatchdogCandidateEvaluation, ...]

    @property
    def flagged_prs(self) -> tuple[int, ...]:
        return tuple(c.pr_number for c in self.candidates if c.stuck and c.should_notify)

    def to_dict(self) -> dict[str, Any]:
        return {
            "cutoff": self.cutoff_iso,
            "grace_minutes": self.grace_minutes,
            "scanned": self.scanned,
            "fetch_errors": self.fetch_errors,
            "mutation_errors": self.mutation_errors,
            "dry_run": self.dry_run,
            "flagged_prs": list(self.flagged_prs),
            "candidates": [c.to_dict() for c in self.candidates],
        }


def _is_after_cutoff(ts_str: str | None, cutoff: datetime) -> bool:
    dt = parse_iso8601_utc(ts_str)
    return dt is not None and dt > cutoff


def _has_active_workflow_runs(runs: Sequence[dict[str, Any]], cutoff: datetime) -> bool:
    # `waiting`/`requested`/`pending`/`action_required` are live runner states
    # (queued jobs waiting on runners or approvals) — treat them as active so the
    # watchdog never flags a PR whose CI simply has not been picked up yet.
    active_statuses = {
        "queued",
        "in_progress",
        "waiting",
        "requested",
        "pending",
        "action_required",
    }
    for run in runs:
        status = str(run.get("status") or "").lower()
        if status in active_statuses:
            return True
        if status == "completed" and _is_after_cutoff(run.get("updated_at"), cutoff):
            return True
    return False


def _has_active_check_runs(check_runs: Sequence[dict[str, Any]], cutoff: datetime) -> bool:
    """Check-run recency on head is the proxy for W5 (`workflow_run`) activity."""
    for run in check_runs:
        status = str(run.get("status") or "").lower()
        if status != "completed":
            return True
        ts = run.get("completed_at") or run.get("started_at")
        if _is_after_cutoff(ts if isinstance(ts, str) else None, cutoff):
            return True
    return False


def _has_active_label_events(
    events: Sequence[dict[str, Any]],
    loop_labels: Sequence[str],
    cutoff: datetime,
) -> bool:
    tracked = set(loop_labels)
    for event in events:
        kind = str(event.get("event") or "").lower()
        if kind not in {"labeled", "unlabeled"}:
            continue
        label_obj = event.get("label")
        label_name = label_obj.get("name") if isinstance(label_obj, dict) else ""
        if label_name not in tracked:
            continue
        if _is_after_cutoff(event.get("created_at"), cutoff):
            return True
    return False


def _format_recent_runs(runs: Sequence[dict[str, Any]], limit: int = 5) -> tuple[str, ...]:
    lines: list[str] = []
    for run in list(runs)[:limit]:
        name = run.get("name") or "unknown"
        status = run.get("status") or "unknown"
        conclusion = run.get("conclusion") or "-"
        event = run.get("event") or "unknown"
        url = run.get("html_url") or ""
        lines.append(f"- {name} — {status}/{conclusion} ({event}) — {url}")
    return tuple(lines)


def format_watchdog_comment(
    evaluation: WatchdogCandidateEvaluation,
    config: Config,
    cutoff_iso: str,
) -> str:
    """Build the evidence-rich flag-only watchdog comment body."""
    runs_block = (
        "\n".join(evaluation.recent_runs_summary)
        if evaluation.recent_runs_summary
        else "none found"
    )
    labels_display = ", ".join(evaluation.labels) if evaluation.labels else "none"
    return (
        f"{MARKER_WATCHDOG_FLAGGED}\n"
        "Watchdog (W6): this review loop looks dead-ended. This is a flag-only escalation — "
        "no automated recovery was attempted.\n\n"
        f"- Latest `{config.bots.reviewer_login}` review: {evaluation.latest_verdict_state} "
        f"(submitted {evaluation.latest_verdict_at or 'unknown'}, "
        f"review id {evaluation.latest_verdict_id or 'unknown'})\n"
        f"- Current labels: [{labels_display}]\n"
        f"- Head: `{evaluation.head_sha}`\n"
        f"- Grace window: no loop-label change, workflow run, or check-run activity in the last "
        f"{config.limits.watchdog_grace_minutes} minutes (cutoff {cutoff_iso}).\n\n"
        f"Recent workflow runs on this head:\n{runs_block}\n\n"
        "Recovery is owned by W2/W3/W4/W5 or a human; this flag never re-adds loop labels or "
        "re-requests review."
    )


def evaluate_watchdog_candidate(
    *,
    pr_number: int,
    branch: str,
    pr_data: dict[str, Any],
    reviews: Sequence[dict[str, Any]],
    workflow_runs: Sequence[dict[str, Any]],
    check_runs: Sequence[dict[str, Any]],
    issue_events: Sequence[dict[str, Any]],
    comments: Sequence[dict[str, Any]],
    config: Config,
    now: datetime | None = None,
) -> WatchdogCandidateEvaluation:
    """Pure W6 evaluation for a single candidate PR."""
    current_time = (now or datetime.now(UTC)).astimezone(UTC)
    cutoff = current_time - timedelta(minutes=config.limits.watchdog_grace_minutes)

    state = str(pr_data.get("state") or "")
    if state.strip().lower() != "open":
        return WatchdogCandidateEvaluation(
            pr_number=pr_number,
            branch=branch,
            stuck=False,
            should_ensure_label=False,
            should_notify=False,
            reflag=False,
            reason=f"not_open:{state}",
        )

    head = pr_data.get("head") if isinstance(pr_data.get("head"), dict) else {}
    head_sha = str(pr_data.get("headRefOid") or head.get("sha") or "")
    labels = extract_label_names(pr_data)
    label_set = set(labels)

    if config.labels.ai_pr not in label_set or any(
        lbl in label_set for lbl in config.labels.active_or_terminal_loop_labels
    ):
        return WatchdogCandidateEvaluation(
            pr_number=pr_number,
            branch=branch,
            stuck=False,
            should_ensure_label=False,
            should_notify=False,
            reflag=False,
            reason="labels_not_stuck_signature",
            head_sha=head_sha,
            labels=labels,
        )

    verdict = latest_substantive_verdict(reviews, config.bots.reviewer_login)

    # Two stuck signatures share the same activity/grace gate:
    #   1. Latest bot verdict is CHANGES_REQUESTED (fix loop stalled), or
    #   2. NO substantive verdict at all — the first-review stranding case
    #      (W2 wait-timeout, fail_no_token, or job timeout leave the PR with no
    #      loop labels and no verdict, invisible to the old signature).
    # An APPROVED verdict without the ai-approved label is W4's territory (its
    # failure handler dismisses the approval), so it is not a stuck signature.
    if verdict is not None and verdict.state != "CHANGES_REQUESTED":
        return WatchdogCandidateEvaluation(
            pr_number=pr_number,
            branch=branch,
            stuck=False,
            should_ensure_label=False,
            should_notify=False,
            reflag=False,
            reason=f"latest_verdict:{verdict.state}",
            head_sha=head_sha,
            labels=labels,
            latest_verdict_state=verdict.state,
            latest_verdict_at=verdict.submitted_at,
            latest_verdict_id=verdict.review_id,
        )

    runs_active = _has_active_workflow_runs(workflow_runs, cutoff)
    checks_active = _has_active_check_runs(check_runs, cutoff)
    events_active = _has_active_label_events(issue_events, config.labels.loop_labels, cutoff)

    if runs_active or checks_active or events_active:
        return WatchdogCandidateEvaluation(
            pr_number=pr_number,
            branch=branch,
            stuck=False,
            should_ensure_label=False,
            should_notify=False,
            reflag=False,
            reason=(
                f"recent_activity:runs={runs_active},"
                f"checks={checks_active},label_events={events_active}"
            ),
            head_sha=head_sha,
            labels=labels,
            latest_verdict_state=verdict.state,
            latest_verdict_at=verdict.submitted_at,
            latest_verdict_id=verdict.review_id,
        )

    # Watchdog flag markers are posted by the workflow's `GITHUB_TOKEN`; count only
    # markers authored by that identity so a spoofed comment can never silence W6.
    flag_count = count_marker(comments, MARKER_WATCHDOG_FLAGGED, author_login=ORCHESTRATION_LOGIN)
    last_flag_ts = (
        latest_marker_timestamp(comments, MARKER_WATCHDOG_FLAGGED, author_login=ORCHESTRATION_LOGIN)
        or ""
    )

    reflag = False
    if flag_count > 0:
        last_flag_dt = parse_iso8601_utc(last_flag_ts)
        verdict_dt = parse_iso8601_utc(verdict.submitted_at if verdict else None)
        if last_flag_dt is None:
            # Unparseable/missing flag timestamp: never allow a corrupt prior flag
            # to permanently mute the watchdog — re-notify (fail-open to visibility).
            reflag = True
        elif verdict_dt is None:
            # No verdict timestamp to compare against (no-verdict signature):
            # notify once per flag; a fresh human-readable flag beats silence.
            reflag = False
        elif last_flag_dt < verdict_dt:
            reflag = True

    should_notify = (flag_count == 0) or reflag

    return WatchdogCandidateEvaluation(
        pr_number=pr_number,
        branch=branch,
        stuck=True,
        should_ensure_label=True,
        should_notify=should_notify,
        reflag=reflag,
        reason=(
            "stuck_no_verdict"
            if verdict is None
            else (
                "stuck_reflag"
                if reflag
                else ("stuck_new" if flag_count == 0 else "stuck_already_flagged")
            )
        ),
        head_sha=head_sha,
        labels=labels,
        latest_verdict_state=verdict.state if verdict else "",
        latest_verdict_at=verdict.submitted_at if verdict else "",
        latest_verdict_id=verdict.review_id if verdict else None,
        last_flag_at=last_flag_ts,
        flag_count=flag_count,
        recent_runs_summary=_format_recent_runs(workflow_runs),
    )


def run_watchdog_scan(
    client: GitHubClient,
    repo: str,
    config: Config,
    *,
    dry_run: bool = True,
    now: datetime | None = None,
    notify_callback: Any | None = None,
) -> WatchdogScanReport:
    """Scan open `ai-pr` PRs via `client`, apply flag-only actions if `not dry_run`.

    Raises `WatchdogAllFetchesFailedError` if `scanned > 0` and every candidate fetch failed.
    """
    current_time = (now or datetime.now(UTC)).astimezone(UTC)
    cutoff = current_time - timedelta(minutes=config.limits.watchdog_grace_minutes)
    cutoff_iso = cutoff.strftime("%Y-%m-%dT%H:%M:%SZ")

    open_prs = client.list_open_pull_requests(
        repo,
        label=config.labels.ai_pr,
        limit=config.limits.watchdog_max_prs,
    )

    candidates: list[WatchdogCandidateEvaluation] = []
    fetch_errors = 0
    mutation_errors = 0

    for item in open_prs:
        raw_number = item.get("number")
        try:
            pr_number = int(raw_number)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            fetch_errors += 1
            candidates.append(
                WatchdogCandidateEvaluation(
                    pr_number=-1,
                    branch="",
                    stuck=False,
                    should_ensure_label=False,
                    should_notify=False,
                    reflag=False,
                    reason="malformed_candidate",
                    fetch_error=f"non-integer PR number in listing: {raw_number!r}",
                )
            )
            continue
        head = item.get("head") if isinstance(item.get("head"), dict) else {}
        branch = str(item.get("headRefName") or head.get("ref") or "")

        try:
            pr_data = client.get_pull_request(repo, pr_number)
            pr_head = pr_data.get("head") if isinstance(pr_data.get("head"), dict) else {}
            head_sha = str(pr_data.get("headRefOid") or pr_head.get("sha") or "")
            if not branch:
                branch = str(pr_data.get("headRefName") or pr_head.get("ref") or "")

            state = str(pr_data.get("state") or "")
            labels = extract_label_names(pr_data)
            label_set = set(labels)

            # Cheap short-circuits before fetching reviews/runs/checks/events/comments.
            if state.strip().lower() != "open":
                candidates.append(
                    WatchdogCandidateEvaluation(
                        pr_number=pr_number,
                        branch=branch,
                        stuck=False,
                        should_ensure_label=False,
                        should_notify=False,
                        reflag=False,
                        reason=f"not_open:{state}",
                        head_sha=head_sha,
                        labels=labels,
                    )
                )
                continue

            if config.labels.ai_pr not in label_set or any(
                lbl in label_set for lbl in config.labels.active_or_terminal_loop_labels
            ):
                candidates.append(
                    WatchdogCandidateEvaluation(
                        pr_number=pr_number,
                        branch=branch,
                        stuck=False,
                        should_ensure_label=False,
                        should_notify=False,
                        reflag=False,
                        reason="labels_not_stuck_signature",
                        head_sha=head_sha,
                        labels=labels,
                    )
                )
                continue

            reviews = client.list_pr_reviews(repo, pr_number)
            verdict = latest_substantive_verdict(reviews, config.bots.reviewer_login)
            if verdict is not None and verdict.state != "CHANGES_REQUESTED":
                candidates.append(
                    WatchdogCandidateEvaluation(
                        pr_number=pr_number,
                        branch=branch,
                        stuck=False,
                        should_ensure_label=False,
                        should_notify=False,
                        reflag=False,
                        reason=f"latest_verdict:{verdict.state}",
                        head_sha=head_sha,
                        labels=labels,
                        latest_verdict_state=verdict.state,
                        latest_verdict_at=verdict.submitted_at,
                        latest_verdict_id=verdict.review_id,
                    )
                )
                continue

            workflow_runs = client.list_workflow_runs(repo, head_sha=head_sha, per_page=30)
            if not workflow_runs and branch:
                workflow_runs = client.list_workflow_runs(repo, branch=branch, per_page=30)

            check_runs = client.list_check_runs(repo, head_sha)
            issue_events = client.list_issue_events(repo, pr_number, per_page=50)
            comments = client.list_issue_comments(repo, pr_number)

            evaluation = evaluate_watchdog_candidate(
                pr_number=pr_number,
                branch=branch,
                pr_data=pr_data,
                reviews=reviews,
                workflow_runs=workflow_runs,
                check_runs=check_runs,
                issue_events=issue_events,
                comments=comments,
                config=config,
                now=current_time,
            )
            candidates.append(evaluation)

            if evaluation.stuck and not dry_run:
                if evaluation.should_ensure_label:
                    try:
                        client.add_labels(repo, pr_number, [config.labels.needs_human])
                    except GitHubAPIError as exc:
                        # Never swallow mutation failures: a flagged-but-unlabeled PR
                        # reported with exit 0 would silently lose the escalation.
                        mutation_errors += 1
                        candidates[-1] = replace(
                            evaluation,
                            fetch_error=f"needs-human label mutation failed: {exc}",
                        )
                if evaluation.should_notify:
                    comment_body = format_watchdog_comment(evaluation, config, cutoff_iso)
                    try:
                        client.post_issue_comment(repo, pr_number, comment_body)
                    except GitHubAPIError as exc:
                        mutation_errors += 1
                        candidates[-1] = replace(
                            evaluation,
                            fetch_error=f"watchdog flag comment failed: {exc}",
                        )
                    if notify_callback is not None:
                        with contextlib.suppress(Exception):
                            notify_callback(
                                pr_number,
                                f"PR #{pr_number}: review-loop watchdog flagged a silent dead-end. "
                                f"Latest bot verdict "
                                f"({evaluation.latest_verdict_state or 'none'} @ "
                                f"{evaluation.latest_verdict_at or 'unknown'}); no loop labels; "
                                f"no workflow activity for {config.limits.watchdog_grace_minutes} "
                                "min. Flag-only — human takeover required.",
                            )
        except GitHubAPIError as exc:
            fetch_errors += 1
            candidates.append(
                WatchdogCandidateEvaluation(
                    pr_number=pr_number,
                    branch=branch,
                    stuck=False,
                    should_ensure_label=False,
                    should_notify=False,
                    reflag=False,
                    reason="fetch_error",
                    fetch_error=str(exc),
                )
            )

    scanned = len(open_prs)
    if scanned > 0 and fetch_errors == scanned:
        raise WatchdogAllFetchesFailedError(
            f"Every candidate PR fetch failed ({fetch_errors}/{scanned}) — "
            "no stuck signature could be verified this tick"
        )
    if mutation_errors > 0:
        # Fail loudly: at least one stuck PR could not be labeled/notified, so a
        # clean exit would hide a lost escalation from the operator.
        raise WatchdogAllFetchesFailedError(
            f"{mutation_errors} watchdog mutation(s) failed (label/flag comment) — "
            "escalations may have been lost; failing the run for visibility"
        )

    return WatchdogScanReport(
        cutoff_iso=cutoff_iso,
        grace_minutes=config.limits.watchdog_grace_minutes,
        scanned=scanned,
        fetch_errors=fetch_errors,
        mutation_errors=mutation_errors,
        dry_run=dry_run,
        candidates=tuple(candidates),
    )
