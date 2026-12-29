"""W6 flag-only idempotent watchdog evaluator for silently dead-ended review loops."""

from __future__ import annotations

import contextlib
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any

from recursion_foundry_ci.checks import evaluate_checks
from recursion_foundry_ci.config import Config
from recursion_foundry_ci.github import GitHubAPIError, GitHubClient
from recursion_foundry_ci.markers import (
    MARKER_MIRROR_NEEDS_HUMAN,
    MARKER_MIRROR_REQUEUED,
    MARKER_TEST_FIX_ATTEMPT,
    MARKER_WATCHDOG_FLAGGED,
    ORCHESTRATION_LOGIN,
    count_marker,
    latest_marker_timestamp,
)
from recursion_foundry_ci.mirroring import mirror_tracker_outcome, resolve_tracker_state_config
from recursion_foundry_ci.preflight import (
    extract_label_names,
    extract_linked_issue_id,
    is_pr_admitted,
)
from recursion_foundry_ci.recovery import LINEAR_ISSUE_ID_RE
from recursion_foundry_ci.reviews import (
    ReviewVerdict,
    approves_commit,
    finished_reviews,
    latest_finished_review_at,
    latest_substantive_verdict,
    parse_iso8601_utc,
    validate_approval_freshness,
)
from recursion_foundry_ci.tracker import (
    READY_ISSUES_DEFAULT_LIMIT,
    IssueTrackerClient,
    TrackerAPIError,
)

STUCK_NO_VERDICT = "stuck_no_verdict"
# Reported as stuck_new / stuck_reflag / stuck_already_flagged.
STUCK_CHANGES_REQUESTED = "stuck_changes_requested"
STUCK_OUTDATED_APPROVAL = "stuck_outdated_approval"
STUCK_APPROVAL_NOT_LABELLED = "stuck_approval_not_labelled"
STUCK_UNBACKED_APPROVED_LABEL = "stuck_unbacked_approved_label"

# Coupled to the W4 caller's filename: under another name W4 counts as not
# installed, so an approved PR without `ai-approved` is not flagged.
W4_WORKFLOW_FILE = "pr-approved.yml"
# Likewise for W3: under another name, a PR with requested changes and a leftover
# `ai-review-pending` counts as waiting for its author.
W3_WORKFLOW_FILE = "address-feedback.yml"
# If neither this nor W3 is found under its filename, nothing pushes fixes, so every PR
# waits for its author, except the worker's own.
W5_WORKFLOW_FILE = "ci-review-gate.yml"

# Starts the line that only approval-problem flag comments contain.
PROBLEM_LINE_PREFIX = "- Problem: "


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
    # Linked tracker issue parsed from the PR head branch (`REC-42` /
    # `PROJ-42` for a Linear/Jira-backed repo); None when the branch does not
    # match `<branch_prefix><ID>`. Populated for candidates evaluated through
    # the full evaluation path so the mutation phase and the step summary can
    # surface the mirror target without re-parsing.
    linked_issue_id: str | None = None
    # Populated only when a tracker mirror was attempted and failed
    # (fail-loud: the scan run exits non-zero via `mutation_errors`).
    tracker_mirror_error: str | None = None
    # REC-88: True when the candidate's head cannot be merged into its base
    # (REST `mergeable: false` / `mergeable_state: "dirty"`, or the GraphQL
    # `CONFLICTING`/`DIRTY` enums). Surfaced in the flag comment so the
    # escalation points at the merge conflict itself instead of a suspected
    # webhook/event-delivery outage.
    mergeable_conflicting: bool = False
    # What is wrong with the approval, for the flag comment and notification;
    # "" for the CHANGES_REQUESTED and no-verdict signatures.
    approval_problem: str = ""
    # W3 and W5 do not push to this PR, so its author needs to know how to go on.
    review_only: bool = False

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
            "linked_issue_id": self.linked_issue_id,
            "tracker_mirror_error": self.tracker_mirror_error,
            "mergeable_conflicting": self.mergeable_conflicting,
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
    # Populated only when the REC-41 orphan sweep ran (Linear/Jira backend);
    # None keeps the GitHub-backend report shape byte-identical.
    orphan_sweep: OrphanSweepReport | None = None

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
            "orphan_sweep": self.orphan_sweep.to_dict() if self.orphan_sweep else None,
        }


def _is_after_cutoff(ts_str: str | None, cutoff: datetime) -> bool:
    dt = parse_iso8601_utc(ts_str)
    return dt is not None and dt > cutoff


# An unfinished run or check counts as activity for this long. A job waits at most 24 hours
# for a self-hosted runner, so an older one most likely waits for a person's approval or for
# an app that never answers.
UNFINISHED_LIMIT = timedelta(hours=24)


def _has_active_workflow_runs(
    runs: Sequence[dict[str, Any]], cutoff: datetime, unfinished_cutoff: datetime
) -> bool:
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
        updated = run.get("updated_at") or run.get("created_at")
        if status in active_statuses and (
            not updated or _is_after_cutoff(updated, unfinished_cutoff)
        ):
            return True
        if status == "completed" and _is_after_cutoff(run.get("updated_at"), cutoff):
            return True
    return False


def _has_active_check_runs(
    check_runs: Sequence[dict[str, Any]], cutoff: datetime, unfinished_cutoff: datetime
) -> bool:
    """Check-run recency on head is the proxy for W5 (`workflow_run`) activity."""
    for run in check_runs:
        status = str(run.get("status") or "").lower()
        if status != "completed":
            started = run.get("started_at")
            if not started or _is_after_cutoff(started, unfinished_cutoff):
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
    tracked = {name.lower() for name in loop_labels}
    for event in events:
        kind = str(event.get("event") or "").lower()
        if kind not in {"labeled", "unlabeled"}:
            continue
        label_obj = event.get("label")
        label_name = label_obj.get("name") if isinstance(label_obj, dict) else ""
        if str(label_name or "").lower() not in tracked:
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


def _pr_merge_conflict(pr_data: dict[str, Any]) -> bool:
    """True when the PR head cannot be merged into its base branch (REC-88).

    Accepts both payload shapes the scan path produces: the REST pull-request
    object (`mergeable: bool | null`, `mergeable_state: "dirty" | ...`) and
    the GraphQL object (`mergeable: "MERGEABLE" | "CONFLICTING" | "UNKNOWN"`,
    `mergeableState: "DIRTY" | ...`). Unresolved states (`null`/`UNKNOWN`) are
    NOT conflicts — detection never escalates on unknown data (W2's guard
    fails closed the same way; the wording here only sharpens the comment).
    """
    mergeable = pr_data.get("mergeable")
    if mergeable is False:
        return True
    if isinstance(mergeable, str) and mergeable.strip().lower() == "conflicting":
        return True
    state = (
        str(pr_data.get("mergeableState") or pr_data.get("mergeable_state") or "").strip().lower()
    )
    return state in {"dirty", "conflicting"}


def _approval_problem(
    signature: str, verdict: ReviewVerdict | None, head_sha: str, config: Config
) -> str:
    """One sentence on what is wrong with the approval, or "" for the other signatures."""
    approved = config.labels.approved
    if signature == STUCK_OUTDATED_APPROVAL:
        commit = (verdict.commit_id if verdict else "") or "unknown"
        return (
            f"The approval is outdated: it is for commit `{commit}`, "
            f"but the current head is `{head_sha}`."
        )
    if signature == STUCK_APPROVAL_NOT_LABELLED:
        return (
            f"The current head is approved, but `{approved}` is missing: "
            "the approval gate (W4) did not run or finish, or the label was removed."
        )
    if signature == STUCK_UNBACKED_APPROVED_LABEL:
        return (
            f"The PR is labelled `{approved}` at head `{head_sha}`, but the latest live bot verdict is "
            f"{verdict.state if verdict else 'missing or dismissed'}, "
            "so no approval backs the label."
        )
    return ""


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
    conflict_line = (
        f"- Mergeable state: **CONFLICTING with the base branch** — the loop likely "
        f"stalled because this PR cannot be merged; resolving the conflict requires a "
        f"human (merge/rebase the base branch into the PR branch, remove "
        f"`{config.labels.needs_human}`, then re-add the trigger label).\n"
        if evaluation.mergeable_conflicting
        else ""
    )
    # W2's preflight rejects a PR that still carries either blocking label.
    # It also blocks on a linked issue carrying needs-human, which W6 mirrors there.
    blocking = f"`{config.labels.needs_human}` (from the linked issue too, if set there)"
    if config.labels.approved in evaluation.labels:
        blocking += f" and `{config.labels.approved}`"
    leftover = [
        f"`{lbl}`"
        for lbl in (config.labels.review_requested, config.labels.review_pending)
        if lbl in evaluation.labels
    ]
    problem_lines = ""
    if evaluation.approval_problem:
        problem_lines += f"{PROBLEM_LINE_PREFIX}{evaluation.approval_problem}\n"
    if leftover:
        problem_lines += f"- Still labelled {' and '.join(leftover)}, but no active review run was found on this head.\n"
    if problem_lines or evaluation.review_only:
        problem_lines += (
            f"- To restart the review: remove {blocking}, "
            f"then add `{config.labels.review_requested}` (remove it first if already present).\n"
        )
    if evaluation.review_only:
        problem_lines += (
            "- The required checks must have run on this head first. If none started, start CI.\n"
        )
    return (
        f"{MARKER_WATCHDOG_FLAGGED}\n"
        "Watchdog (W6): this review loop looks dead-ended. This is a flag-only escalation — "
        "no automated recovery was attempted.\n\n"
        f"{problem_lines}"
        f"- Latest `{config.bots.reviewer_login}` review: {evaluation.latest_verdict_state} "
        f"(submitted {evaluation.latest_verdict_at or 'unknown'}, "
        f"review id {evaluation.latest_verdict_id or 'unknown'})\n"
        f"- Current labels: [{labels_display}]\n"
        f"{conflict_line}"
        f"- Head: `{evaluation.head_sha}`\n"
        f"- Grace window: no loop-label change, workflow run, or check-run activity in the last "
        f"{config.limits.watchdog_grace_minutes} minutes (cutoff {cutoff_iso}).\n\n"
        f"Recent workflow runs on this head:\n{runs_block}\n\n"
        "Recovery is owned by W2/W3/W4/W5 or a human; this flag never re-adds loop labels or "
        "re-requests review."
    )


def _has_skip_label(labels: Sequence[str], config: Config) -> bool:
    return any(lbl in labels for lbl in config.labels.watchdog_skip_labels)


def _stuck_signature(
    verdict: ReviewVerdict | None,
    labels: Sequence[str],
    head_sha: str,
    config: Config,
    *,
    w4_installed: bool,
) -> str:
    """Which stuck signature the latest verdict and `approved` label match, or "" if healthy.

    A match is only stuck once the PR has also been inactive for the grace window.
    """
    has_approved_label = config.labels.approved in labels
    if verdict is not None and verdict.state == "APPROVED":
        if not validate_approval_freshness(head_sha, verdict.commit_id):
            return STUCK_OUTDATED_APPROVAL
        # Without W4 nothing applies the label, so the approval alone is healthy.
        return "" if has_approved_label or not w4_installed else STUCK_APPROVAL_NOT_LABELLED
    if has_approved_label:
        return STUCK_UNBACKED_APPROVED_LABEL
    if verdict is None:
        return STUCK_NO_VERDICT
    return STUCK_CHANGES_REQUESTED if verdict.state == "CHANGES_REQUESTED" else ""


def _review_started_after(
    events: Sequence[dict[str, Any]], since: datetime, config: Config
) -> bool:
    """True when a review was requested or started after `since`."""
    labels = (config.labels.review_requested, config.labels.review_pending)
    added = [e for e in events if str(e.get("event") or "").lower() == "labeled"]
    return _has_active_label_events(added, labels, since)


def _may_rest_without_w3(
    signature: str,
    labels: Sequence[str],
    reviews: Sequence[dict[str, Any]],
    head_sha: str,
    config: Config,
) -> bool:
    """True when `review_pending` may just be left over from a finished review.

    W2 leaves the label on after requesting changes and W3 removes it. Without W3
    nothing does, and the PR waits for its author or for whoever dismissed the review.
    A push ends that wait, because the new commit needs a review.
    """
    return (
        signature in (STUCK_NO_VERDICT, STUCK_CHANGES_REQUESTED)
        and config.labels.review_pending in labels
        and config.labels.review_requested not in labels
        and any(
            validate_approval_freshness(head_sha, str(review.get("commit_id") or ""))
            for review in finished_reviews(reviews, config.bots.reviewer_login)
        )
    )


def _rests_after_review(
    reviews: Sequence[dict[str, Any]], events: Sequence[dict[str, Any]], config: Config
) -> bool:
    """True when the bot finished a review and no newer one was requested or started."""
    finished_at = latest_finished_review_at(reviews, config.bots.reviewer_login)
    return finished_at is not None and not _review_started_after(events, finished_at, config)


def awaits_fix_for_head(
    reviews: Sequence[dict[str, Any]],
    head_sha: str,
    config: Config,
    get_issue_events: Callable[[], Sequence[dict[str, Any]]],
) -> bool:
    """True when the bot's last word is "changes requested" on `head_sha`.

    False once a newer review was requested or started, or if a later review was
    dismissed (W4 failed). W5 uses this too, so that re-running CI on a review-only
    PR does not start another review of the same commit.
    """
    verdict = latest_substantive_verdict(reviews, config.bots.reviewer_login)
    return (
        verdict is not None
        and verdict.state == "CHANGES_REQUESTED"
        and validate_approval_freshness(head_sha, verdict.commit_id)
        and parse_iso8601_utc(verdict.submitted_at)
        == latest_finished_review_at(reviews, config.bots.reviewer_login)
        and _rests_after_review(reviews, get_issue_events(), config)
    )


def approval_holds_for_head(
    reviews: Sequence[dict[str, Any]],
    head_sha: str,
    config: Config,
    get_issue_events: Callable[[], Sequence[dict[str, Any]]],
) -> bool:
    """True when the bot's last word approves `head_sha`, and needs no repeating.

    False once `approved` was removed after that, for example by W5 because of a commit that
    has been reset since. Only another approval makes W4 add the label again. Without W4,
    nobody adds or removes it, so the approval holds.
    """
    verdict = latest_substantive_verdict(reviews, config.bots.reviewer_login)
    approved_at = parse_iso8601_utc(verdict.submitted_at) if verdict else None
    if approved_at is None or not approves_commit(reviews, config.bots.reviewer_login, head_sha):
        return False
    removed = [e for e in get_issue_events() if str(e.get("event") or "").lower() == "unlabeled"]
    return not _has_active_label_events(removed, (config.labels.approved,), approved_at)


def _waits_for_author(
    *,
    pr_data: dict[str, Any],
    signature: str,
    reviews: Sequence[dict[str, Any]],
    labels: Sequence[str],
    head_sha: str,
    config: Config,
    repo: str,
    get_issue_events: Callable[[], Sequence[dict[str, Any]]],
    get_check_runs: Callable[[], Sequence[dict[str, Any]]],
    get_workflow_runs: Callable[[], Sequence[dict[str, Any]]],
    fixers_installed: Callable[[], bool] = lambda: True,
) -> bool:
    """True when W3 and W5 do not push to this PR and its author has work to do.

    That is after the bot requested changes on the current head, or while CI fails or
    cannot run because of a merge conflict. The getters are only called when needed.
    """
    return (
        config.labels.approved not in labels
        and _author_has_work(
            pr_data,
            signature,
            reviews,
            head_sha,
            config,
            get_issue_events,
            get_check_runs,
            get_workflow_runs,
        )
        and not (
            is_pr_admitted(pr_data, config, repo).fixes_allowed
            # The worker bot does nothing by itself, so its PR never waits for it.
            and (_is_worker_pr(pr_data, config) or fixers_installed())
        )
    )


def _is_worker_pr(pr_data: dict[str, Any], config: Config) -> bool:
    author = str((pr_data.get("user") or {}).get("login") or "")
    return author.lower() == config.bots.worker_login.lower()


def _author_has_work(
    pr_data: dict[str, Any],
    signature: str,
    reviews: Sequence[dict[str, Any]],
    head_sha: str,
    config: Config,
    get_issue_events: Callable[[], Sequence[dict[str, Any]]],
    get_check_runs: Callable[[], Sequence[dict[str, Any]]],
    get_workflow_runs: Callable[[], Sequence[dict[str, Any]]],
) -> bool:
    if awaits_fix_for_head(reviews, head_sha, config, get_issue_events):
        return True
    if signature not in (STUCK_NO_VERDICT, STUCK_CHANGES_REQUESTED, STUCK_OUTDATED_APPROVAL):
        return False
    checks = evaluate_checks(
        get_check_runs(),
        config.checks.required,
        config.checks.green_conclusions,
        get_workflow_runs,
    )
    if checks.any_failed or checks.all_green:
        return checks.any_failed
    # GitHub reports null while it recomputes mergeability, which this fetch triggered.
    # Judge the PR on the next scan instead of flagging a possible conflict.
    unknown = pr_data.get("mergeable") in (None, "UNKNOWN")
    return unknown or _pr_merge_conflict(pr_data)


def _not_scannable_reason(pr_data: dict[str, Any], config: Config, repo: str) -> str:
    """Why W6 must ignore this open PR, or "" when it may be stuck."""
    admission = is_pr_admitted(pr_data, config, repo)
    if not admission.admitted:
        return f"not_admitted:{admission.reason}"
    if _has_skip_label(extract_label_names(pr_data, config.labels), config):
        return "labels_not_stuck_signature"
    return ""


def evaluate_watchdog_candidate(
    *,
    repo: str,
    pr_number: int,
    branch: str,
    pr_data: dict[str, Any],
    reviews: Sequence[dict[str, Any]],
    workflow_runs: Sequence[dict[str, Any]],
    check_runs: Sequence[dict[str, Any]],
    issue_events: Sequence[dict[str, Any]],
    comments: Sequence[dict[str, Any]],
    config: Config,
    w4_installed: bool = True,
    w3_installed: bool = True,
    now: datetime | None = None,
) -> WatchdogCandidateEvaluation:
    """Pure W6 evaluation for a single candidate PR."""
    current_time = (now or datetime.now(UTC)).astimezone(UTC)
    cutoff = current_time - timedelta(minutes=config.limits.watchdog_grace_minutes)

    # Linked tracker issue (REC-41 mirror target) parsed from the head branch.
    # Linear and Jira backends: the mirror supports both. The GitHub backend
    # stays gated out so its candidate report shape remains byte-identical
    # to pre-REC-41.
    # Pure derivation: no API call, no failure path (unknown backend raises in
    # extract_linked_issue_id, which is a config invariant checked elsewhere).
    linked_issue_id = (
        extract_linked_issue_id(
            branch,
            config.repo.branch_prefix,
            tracker_backend=config.tracker.backend,
            linear_team_key=config.linear.team_key,
            jira_project_key=config.jira.project_key,
        )
        if config.tracker.backend in ("linear", "jira")
        else None
    )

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
            linked_issue_id=linked_issue_id,
        )

    head = pr_data.get("head") if isinstance(pr_data.get("head"), dict) else {}
    head_sha = str(pr_data.get("headRefOid") or head.get("sha") or "")
    labels = extract_label_names(pr_data, config.labels)
    # REC-88: pure payload derivation (no API call, no failure path) — only
    # the flag comment wording depends on it.
    mergeable_conflicting = _pr_merge_conflict(pr_data)

    skip_reason = _not_scannable_reason(pr_data, config, repo)
    if skip_reason:
        return WatchdogCandidateEvaluation(
            pr_number=pr_number,
            branch=branch,
            stuck=False,
            should_ensure_label=False,
            should_notify=False,
            reflag=False,
            reason=skip_reason,
            head_sha=head_sha,
            labels=labels,
            linked_issue_id=linked_issue_id,
        )

    verdict = latest_substantive_verdict(reviews, config.bots.reviewer_login)

    # All stuck signatures share the same activity/grace gate:
    #   1. Latest bot verdict is CHANGES_REQUESTED (fix loop stalled).
    #   2. No live verdict (W2 wait-timeout, fail_no_token, or job timeout).
    #   3. The approval is for an older commit (W5 never re-requested review).
    #   4. W4 is installed and the head is approved but not labelled (W4 never
    #      ran or didn't finish, or the label was removed).
    #   5. `ai-approved` is present but the latest verdict is not an approval.
    signature = _stuck_signature(verdict, labels, head_sha, config, w4_installed=w4_installed)
    if (
        not w3_installed
        and _may_rest_without_w3(signature, labels, reviews, head_sha, config)
        and _rests_after_review(reviews, issue_events, config)
    ):
        return WatchdogCandidateEvaluation(
            pr_number=pr_number,
            branch=branch,
            stuck=False,
            should_ensure_label=False,
            should_notify=False,
            reflag=False,
            reason="waiting_without_w3",
            head_sha=head_sha,
            labels=labels,
            linked_issue_id=linked_issue_id,
        )
    if _waits_for_author(
        pr_data=pr_data,
        signature=signature,
        reviews=reviews,
        labels=labels,
        head_sha=head_sha,
        config=config,
        repo=repo,
        get_issue_events=lambda: issue_events,
        get_check_runs=lambda: check_runs,
        get_workflow_runs=lambda: workflow_runs,
    ):
        return WatchdogCandidateEvaluation(
            pr_number=pr_number,
            branch=branch,
            stuck=False,
            should_ensure_label=False,
            should_notify=False,
            reflag=False,
            reason="waiting_for_author",
            head_sha=head_sha,
            labels=labels,
            linked_issue_id=linked_issue_id,
        )
    if verdict is not None and not signature:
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
            linked_issue_id=linked_issue_id,
        )

    unfinished_cutoff = min(cutoff, current_time - UNFINISHED_LIMIT)
    runs_active = _has_active_workflow_runs(workflow_runs, cutoff, unfinished_cutoff)
    checks_active = _has_active_check_runs(check_runs, cutoff, unfinished_cutoff)
    events_active = _has_active_label_events(issue_events, config.labels.loop_labels, cutoff)

    # W4 only starts once the approval is submitted, so give it the grace window too.
    approval_active = (
        verdict is not None
        and verdict.state == "APPROVED"
        and _is_after_cutoff(verdict.submitted_at, cutoff)
    )

    # A push or dismissal leaves no trace in the other signals until CI registers.
    problem = _approval_problem(signature, verdict, head_sha, config)
    update_active = bool(problem) and _is_after_cutoff(
        pr_data.get("updatedAt") or pr_data.get("updated_at"), cutoff
    )

    # W5 may have waited for its previous run to end, so CI can be over for a while when
    # it starts a fix.
    fix_active = _is_after_cutoff(
        latest_marker_timestamp(
            comments, MARKER_TEST_FIX_ATTEMPT, author_login=ORCHESTRATION_LOGIN
        ),
        cutoff,
    )

    if (
        runs_active
        or checks_active
        or events_active
        or approval_active
        or update_active
        or fix_active
    ):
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
                f"{',approval=True' if approval_active else ''}"
                f"{',pr_updated=True' if update_active else ''}"
                f"{',ci_fix=True' if fix_active else ''}"
            ),
            head_sha=head_sha,
            labels=labels,
            latest_verdict_state=verdict.state if verdict else "",
            latest_verdict_at=verdict.submitted_at if verdict else "",
            latest_verdict_id=verdict.review_id if verdict else None,
            linked_issue_id=linked_issue_id,
        )

    # Watchdog flag markers are posted by the workflow's `GITHUB_TOKEN`; count only
    # markers authored by that identity so a spoofed comment can never silence W6.
    if not problem:
        # An earlier approval flag does not explain a stalled fix or a missing verdict.
        comments = [c for c in comments if PROBLEM_LINE_PREFIX not in str(c.get("body") or "")]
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
        elif _review_started_after(issue_events, last_flag_dt, config):
            # Someone restarted the review and it died again without a verdict.
            reflag = True
        elif verdict_dt is None:
            # No verdict timestamp to compare against (no-verdict signature):
            # notify once per flag; a fresh human-readable flag beats silence.
            reflag = False
        elif last_flag_dt < verdict_dt:
            reflag = True

    # An older flag for another reason (or head) does not explain this problem.
    if problem and flag_count > 0:
        same_problem = [c for c in comments if problem in str(c.get("body") or "")]
        if not count_marker(
            same_problem, MARKER_WATCHDOG_FLAGGED, author_login=ORCHESTRATION_LOGIN
        ):
            reflag = True

    should_notify = (flag_count == 0) or reflag

    reason = signature
    if signature == STUCK_CHANGES_REQUESTED:
        reason = (
            "stuck_reflag"
            if reflag
            else ("stuck_new" if flag_count == 0 else "stuck_already_flagged")
        )

    return WatchdogCandidateEvaluation(
        pr_number=pr_number,
        branch=branch,
        stuck=True,
        should_ensure_label=True,
        should_notify=should_notify,
        reflag=reflag,
        reason=reason,
        head_sha=head_sha,
        labels=labels,
        latest_verdict_state=verdict.state if verdict else "",
        latest_verdict_at=verdict.submitted_at if verdict else "",
        latest_verdict_id=verdict.review_id if verdict else None,
        last_flag_at=last_flag_ts,
        flag_count=flag_count,
        recent_runs_summary=_format_recent_runs(workflow_runs),
        linked_issue_id=linked_issue_id,
        mergeable_conflicting=mergeable_conflicting,
        approval_problem=problem,
        review_only=not is_pr_admitted(pr_data, config, repo).fixes_allowed,
    )


def run_watchdog_scan(
    client: GitHubClient,
    repo: str,
    config: Config,
    *,
    dry_run: bool = True,
    now: datetime | None = None,
    notify_callback: Any | None = None,
    tracker_client: IssueTrackerClient | None = None,
) -> WatchdogScanReport:
    """Scan open admitted PRs via `client`, apply flag-only actions if `not dry_run`.

    At most `limits.watchdog_max_prs` PRs are inspected, oldest first. PRs that are
    not admitted, need a human, have a bot approval of the current head and the `approved`
    label (not needed without W4), or wait for their author do not count.

    When `tracker_client` is provided (Linear or Jira backend), each stuck candidate's
    needs-human outcome is mirrored to the linked tracker issue after the
    GitHub-side escalation; tracker failures count as `mutation_errors`
    (fail-loud, same contract as GitHub mutations).

    Raises `WatchdogAllFetchesFailedError` if `scanned > 0` and every candidate fetch failed.
    """
    current_time = (now or datetime.now(UTC)).astimezone(UTC)
    cutoff = current_time - timedelta(minutes=config.limits.watchdog_grace_minutes)
    cutoff_iso = cutoff.strftime("%Y-%m-%dT%H:%M:%SZ")

    # Server-side filtering is only possible when the label is the sole way in.
    listing = client.list_open_pull_requests(
        repo,
        label=config.labels.ai_pr if config.pr_admission.mode == "label" else None,
    )

    candidates: list[WatchdogCandidateEvaluation] = []
    fetch_errors = 0
    mutation_errors = 0
    pending: list[int] = []
    installed: dict[str, bool | GitHubAPIError] = {}

    def is_installed(workflow_file: str) -> bool:
        """Look a workflow up at most once per scan; a failure fails every PR that needs it."""
        if workflow_file not in installed:
            try:
                installed[workflow_file] = client.is_workflow_active(repo, workflow_file)
            except GitHubAPIError as exc:
                installed[workflow_file] = exc
        state = installed[workflow_file]
        if isinstance(state, GitHubAPIError):
            raise state
        return state

    def fixers_installed() -> bool:
        return is_installed(W3_WORKFLOW_FILE) or is_installed(W5_WORKFLOW_FILE)

    for item in listing:
        raw_number = item.get("number") if isinstance(item, dict) else None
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
        if _has_skip_label(extract_label_names(item, config.labels), config):
            continue
        if is_pr_admitted(item, config, repo, check_fork="head" in item).admitted:
            pending.append(pr_number)

    # Only PRs that still qualify after the full fetch and verdict check (or fail to
    # fetch) use up `watchdog_max_prs`; otherwise old PRs that never leave the list,
    # such as labelled forks or PRs awaiting merge, would permanently starve newer stuck ones.
    inspected = 0
    for pr_number in sorted(pending):
        if inspected >= config.limits.watchdog_max_prs:
            break
        inspected += 1
        branch = ""

        try:
            pr_data = client.get_pull_request(repo, pr_number)
            pr_head = pr_data.get("head") if isinstance(pr_data.get("head"), dict) else {}
            head_sha = str(pr_data.get("headRefOid") or pr_head.get("sha") or "")
            branch = str(pr_data.get("headRefName") or pr_head.get("ref") or "")

            state = str(pr_data.get("state") or "")
            labels = extract_label_names(pr_data, config.labels)

            # Cheap short-circuits before fetching reviews/runs/checks/events/comments.
            if state.strip().lower() != "open":
                inspected -= 1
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

            skip_reason = _not_scannable_reason(pr_data, config, repo)
            if skip_reason:
                inspected -= 1
                candidates.append(
                    WatchdogCandidateEvaluation(
                        pr_number=pr_number,
                        branch=branch,
                        stuck=False,
                        should_ensure_label=False,
                        should_notify=False,
                        reflag=False,
                        reason=skip_reason,
                        head_sha=head_sha,
                        labels=labels,
                    )
                )
                continue

            reviews = client.list_pr_reviews(repo, pr_number)
            verdict = latest_substantive_verdict(reviews, config.bots.reviewer_login)
            signature = _stuck_signature(verdict, labels, head_sha, config, w4_installed=True)
            issue_events: list[dict[str, Any]] | None = None
            check_runs: list[dict[str, Any]] | None = None
            sha_workflow_runs: list[dict[str, Any]] | None = None

            # Bound to this iteration and called before the next one starts.
            def load_issue_events(number: int = pr_number) -> list[dict[str, Any]]:
                nonlocal issue_events
                if issue_events is None:
                    issue_events = client.list_issue_events(repo, number, per_page=50)
                return issue_events

            def load_check_runs(sha: str = head_sha) -> list[dict[str, Any]]:
                nonlocal check_runs
                if check_runs is None:
                    check_runs = client.list_check_runs(repo, sha)
                return check_runs

            def load_workflow_runs(sha: str = head_sha) -> list[dict[str, Any]]:
                nonlocal sha_workflow_runs
                if sha_workflow_runs is None:
                    sha_workflow_runs = client.list_workflow_runs(repo, head_sha=sha, per_page=100)
                return sha_workflow_runs

            w3_installed = not _may_rest_without_w3(
                signature, labels, reviews, head_sha, config
            ) or is_installed(W3_WORKFLOW_FILE)
            waiting = ""
            if not w3_installed and _rests_after_review(reviews, load_issue_events(), config):
                waiting = "waiting_without_w3"
            elif _waits_for_author(
                pr_data=pr_data,
                signature=signature,
                reviews=reviews,
                labels=labels,
                head_sha=head_sha,
                config=config,
                repo=repo,
                get_issue_events=load_issue_events,
                get_check_runs=load_check_runs,
                get_workflow_runs=load_workflow_runs,
                fixers_installed=fixers_installed,
            ):
                waiting = "waiting_for_author"
            if waiting:
                inspected -= 1
                candidates.append(
                    WatchdogCandidateEvaluation(
                        pr_number=pr_number,
                        branch=branch,
                        stuck=False,
                        should_ensure_label=False,
                        should_notify=False,
                        reflag=False,
                        reason=waiting,
                        head_sha=head_sha,
                        labels=labels,
                    )
                )
                continue
            w4_installed = signature != STUCK_APPROVAL_NOT_LABELLED or is_installed(
                W4_WORKFLOW_FILE
            )
            if verdict is not None and (not signature or not w4_installed):
                inspected -= 1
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

            workflow_runs = load_workflow_runs()
            if not workflow_runs and branch:
                workflow_runs = client.list_workflow_runs(repo, branch=branch, per_page=30)

            comments = client.list_issue_comments(repo, pr_number)

            evaluation = evaluate_watchdog_candidate(
                repo=repo,
                pr_number=pr_number,
                branch=branch,
                pr_data=pr_data,
                reviews=reviews,
                workflow_runs=workflow_runs,
                check_runs=load_check_runs(),
                issue_events=load_issue_events(),
                comments=comments,
                config=config,
                w4_installed=w4_installed,
                w3_installed=w3_installed,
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
                    if not evaluation.review_only:
                        # Only changes the wording, so a failed lookup must not stop the flag.
                        with contextlib.suppress(GitHubAPIError):
                            evaluation = replace(evaluation, review_only=not fixers_installed())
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
                        conflict_note = (
                            " PR conflicts with the base branch."
                            if evaluation.mergeable_conflicting
                            else ""
                        )
                        problem_note = (
                            f" {evaluation.approval_problem}" if evaluation.approval_problem else ""
                        )
                        present = [
                            lbl
                            for lbl in (
                                config.labels.approved,
                                config.labels.review_requested,
                                config.labels.review_pending,
                            )
                            if lbl in evaluation.labels
                        ]
                        label_note = "no loop labels"
                        if present:
                            label_note += f" except {', '.join(present)}"
                        with contextlib.suppress(Exception):
                            notify_callback(
                                pr_number,
                                f"PR #{pr_number}: review-loop watchdog flagged a silent dead-end."
                                f"{conflict_note}{problem_note} Latest bot verdict "
                                f"({evaluation.latest_verdict_state or 'none'} @ "
                                f"{evaluation.latest_verdict_at or 'unknown'}); {label_note}; "
                                f"no workflow activity for {config.limits.watchdog_grace_minutes} "
                                "min. Flag-only — human takeover required.",
                            )
                # REC-41 tracker mirror: propagate the needs-human escalation
                # to the linked tracker issue AFTER the GitHub-side escalation
                # (GitHub stays the primary state machine; the mirror is an
                # additional visibility channel). Runs on every stuck
                # candidate, not just fresh flags: the label add is idempotent
                # and the PR-link comment is marker-gated, so re-runs converge
                # instead of duplicating.
                if tracker_client is not None and evaluation.linked_issue_id:
                    mirror_reason = (
                        "Watchdog (W6) flagged the review loop for this PR as "
                        "silently dead-ended: PR conflicts with the base branch "
                        "(no verdict progress or workflow activity inside the grace window)."
                        if evaluation.mergeable_conflicting
                        else "Watchdog (W6) flagged the review loop for this PR as "
                        "silently dead-ended (no verdict progress or workflow "
                        "activity inside the grace window)."
                    )
                    try:
                        mirror_tracker_outcome(
                            tracker_client,
                            config,
                            issue_id=evaluation.linked_issue_id,
                            outcome="needs-human",
                            pr_number=pr_number,
                            pr_url=f"https://github.com/{repo}/pull/{pr_number}",
                            reason=mirror_reason,
                        )
                    except TrackerAPIError as exc:
                        # Fail-loud, same contract as the GitHub mutations: a
                        # lost escalation must not exit 0 silently.
                        mutation_errors += 1
                        candidates[-1] = replace(
                            candidates[-1],
                            tracker_mirror_error=str(exc),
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

    scanned = len(candidates)
    if scanned > 0 and fetch_errors == scanned:
        raise WatchdogAllFetchesFailedError(
            f"Every candidate PR fetch failed ({fetch_errors}/{scanned}) — "
            "no stuck signature could be verified this tick"
        )
    if mutation_errors > 0:
        # Fail loudly: at least one stuck PR could not be labeled/notified (or
        # mirrored to the tracker), so a clean exit would hide a lost
        # escalation from the operator.
        raise WatchdogAllFetchesFailedError(
            f"{mutation_errors} watchdog mutation(s) failed "
            "(needs-human label / flag comment / tracker mirror) — "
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


# ---------------------------------------------------------------------------
# REC-41 orphan sweep: stranded claims recovery
# ---------------------------------------------------------------------------
#
# Since PR 3b, W1 claims an issue by removing the ready label BEFORE the
# worker runs. A W1 run that dies after claiming (runner loss, infra blip,
# eviction, a failed step pre-escalation) can strand an issue that carries
# the `ai_pr` claim marker (added by W1's post-PR mirror) but has no PR —
# invisible to the poller (no ready label) and to W2-W5 (no PR).
#
# The sweep scans tracker issues carrying the `ai_pr` label whose
# `<branch_prefix><ID>` branch has NO open, merged, or closed PR (a closed
# PR is a deliberate human decision — never re-qualified over it), then:
#   * first detection  -> re-qualify: restore a dispatchable workflow state
#     when needed (`[linear].state_ready` / `[jira].state_ready`), re-apply
#     the ready label, post a marker-gated requeue comment, and remove
#     `ai_pr` (the ONE sanctioned ready-label re-application — it
#     un-strands intake, it is not an outcome mirror; an unconfigured
#     `state_ready` escalates instead), or
#   * later detection  -> escalate to needs-human (a re-queued claim that
#     stranded again must not loop forever).
#
# A merged PR on the branch is skipped (outcome resolution is human-owned —
# the issue may deserve `done`, which is not a recovery action). An open PR
# means the claim is healthy and the issue is not an orphan.
#
# Blind spot (documented): a claim stranded BEFORE W1's mirror added `ai_pr`
# is not listed by this sweep. That window is covered by W1's own
# claim-failure escalation and the cancellation breadcrumb; a full sweep
# would need a Linear "open issues without labels" query (future work).


@dataclass(frozen=True)
class OrphanCandidate:
    """One `ai_pr`-claimed tracker issue evaluated by the orphan sweep."""

    issue_id: str
    branch: str
    open_prs: int = 0
    merged_prs: int = 0
    closed_prs: int = 0
    requeue_marker_count: int = 0
    action: str = "none"
    # True when the re-queue also restored a dispatchable workflow state
    # (`[linear].state_ready` / `[jira].state_ready`).
    state_reset: bool = False
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "issue_id": self.issue_id,
            "branch": self.branch,
            "open_prs": self.open_prs,
            "merged_prs": self.merged_prs,
            "closed_prs": self.closed_prs,
            "requeue_marker_count": self.requeue_marker_count,
            "action": self.action,
            "state_reset": self.state_reset,
            "error": self.error,
        }


@dataclass(frozen=True)
class OrphanSweepReport:
    dry_run: bool
    scanned: int
    candidates: tuple[OrphanCandidate, ...]
    # Why the sweep did not run at all ("" when it ran): e.g.
    # "recent_w1_activity" or "tracker_unavailable: ...".
    skipped_reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "dry_run": self.dry_run,
            "scanned": self.scanned,
            "skipped_reason": self.skipped_reason,
            "candidates": [c.to_dict() for c in self.candidates],
        }


def format_orphan_requeue_comment(issue_id: str, branch: str) -> str:
    """Build the marker-first-line requeue comment for a stranded claim."""
    return (
        f"{MARKER_MIRROR_REQUEUED}\n"
        f"Watchdog (W6) orphan sweep: tracker issue `{issue_id}` was claimed for "
        f"`{branch}` but no pull request exists for that branch. The ready-for-work "
        "label was re-applied so intake can retry; this comment marks the one-shot "
        "re-qualification. If the claim strands again, the issue escalates to "
        "needs-human instead of re-queuing."
    )


def _has_recent_w1_activity(
    gh: GitHubClient,
    repo: str,
    config: Config,
    cutoff: datetime,
) -> str:
    """Return a non-empty skip reason when W1 ran recently on the default branch.

    Conservative by design: W1 runs for different issues are indistinguishable
    from run metadata alone (the dispatch payload is not part of the run
    object), so ANY recent or in-flight W1 activity pauses the sweep for the
    whole tick. Orphan handling may then be delayed by one grace window —
    that is always safe, while re-qualifying an issue whose W1 run is still
    creating its PR is not.
    """
    try:
        runs = gh.list_workflow_runs(repo, branch=config.repo.default_branch, per_page=30)
    except GitHubAPIError as exc:
        # Fail closed: without run visibility the sweep cannot prove a W1 run
        # is not in flight, so it skips this tick instead of racing it.
        return f"w1_activity_check_failed: {exc}"
    active_statuses = {
        "queued",
        "in_progress",
        "waiting",
        "requested",
        "pending",
        "action_required",
    }
    for run in runs:
        path = str(run.get("path") or "")
        if not path.endswith("issue-to-pr.yml"):
            # Coupled to the W1 workflow filename: renaming the file without
            # updating this check fails the guard OPEN (sweep proceeds while
            # a W1 run may be in flight).
            continue
        status = str(run.get("status") or "").lower()
        if status in active_statuses:
            return "recent_w1_activity"
        if status == "completed" and _is_after_cutoff(
            # `updated_at` (not `created_at`): a long W1 run that JUST
            # finished has a recent updated_at, so the sweep pauses one more
            # window instead of racing W1's own failure escalation.
            run.get("updated_at") or run.get("created_at"),
            cutoff,
        ):
            return "recent_w1_activity"
    return ""


_PR_EXISTENCE_QUERY = (
    "query($owner:String!, $name:String!, $headRefName:String!) { "
    "repository(owner:$owner, name:$name) { "
    "openPrs: pullRequests(headRefName:$headRefName, states:[OPEN], first:1) { totalCount } "
    "mergedPrs: pullRequests(headRefName:$headRefName, states:[MERGED], first:1) { totalCount } "
    "closedPrs: pullRequests(headRefName:$headRefName, states:[CLOSED], first:1) { totalCount } "
    "} }"
)


def format_orphan_escalation_comment(
    issue_id: str,
    branch: str,
    *,
    reason: str,
) -> str:
    """Build the marker-first-line needs-human escalation comment for a sweep."""
    return "\n".join(
        [
            MARKER_MIRROR_NEEDS_HUMAN,
            f"Watchdog (W6) orphan sweep: tracker issue `{issue_id}` and branch `{branch}`.",
            "",
            reason,
            "Escalating to needs-human instead of re-queuing.",
        ]
    )


def _orphan_escalate(
    tracker: IssueTrackerClient,
    config: Config,
    *,
    issue_id: str,
    branch: str,
    reason: str,
    needs_human_marker_count: int,
    dry_run: bool,
) -> str | None:
    """Perform the sweep's needs-human escalation (idempotent re-assertions,
    marker-gated comment). Returns an error string on tracker failure, None
    on success; no-ops entirely in dry run."""
    if dry_run:
        return None
    states = resolve_tracker_state_config(config)
    try:
        tracker.add_labels(issue_id, [config.labels.needs_human])
        if states.state_needs_human:
            tracker.set_workflow_state(issue_id, states.state_needs_human)
        if needs_human_marker_count == 0:
            tracker.post_issue_comment(
                issue_id,
                format_orphan_escalation_comment(issue_id, branch, reason=reason),
            )
    except TrackerAPIError as exc:
        return str(exc)
    return None


def run_orphan_sweep(
    gh: GitHubClient,
    tracker: IssueTrackerClient,
    repo: str,
    config: Config,
    *,
    dry_run: bool = True,
    now: datetime | None = None,
) -> OrphanSweepReport:
    """Scan `ai_pr`-claimed tracker issues for stranded claims and re-queue them.

    Read-only when `dry_run`. Listing failures raise (the caller decides the
    policy); every per-candidate failure — GraphQL lookup, comment read, or
    tracker mutation — is recorded on that candidate and the sweep continues
    with the remaining ones.

    Re-qualification decision tree (rec-41 adversarial-review hardening):

    * an OPEN PR means the claim is healthy -> `skip_open_pr`;
    * a MERGED PR means the work landed; moving the tracker issue to done is
      an outcome decision (human-owned) -> `skip_merged_pr`;
    * a CLOSED (unmerged) PR means a human deliberately ended the attempt —
      auto re-qualification must never override that decision ->
      `skip_closed_pr`;
    * blocking labels (`needs_human`, `workflow_changes`, `ai-approved`,
      container labels) mean a human or the state machine already owns the
      issue -> `skip_blocking_label`;
    * an existing needs-human mirror marker means the issue was already
      escalated through the mirroring channel -> `skip_already_escalated`;
    * a requeue marker means this sweep already re-qualified the claim once
      and it stranded again -> escalate instead of looping;
    * otherwise re-qualify: restore a dispatchable workflow state when the
      issue sits in a non-intake state (`[linear].state_ready` /
      `[jira].state_ready`; escalating instead when unconfigured — a
      re-queue without a state reset would be poller-invisible and
      sweep-blind forever), re-apply the ready label,
      post the marker-gated requeue comment, and only then remove `ai_pr`
      (the intermediate `ready + ai_pr` state is poller-blocked but
      sweep-visible, so every crash window converges on a later pass).
    """
    current_time = (now or datetime.now(UTC)).astimezone(UTC)
    cutoff = current_time - timedelta(minutes=config.limits.watchdog_grace_minutes)

    # Orphans are found via the `ai_pr` claim marker W1's mirror stamps on the
    # tracker issue when the PR is opened — the same listing helper the poller
    # uses, reusing its label-required fail-closed guard.
    claimed = tracker.list_ready_issues(config.labels.ai_pr, limit=READY_ISSUES_DEFAULT_LIMIT)

    skip_reason = _has_recent_w1_activity(gh, repo, config, cutoff)
    if skip_reason:
        return OrphanSweepReport(
            dry_run=dry_run,
            scanned=len(claimed),
            candidates=(),
            skipped_reason=skip_reason,
        )

    owner, _, name = repo.partition("/")
    # Backend-dispatched state configuration (REC-62): Linear reads its
    # state-*type* vocabulary, Jira its state-*category* vocabulary
    # (`new` / `indeterminate` / `done`, per the Jira architecture contract
    # §8) — both through the single mirroring dispatch point.
    state_names = resolve_tracker_state_config(config)
    allowed_states = set(state_names.intake_allowed_states)
    blocking_labels = {
        config.labels.needs_human,
        config.labels.workflow_changes,
        config.labels.approved,
        *config.labels.container_labels,
    }
    candidates: list[OrphanCandidate] = []

    for issue in claimed:
        issue_id = issue.identifier
        branch = f"{config.repo.branch_prefix}{issue_id}"
        if not issue_id or not LINEAR_ISSUE_ID_RE.fullmatch(issue_id):
            # Mirror the poller's fail-closed identifier gate: never issue a
            # GraphQL lookup or tracker mutation on a non-canonical id.
            candidates.append(
                OrphanCandidate(issue_id=issue_id, branch=branch, action="skip_non_canonical")
            )
            continue
        if not issue.is_open:
            candidates.append(
                OrphanCandidate(issue_id=issue_id, branch=branch, action="skip_closed_issue")
            )
            continue

        try:
            data = gh.graphql(
                _PR_EXISTENCE_QUERY,
                {"owner": owner, "name": name, "headRefName": branch},
            )
            repository = (data.get("data") or {}).get("repository") or {}
            open_prs = int((repository.get("openPrs") or {}).get("totalCount") or 0)
            merged_prs = int((repository.get("mergedPrs") or {}).get("totalCount") or 0)
            closed_prs = int((repository.get("closedPrs") or {}).get("totalCount") or 0)
        except (GitHubAPIError, TypeError, ValueError, AttributeError) as exc:
            candidates.append(
                OrphanCandidate(issue_id=issue_id, branch=branch, action="error", error=str(exc))
            )
            continue

        if open_prs > 0:
            candidates.append(
                OrphanCandidate(
                    issue_id=issue_id,
                    branch=branch,
                    open_prs=open_prs,
                    merged_prs=merged_prs,
                    closed_prs=closed_prs,
                    action="skip_open_pr",
                )
            )
            continue
        if merged_prs > 0:
            candidates.append(
                OrphanCandidate(
                    issue_id=issue_id,
                    branch=branch,
                    merged_prs=merged_prs,
                    closed_prs=closed_prs,
                    action="skip_merged_pr",
                )
            )
            continue
        if closed_prs > 0:
            # A closed-unmerged PR is a deliberate human decision (W4
            # approved-then-closed, or a maintainer abandoning the attempt).
            # `ai_pr` is documented to never be removed for exactly this
            # reason; the sweep must not re-qualify over it.
            candidates.append(
                OrphanCandidate(
                    issue_id=issue_id,
                    branch=branch,
                    closed_prs=closed_prs,
                    action="skip_closed_pr",
                )
            )
            continue

        if blocking_labels & set(issue.labels):
            candidates.append(
                OrphanCandidate(issue_id=issue_id, branch=branch, action="skip_blocking_label")
            )
            continue

        try:
            comments = tracker.list_issue_comments(issue_id)
        except TrackerAPIError as exc:
            candidates.append(
                OrphanCandidate(issue_id=issue_id, branch=branch, action="error", error=str(exc))
            )
            continue

        requeue_count = count_marker(comments, MARKER_MIRROR_REQUEUED)
        needs_human_count = count_marker(comments, MARKER_MIRROR_NEEDS_HUMAN)

        if needs_human_count > 0:
            # Already escalated through the mirror channel; the marker means
            # the needs-human label was applied at escalation time.
            candidates.append(
                OrphanCandidate(
                    issue_id=issue_id,
                    branch=branch,
                    requeue_marker_count=requeue_count,
                    action="skip_already_escalated",
                )
            )
            continue

        state_type = issue.state_type
        if requeue_count == 0:
            state_reset_needed = state_type not in allowed_states
            if state_reset_needed and not state_names.state_ready:
                # Fail-safe: re-queuing without a state reset would leave the
                # issue poller-invisible (started states are excluded from
                # intake) and sweep-blind (ai_pr removed) — escalate instead
                # of silently stranding.
                error = _orphan_escalate(
                    tracker,
                    config,
                    issue_id=issue_id,
                    branch=branch,
                    reason=(
                        "The issue is claimed but sits in a non-intake workflow "
                        f"state and `[{state_names.config_section}].state_ready` "
                        "is unconfigured, so it "
                        "cannot be re-qualified safely."
                    ),
                    needs_human_marker_count=needs_human_count,
                    dry_run=dry_run,
                )
                candidates.append(
                    OrphanCandidate(
                        issue_id=issue_id,
                        branch=branch,
                        requeue_marker_count=requeue_count,
                        action=("error" if error else "escalate_no_dispatchable_state"),
                        error=error,
                    )
                )
                continue
            if not dry_run:
                try:
                    if state_reset_needed:
                        tracker.set_workflow_state(issue_id, state_names.state_ready)
                        # Runtime verification (adversarial-review N1): the
                        # state named by `state_ready` must actually map to a
                        # dispatchable *type*, or a copy-paste
                        # misconfiguration (e.g. naming the in-progress state)
                        # would silently reintroduce the H1 strand — reset
                        # "succeeds", poller still filters the issue out, and
                        # the sweep removes its own visibility (ai_pr).
                        rechecked = tracker.get_issue(issue_id)
                        if rechecked.state_type not in allowed_states:
                            error = _orphan_escalate(
                                tracker,
                                config,
                                issue_id=issue_id,
                                branch=branch,
                                reason=(
                                    f"`[{state_names.config_section}].state_ready` is "
                                    "configured but names a "
                                    f"state whose *{state_names.state_type_word}* is "
                                    f"outside `{state_names.intake_allowed_setting}`, "
                                    "so the reset did not "
                                    "make the issue dispatchable. Fix the configuration."
                                ),
                                needs_human_marker_count=needs_human_count,
                                dry_run=False,
                            )
                            candidates.append(
                                OrphanCandidate(
                                    issue_id=issue_id,
                                    branch=branch,
                                    requeue_marker_count=requeue_count,
                                    action=(
                                        "error" if error else "escalate_state_reset_ineffective"
                                    ),
                                    error=error,
                                )
                            )
                            continue
                    # Add-first ordering (adversarial-review M1): the
                    # intermediate `ready + ai_pr` state is poller-BLOCKED
                    # (ai_pr is in the poller's blocking set) but still
                    # sweep-VISIBLE, so every crash window either converges
                    # (next pass re-queues again) or escalates (marker
                    # present) — never invisible to both.
                    tracker.add_labels(issue_id, [config.labels.ready_for_work])
                    # The marker comment comes BEFORE the claim-marker
                    # removal (adversarial-review M2): the marker is the
                    # loop bound, so it must be the most durable write.
                    tracker.post_issue_comment(
                        issue_id, format_orphan_requeue_comment(issue_id, branch)
                    )
                    tracker.remove_label(issue_id, config.labels.ai_pr)
                except TrackerAPIError as exc:
                    candidates.append(
                        OrphanCandidate(
                            issue_id=issue_id,
                            branch=branch,
                            requeue_marker_count=requeue_count,
                            action="error",
                            error=f"requeue mutation failed: {exc}",
                        )
                    )
                    continue
            candidates.append(
                OrphanCandidate(
                    issue_id=issue_id,
                    branch=branch,
                    requeue_marker_count=requeue_count,
                    state_reset=state_reset_needed,
                    action="requeue",
                )
            )
            continue

        # Repeat detection: a re-queued claim stranded again — escalate
        # instead of looping. Idempotent re-assertions, marker-gated comment.
        error = _orphan_escalate(
            tracker,
            config,
            issue_id=issue_id,
            branch=branch,
            reason=(
                "The claim was re-qualified once, but no pull request exists for this branch again."
            ),
            needs_human_marker_count=needs_human_count,
            dry_run=dry_run,
        )
        candidates.append(
            OrphanCandidate(
                issue_id=issue_id,
                branch=branch,
                requeue_marker_count=requeue_count,
                action="error" if error else "escalate",
                error=error,
            )
        )

    return OrphanSweepReport(
        dry_run=dry_run,
        scanned=len(claimed),
        candidates=tuple(candidates),
    )
