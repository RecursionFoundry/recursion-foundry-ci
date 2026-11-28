"""Live-API TOCTOU preflight guards for issues (W1) and pull requests (W3/W2/W4)."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from recursion_foundry_ci.config import Config
from recursion_foundry_ci.github import GitHubAPIError, GitHubClient


@dataclass(frozen=True)
class IssuePreflightResult:
    issue_number: int
    proceed: bool
    reason: str
    labels: tuple[str, ...] = field(default_factory=tuple)
    matched_container_labels: tuple[str, ...] = field(default_factory=tuple)
    needs_container_guidance: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "issue_number": self.issue_number,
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


def extract_linked_issue_number(head_ref: str, branch_prefix: str) -> int | None:
    """Parse `<N>` from `<branch_prefix><N>` (e.g. `agent/issue-42` -> 42).

    Tolerates conventional suffixes (`agent/issue-42-fix-auth`), since re-running
    W1 or hand-edited branches commonly append one — a strict `^<prefix><N>$`
    silently skipped the linked-issue guard for such branches.
    """
    if not head_ref or not branch_prefix:
        return None
    pattern = re.compile(rf"^{re.escape(branch_prefix)}([0-9]+)(?:[-_.].*)?$")
    match = pattern.match(head_ref)
    if not match:
        return None
    try:
        return int(match.group(1))
    except ValueError:
        return None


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
    client: GitHubClient,
    repo: str,
    issue_number: int,
    config: Config,
) -> IssuePreflightResult:
    """Live-API W1 issue guard: blocks closed issues, missing trigger label,
    container issues, human-parked issues, and `workflow-changes` issues.

    Fails closed by letting any `GitHubAPIError` propagate.
    """
    issue = client.get_issue(repo, issue_number)
    labels = extract_label_names(issue)
    label_set = set(labels)

    state = str(issue.get("state") or "").strip().lower()
    if state != "open":
        return IssuePreflightResult(
            issue_number=issue_number,
            proceed=False,
            reason=f"issue_not_open:{state}",
            labels=labels,
        )

    if config.labels.ready_for_work not in label_set:
        # TOCTOU guard: the trigger label may have been removed between the
        # webhook event and this run.
        return IssuePreflightResult(
            issue_number=issue_number,
            proceed=False,
            reason=f"missing_label:{config.labels.ready_for_work}",
            labels=labels,
        )

    if config.labels.needs_human in label_set:
        return IssuePreflightResult(
            issue_number=issue_number,
            proceed=False,
            reason=f"blocked_label:{config.labels.needs_human}",
            labels=labels,
        )

    matched_containers = tuple(
        lbl for lbl in config.labels.container_labels if lbl in label_set
    )
    if matched_containers:
        joined = ", ".join(matched_containers)
        return IssuePreflightResult(
            issue_number=issue_number,
            proceed=False,
            reason=f"container_issue:{joined}",
            labels=labels,
            matched_container_labels=matched_containers,
            needs_container_guidance=True,
        )

    if config.labels.workflow_changes in label_set:
        return IssuePreflightResult(
            issue_number=issue_number,
            proceed=False,
            reason=f"workflow_changes:{config.labels.workflow_changes}",
            labels=labels,
        )

    return IssuePreflightResult(
        issue_number=issue_number,
        proceed=True,
        reason="ok",
        labels=labels,
    )


def check_pr_preflight(
    client: GitHubClient,
    repo: str,
    pr_number: int,
    config: Config,
    *,
    require_ai_pr: bool = False,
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
       `<branch_prefix><N>` — returns `blocked=True`, `escalate=True` (hard fail + escalate).

    Fails closed by letting any `GitHubAPIError` propagate.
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

    linked_issue_number = extract_linked_issue_number(head_ref, config.repo.branch_prefix)
    linked_issue_labels: tuple[str, ...] = ()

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
            head_ref=head_ref,
            head_sha=head_sha,
            is_fork=is_fork,
        )

    if linked_issue_number is not None:
        try:
            linked_issue = client.get_issue(repo, linked_issue_number)
        except GitHubAPIError as exc:
            if getattr(exc, "status_code", None) == 404:
                # The linked issue was deleted; nothing to check against it.
                linked_issue_number = None
            else:
                raise
        else:
            linked_issue_labels = extract_label_names(linked_issue)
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
        linked_issue_labels=linked_issue_labels,
        head_ref=head_ref,
        head_sha=head_sha,
        is_fork=is_fork,
    )
