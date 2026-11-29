"""Live-API TOCTOU preflight guards for issues (W1) and pull requests (W3/W2/W4)."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from recursion_foundry_ci.config import Config
from recursion_foundry_ci.github import GitHubAPIError, GitHubClient
from recursion_foundry_ci.tracker import (
    _DECIMAL_ISSUE_ID_RE,
    IssueTrackerClient,
    TrackerAPIError,
    TrackerIssue,
    TrackerNotFoundError,
)


@dataclass(frozen=True)
class IssuePreflightResult:
    issue_number: int | None
    proceed: bool
    reason: str
    labels: tuple[str, ...] = field(default_factory=tuple)
    matched_container_labels: tuple[str, ...] = field(default_factory=tuple)
    needs_container_guidance: bool = False
    # String issue identifier (`"REC-42"` for Linear); empty for GitHub-numeric
    # intake, where `issue_number` remains the canonical identifier.
    issue_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "issue_number": self.issue_number,
            "issue_id": self.issue_id,
            "proceed": self.proceed,
            "skip": not self.proceed,
            "reason": self.reason,
            "labels": list(self.labels),
            "matched_container_labels": list(self.matched_container_labels),
            "needs_container_guidance": self.needs_container_guidance,
        }


@dataclass(frozen=True)
class PrPreflightResult:
    pr_number: int
    proceed: bool
    blocked: bool
    escalate: bool
    reason: str
    labels: tuple[str, ...] = field(default_factory=tuple)
    linked_issue_number: int | None = None
    # String linked-issue identifier (`"REC-42"` for Linear); None for
    # GitHub-numeric links, where `linked_issue_number` stays canonical.
    linked_issue_id: str | None = None
    linked_issue_labels: tuple[str, ...] = field(default_factory=tuple)
    head_ref: str = ""
    head_sha: str = ""
    is_fork: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "pr_number": self.pr_number,
            "proceed": self.proceed,
            "blocked": self.blocked,
            "escalate": self.escalate,
            "reason": self.reason,
            "labels": list(self.labels),
            "linked_issue_number": self.linked_issue_number,
            "linked_issue_id": self.linked_issue_id,
            "linked_issue_labels": list(self.linked_issue_labels),
            "head_ref": self.head_ref,
            "head_sha": self.head_sha,
            "is_fork": self.is_fork,
        }


def extract_label_names(obj: dict[str, Any]) -> tuple[str, ...]:
    """Extract label names from a GitHub issue or PR payload."""
    raw = obj.get("labels") or []
    names: list[str] = []
    for item in raw:
        if isinstance(item, str):
            names.append(item)
        elif isinstance(item, dict) and isinstance(item.get("name"), str):
            names.append(item["name"])
    return tuple(names)


def extract_linked_issue_id(
    head_ref: str,
    branch_prefix: str,
    *,
    tracker_backend: str = "github",
    linear_team_key: str = "",
) -> str | None:
    """Parse the string issue identifier from `<branch_prefix><ID>`.

    GitHub (`tracker_backend="github"`): `<N>` decimal digits (e.g.
    `agent/issue-42` -> `"42"`). Linear (`tracker_backend="linear"`):
    `<TEAM>-<N>` with the team key matched case-insensitively and normalized
    uppercase (`agent/issue-rec-42-fix` -> `"REC-42"`), restricted to the
    configured team key so unrelated teams' branches never trigger bogus API
    lookups (empty `linear_team_key` therefore matches nothing, fail-closed).

    Tolerates conventional suffixes (`agent/issue-42-fix-auth`), since re-running
    W1 or hand-edited branches commonly append one — a strict `^<prefix><ID>$`
    silently skipped the linked-issue guard for such branches. The number part
    is canonical (`[1-9][0-9]*` for Linear): `REC-0` / `REC-007` are rejected
    rather than silently resolving to a *different* issue.

    Matching is strict on `branch_prefix`: an extra `issue-` segment is only
    recognized when the configured prefix itself contains it.
    """
    if not head_ref or not branch_prefix:
        return None
    if tracker_backend == "github":
        pattern = re.compile(rf"^{re.escape(branch_prefix)}([0-9]+)(?:[-_.].*)?$")
        match = pattern.match(head_ref)
        return match.group(1) if match else None
    if tracker_backend == "linear":
        if not linear_team_key:
            # Fail closed: without a team key any `FOO-42` branch could match;
            # scope the pattern to the configured team instead.
            return None
        team_key = linear_team_key.strip().upper()
        # Case-insensitivity is scoped to the team key ONLY (`(?i:...)`): git
        # refs are case-sensitive, so the branch prefix must match exactly.
        pattern = re.compile(
            rf"^{re.escape(branch_prefix)}((?i:{re.escape(team_key)})-[1-9][0-9]*)(?:[-_.].*)?$"
        )
        match = pattern.match(head_ref)
        return match.group(1).upper() if match else None
    raise TrackerAPIError(
        f"Unknown tracker backend {tracker_backend!r} for branch-to-issue parsing; "
        'expected "github" or "linear"'
    )


def extract_linked_issue_number(head_ref: str, branch_prefix: str) -> int | None:
    """Parse `<N>` from `<branch_prefix><N>` (e.g. `agent/issue-42` -> 42).

    Tolerates conventional suffixes (`agent/issue-42-fix-auth`), since re-running
    W1 or hand-edited branches commonly append one — a strict `^<prefix><N>$`
    silently skipped the linked-issue guard for such branches.
    """
    issue_id = extract_linked_issue_id(head_ref, branch_prefix, tracker_backend="github")
    return int(issue_id) if issue_id is not None else None


def _repo_full_name(ref_obj: dict[str, Any] | None) -> str:
    if not isinstance(ref_obj, dict):
        return ""
    repo = ref_obj.get("repo")
    if isinstance(repo, dict):
        full_name = repo.get("full_name")
        if isinstance(full_name, str):
            return full_name.strip().lower()
    return ""


def check_issue_preflight(
    client: GitHubClient | IssueTrackerClient,
    repo: str,
    issue_number: int | str,
    config: Config,
) -> IssuePreflightResult:
    """Live-API W1 issue guard: blocks closed issues, missing trigger label,
    container issues, human-parked issues, and `workflow-changes` issues.

    Dual-client: a raw `GitHubClient` fetches the GitHub Issues payload and its
    errors propagate as `GitHubAPIError` (legacy behavior, byte-for-byte); an
    `IssueTrackerClient` fetches the normalized `TrackerIssue` shape (GitHub
    adapter or Linear client) and its errors (`TrackerAPIError` /
    `LinearAPIError`) propagate fail-closed. For Linear, intake additionally
    requires `state_type in config.linear.intake_allowed_state_types`.

    Fails closed by letting any API error propagate.
    """
    if isinstance(client, IssueTrackerClient):
        issue = client.get_issue(str(issue_number))
        return _issue_preflight_guards(
            issue,
            config,
            issue_number=(
                int(issue.identifier) if _DECIMAL_ISSUE_ID_RE.fullmatch(issue.identifier) else None
            ),
            issue_id=issue.identifier if config.tracker.backend == "linear" else "",
        )
    if config.tracker.backend == "linear":
        # A raw GitHubClient cannot verify Linear issues; silently running the
        # GitHub label guards against a Linear intake would enforce the wrong
        # state model (GitHub has no workflow states, no state-type allowlist).
        raise TrackerAPIError(
            "check_issue_preflight requires an IssueTrackerClient when "
            '[tracker].backend = "linear" (a raw GitHubClient cannot verify '
            "Linear issues)"
        )
    # Legacy raw-GitHubClient path: fetch + error propagation stay byte-for-byte
    # with the pre-Phase-2 behavior (`GitHubAPIError` leaks, payload dicts flow
    # through), while the guard sequence itself is shared below.
    raw_issue = client.get_issue(repo, issue_number)  # type: ignore[arg-type]
    state = str(raw_issue.get("state") or "").strip().lower()
    return _issue_preflight_guards(
        TrackerIssue(
            id=str(raw_issue.get("id") or ""),
            identifier=str(issue_number),
            title="",
            description="",
            url="",
            is_open=state == "open",
            state_name=state,
            state_type="",
            labels=extract_label_names(raw_issue),
        ),
        config,
        issue_number=issue_number,
        issue_id="",
    )


def _issue_preflight_guards(
    issue: TrackerIssue,
    config: Config,
    *,
    issue_number: int | None,
    issue_id: str,
) -> IssuePreflightResult:
    """Shared W1 guard sequence over the normalized `TrackerIssue` shape.

    Guard order is identical for both client kinds; the only Linear addition
    is the workflow-state-type allowlist, checked before the label guards (a
    completed issue is not actionable regardless of labels).
    """
    labels = issue.labels
    label_set = set(labels)

    def result(*, proceed: bool, reason: str, **extra: Any) -> IssuePreflightResult:
        return IssuePreflightResult(
            issue_number=issue_number,
            issue_id=issue_id,
            proceed=proceed,
            reason=reason,
            labels=labels,
            **extra,
        )

    if not issue.is_open:
        return result(proceed=False, reason=f"issue_not_open:{issue.state_name}")

    if (
        config.tracker.backend == "linear"
        and issue.state_type not in config.linear.intake_allowed_state_types
    ):
        return result(proceed=False, reason=f"disallowed_state_type:{issue.state_type}")

    if config.labels.ready_for_work not in label_set:
        # TOCTOU guard: the trigger label may have been removed between the
        # webhook event and this run.
        return result(proceed=False, reason=f"missing_label:{config.labels.ready_for_work}")

    if config.labels.needs_human in label_set:
        return result(proceed=False, reason=f"blocked_label:{config.labels.needs_human}")

    matched_containers = tuple(lbl for lbl in config.labels.container_labels if lbl in label_set)
    if matched_containers:
        return result(
            proceed=False,
            reason=f"container_issue:{', '.join(matched_containers)}",
            matched_container_labels=matched_containers,
            needs_container_guidance=True,
        )

    if config.labels.workflow_changes in label_set:
        return result(proceed=False, reason=f"workflow_changes:{config.labels.workflow_changes}")

    return result(proceed=True, reason="ok")


def check_pr_preflight(
    client: GitHubClient,
    repo: str,
    pr_number: int,
    config: Config,
    *,
    require_ai_pr: bool = False,
    tracker_client: IssueTrackerClient | None = None,
) -> PrPreflightResult:
    """Live-API PR guard covering fork-PR rejection, terminal labels, and workflow-changes.

    Checks:
    1. Same-repo fork-PR gate (`head.repo.full_name == base.repo.full_name`) unless
       `config.repo.allow_fork_prs` is True. Missing `head.repo` (deleted fork) is
       treated as a fork and rejected fail-closed.
    2. Optional `ai_pr` membership check when `require_ai_pr=True`.
    3. Terminal/blocking labels (`needs_human`, `approved`) — returns `blocked=True`,
       `escalate=False` (silent skip).
    4. `workflow_changes` on the PR OR on the linked issue parsed from
       `<branch_prefix><ID>` (`"42"` GitHub / `"REC-42"` Linear) — returns
       `blocked=True`, `escalate=True` (hard fail + escalate).

    PR state/labels/fork status always come from `GitHubClient`; the linked issue
    is fetched through `tracker_client` (an `IssueTrackerClient`) when provided —
    which is REQUIRED for Linear-linked branches, fail-closed — and through the
    legacy `client.get_issue` path otherwise. Not-found issues (deleted between
    webhook and run) are skipped on either path; all other API errors propagate
    fail-closed (`GitHubAPIError` / `TrackerAPIError`).
    """
    pr = client.get_pull_request(repo, pr_number)
    labels = extract_label_names(pr)
    label_set = set(labels)

    pr_state = str(pr.get("state") or "").strip().lower()
    if pr_state != "open":
        return PrPreflightResult(
            pr_number=pr_number,
            proceed=False,
            blocked=True,
            escalate=False,
            reason=f"pr_not_open:{pr_state}",
            labels=labels,
        )
    if pr.get("draft") is True:
        return PrPreflightResult(
            pr_number=pr_number,
            proceed=False,
            blocked=True,
            escalate=False,
            reason="pr_is_draft",
            labels=labels,
        )

    head = pr.get("head") if isinstance(pr.get("head"), dict) else {}
    base = pr.get("base") if isinstance(pr.get("base"), dict) else {}
    head_ref = str(head.get("ref") or "")
    head_sha = str(head.get("sha") or "")

    head_repo = _repo_full_name(head)
    base_repo = _repo_full_name(base) or repo.strip().lower()
    is_fork = (not head_repo) or (head_repo != base_repo)

    if is_fork and not config.repo.allow_fork_prs:
        return PrPreflightResult(
            pr_number=pr_number,
            proceed=False,
            blocked=True,
            escalate=False,
            reason="fork_pr_disallowed",
            labels=labels,
            head_ref=head_ref,
            head_sha=head_sha,
            is_fork=True,
        )

    if require_ai_pr and config.labels.ai_pr not in label_set:
        return PrPreflightResult(
            pr_number=pr_number,
            proceed=False,
            blocked=True,
            escalate=False,
            reason=f"missing_label:{config.labels.ai_pr}",
            labels=labels,
            head_ref=head_ref,
            head_sha=head_sha,
            is_fork=is_fork,
        )

    tracker_backend = config.tracker.backend
    linked_issue_id = extract_linked_issue_id(
        head_ref,
        config.repo.branch_prefix,
        tracker_backend=tracker_backend,
        linear_team_key=config.linear.team_key,
    )
    linked_issue_number: int | None = None
    if linked_issue_id is not None and _DECIMAL_ISSUE_ID_RE.fullmatch(linked_issue_id):
        linked_issue_number = int(linked_issue_id)
    linked_issue_labels: tuple[str, ...] = ()
    result_linked_id: str | None = linked_issue_id if tracker_backend == "linear" else None

    # Workflow-changes must be evaluated BEFORE terminal labels: a PR that carries
    # `needs-human`/`ai-approved` *and* `workflow-changes` must still escalate so the
    # stale-`ai-approved` override in W5 (or any workflow consuming `blocked` outputs)
    # can never bypass the workflow-changes guard.
    if config.labels.workflow_changes in label_set:
        return PrPreflightResult(
            pr_number=pr_number,
            proceed=False,
            blocked=True,
            escalate=True,
            reason=f"workflow_changes_on_pr:{config.labels.workflow_changes}",
            labels=labels,
            linked_issue_number=linked_issue_number,
            linked_issue_id=result_linked_id,
            head_ref=head_ref,
            head_sha=head_sha,
            is_fork=is_fork,
        )

    if linked_issue_id is not None:
        if tracker_client is not None:
            try:
                linked_issue: TrackerIssue = tracker_client.get_issue(linked_issue_id)
            except TrackerNotFoundError:
                # The linked issue was deleted; nothing to check against it.
                result_linked_id = None
                linked_issue_id = None
                linked_issue_number = None
            else:
                linked_issue_labels = linked_issue.labels
                linked_issue_label_set = set(linked_issue_labels)
                if config.labels.workflow_changes in linked_issue_label_set:
                    return PrPreflightResult(
                        pr_number=pr_number,
                        proceed=False,
                        blocked=True,
                        escalate=True,
                        reason=f"workflow_changes_on_issue:{linked_issue_id}",
                        labels=labels,
                        linked_issue_number=linked_issue_number,
                        linked_issue_id=result_linked_id,
                        linked_issue_labels=linked_issue_labels,
                        head_ref=head_ref,
                        head_sha=head_sha,
                        is_fork=is_fork,
                    )
                if config.labels.needs_human in linked_issue_label_set:
                    # The source issue is human-parked; pause the PR loop too.
                    return PrPreflightResult(
                        pr_number=pr_number,
                        proceed=False,
                        blocked=True,
                        escalate=False,
                        reason=f"linked_issue_blocked:{linked_issue_id}:{config.labels.needs_human}",
                        labels=labels,
                        linked_issue_number=linked_issue_number,
                        linked_issue_id=result_linked_id,
                        linked_issue_labels=linked_issue_labels,
                        head_ref=head_ref,
                        head_sha=head_sha,
                        is_fork=is_fork,
                    )
        elif tracker_backend == "linear":
            # A Linear-linked branch cannot be verified without an
            # IssueTrackerClient; failing open would skip the workflow-changes
            # and needs-human guards on the source issue entirely.
            raise TrackerAPIError(
                "check_pr_preflight requires tracker_client for linked Linear issue "
                f"{linked_issue_id} (tracker backend is 'linear')"
            )
        else:
            # Legacy GitHub path (numeric linked issue, raw GitHubClient).
            try:
                linked_issue_raw = client.get_issue(repo, linked_issue_number)
            except GitHubAPIError as exc:
                if getattr(exc, "status_code", None) == 404:
                    # The linked issue was deleted; nothing to check against it.
                    linked_issue_number = None
                else:
                    raise
            else:
                linked_issue_labels = extract_label_names(linked_issue_raw)
                linked_issue_label_set = set(linked_issue_labels)
                if config.labels.workflow_changes in linked_issue_label_set:
                    return PrPreflightResult(
                        pr_number=pr_number,
                        proceed=False,
                        blocked=True,
                        escalate=True,
                        reason=f"workflow_changes_on_issue:{linked_issue_number}",
                        labels=labels,
                        linked_issue_number=linked_issue_number,
                        linked_issue_id=result_linked_id,
                        linked_issue_labels=linked_issue_labels,
                        head_ref=head_ref,
                        head_sha=head_sha,
                        is_fork=is_fork,
                    )
                if config.labels.needs_human in linked_issue_label_set:
                    # The source issue is human-parked; pause the PR loop too.
                    return PrPreflightResult(
                        pr_number=pr_number,
                        proceed=False,
                        blocked=True,
                        escalate=False,
                        reason=f"linked_issue_blocked:{linked_issue_number}:{config.labels.needs_human}",
                        labels=labels,
                        linked_issue_number=linked_issue_number,
                        linked_issue_id=result_linked_id,
                        linked_issue_labels=linked_issue_labels,
                        head_ref=head_ref,
                        head_sha=head_sha,
                        is_fork=is_fork,
                    )

    if config.labels.needs_human in label_set:
        return PrPreflightResult(
            pr_number=pr_number,
            proceed=False,
            blocked=True,
            escalate=False,
            reason=f"blocked_label:{config.labels.needs_human}",
            labels=labels,
            head_ref=head_ref,
            head_sha=head_sha,
            is_fork=is_fork,
        )

    if config.labels.approved in label_set:
        return PrPreflightResult(
            pr_number=pr_number,
            proceed=False,
            blocked=True,
            escalate=False,
            reason=f"blocked_label:{config.labels.approved}",
            labels=labels,
            head_ref=head_ref,
            head_sha=head_sha,
            is_fork=is_fork,
        )

    return PrPreflightResult(
        pr_number=pr_number,
        proceed=True,
        blocked=False,
        escalate=False,
        reason="ok",
        labels=labels,
        linked_issue_number=linked_issue_number,
        linked_issue_id=result_linked_id,
        linked_issue_labels=linked_issue_labels,
        head_ref=head_ref,
        head_sha=head_sha,
        is_fork=is_fork,
    )
