"""Deterministic in-memory FakeGitHubClient/FakeIssueTrackerClient and shared test fixtures."""

from __future__ import annotations

import os
from dataclasses import dataclass, field, replace
from typing import Any

import pytest

from recursion_foundry_ci.config import (
    AgentConfig,
    BotsConfig,
    ChecksConfig,
    Config,
    HitlConfig,
    LabelsConfig,
    LimitsConfig,
    RepoConfig,
    SecurityConfig,
)
from recursion_foundry_ci.github import GitHubAPIError
from recursion_foundry_ci.tracker import (
    READY_ISSUES_DEFAULT_LIMIT,
    TrackerAPIError,
    TrackerIssue,
    TrackerNotFoundError,
)


@pytest.fixture(autouse=True)
def _git_as_on_a_runner(monkeypatch: pytest.MonkeyPatch) -> None:
    """The same git everywhere: without the settings of whoever runs the tests.

    A runner has no identity, and `git commit` fails without one.
    """
    for scope in ("GLOBAL", "SYSTEM"):
        monkeypatch.setenv(f"GIT_CONFIG_{scope}", os.devnull)
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "t")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "t@example.com")


@dataclass
class FakeGitHubClient:
    """In-memory fake implementing the full `GitHubClient` protocol for offline tests."""

    issues: dict[int, dict[str, Any]] = field(default_factory=dict)
    prs: dict[int, dict[str, Any]] = field(default_factory=dict)
    comments: dict[int, list[dict[str, Any]]] = field(default_factory=dict)
    reviews: dict[int, list[dict[str, Any]]] = field(default_factory=dict)
    pr_files: dict[int, list[dict[str, Any]]] = field(default_factory=dict)
    compares: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)
    check_runs: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    check_runs_sequence: dict[str, list[list[dict[str, Any]]]] = field(default_factory=dict)
    commits: dict[str, dict[str, Any]] = field(default_factory=dict)
    workflow_runs_by_sha: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    workflow_runs_by_branch: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    issue_events: dict[int, list[dict[str, Any]]] = field(default_factory=dict)
    # Installed workflow filename -> state; a missing filename is a 404.
    workflows: dict[str, str] = field(
        default_factory=lambda: {"pr-approved.yml": "active", "address-feedback.yml": "active"}
    )
    graphql_responses: list[dict[str, Any]] = field(default_factory=list)

    # Extra raw entries returned by `list_open_pull_requests` ahead of `prs`.
    malformed_pr_items: list[Any] = field(default_factory=list)

    # Error injection maps: method_name -> exception or callable returning exception
    errors: dict[str, Exception] = field(default_factory=dict)
    pr_errors: dict[int, Exception] = field(default_factory=dict)
    issue_errors: dict[int, Exception] = field(default_factory=dict)
    label_errors: dict[int, Exception] = field(default_factory=dict)

    # Recorded mutations for assertions
    posted_comments: list[tuple[str, int, str]] = field(default_factory=list)
    added_labels: list[tuple[str, int, list[str]]] = field(default_factory=list)
    removed_labels: list[tuple[str, int, str]] = field(default_factory=list)
    check_suites: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    workflow_run_queries: list[tuple[str | None, str | None]] = field(default_factory=list)
    pr_list_labels: list[str | None] = field(default_factory=list)
    pr_fetches: list[int] = field(default_factory=list)
    workflow_lookups: list[str] = field(default_factory=list)

    def _maybe_fail(self, method: str) -> None:
        if method in self.errors:
            raise self.errors[method]

    def add_labels(self, repo: str, issue_number: int, labels: list[str]) -> list[dict[str, Any]]:
        self._maybe_fail("add_labels")
        if issue_number in self.label_errors:
            raise self.label_errors[issue_number]
        self.added_labels.append((repo, issue_number, list(labels)))
        return [{"name": lbl} for lbl in labels]

    def get_issue(self, repo: str, issue_number: int) -> dict[str, Any]:
        self._maybe_fail("get_issue")
        if issue_number in self.issue_errors:
            raise self.issue_errors[issue_number]
        if issue_number not in self.issues:
            raise GitHubAPIError(f"Issue {repo}#{issue_number} not found", status_code=404)
        return self.issues[issue_number]

    def get_pull_request(self, repo: str, pr_number: int) -> dict[str, Any]:
        self._maybe_fail("get_pull_request")
        self.pr_fetches.append(pr_number)
        if pr_number in self.pr_errors:
            raise self.pr_errors[pr_number]
        if pr_number not in self.prs:
            raise GitHubAPIError(f"PR {repo}#{pr_number} not found", status_code=404)
        return self.prs[pr_number]

    def list_open_issues(
        self,
        repo: str,
        *,
        label: str | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        self._maybe_fail("list_open_issues")
        # Mirror the live client's semantics exactly: server-side checks
        # (open state + label filter) run first and PR-shaped entries are NOT
        # filtered here; `limit` truncates the fetch BEFORE the PR-shaped
        # entries are dropped, so a PR can consume a pagination slot.
        candidates: list[dict[str, Any]] = []
        for num in sorted(self.issues.keys()):
            issue = self.issues[num]
            is_open = str(issue.get("state", "open")).lower() == "open" or issue.get(
                "_list_as_open"
            )
            if not is_open:
                continue
            if label is not None:
                lbls = [
                    lbl["name"] if isinstance(lbl, dict) else lbl
                    for lbl in (issue.get("labels") or [])
                ]
                # GitHub ignores case here.
                if label.lower() not in {name.lower() for name in lbls}:
                    continue
            candidates.append(issue)
        bounded = candidates[:limit] if limit is not None else candidates
        return [issue for issue in bounded if "pull_request" not in issue]

    def list_open_pull_requests(
        self,
        repo: str,
        *,
        label: str | None = None,
    ) -> list[dict[str, Any]]:
        self._maybe_fail("list_open_pull_requests")
        self.pr_list_labels.append(label)
        items: list[dict[str, Any]] = list(self.malformed_pr_items)
        for num in sorted(self.prs.keys()):
            pr = self.prs[num]
            # Include even if caller wants to test live state re-check via a separate `prs` list;
            # list_open_pull_requests filters on initial state unless marked `_list_as_open`.
            is_open = str(pr.get("state", "open")).lower() == "open" or pr.get("_list_as_open")
            if not is_open:
                continue
            if label is not None:
                lbls = [
                    lbl["name"] if isinstance(lbl, dict) else lbl
                    for lbl in (pr.get("labels") or [])
                ]
                # GitHub ignores case here.
                if label.lower() not in {name.lower() for name in lbls}:
                    continue
                # Label filtering goes through the Issues API, which has no head/base.
                pr = {k: v for k, v in pr.items() if k not in ("head", "base")}
                pr["pull_request"] = {}
            items.append(pr)
        return items

    def list_issue_comments(self, repo: str, issue_number: int) -> list[dict[str, Any]]:
        self._maybe_fail("list_issue_comments")
        return list(self.comments.get(issue_number, []))

    def post_issue_comment(self, repo: str, issue_number: int, body: str) -> dict[str, Any]:
        self._maybe_fail("post_issue_comment")
        self.posted_comments.append((repo, issue_number, body))
        comment = {"id": len(self.posted_comments), "body": body}
        self.comments.setdefault(issue_number, []).append(comment)
        return comment

    def remove_label(self, repo: str, issue_number: int, label: str) -> None:
        self._maybe_fail("remove_label")
        self.removed_labels.append((repo, issue_number, label))

    def list_pr_reviews(self, repo: str, pr_number: int) -> list[dict[str, Any]]:
        self._maybe_fail("list_pr_reviews")
        return list(self.reviews.get(pr_number, []))

    def list_pr_files(self, repo: str, pr_number: int) -> list[dict[str, Any]]:
        self._maybe_fail("list_pr_files")
        if pr_number not in self.pr_files:
            raise GitHubAPIError(f"PR files not found for {repo}#{pr_number}", status_code=404)
        return list(self.pr_files[pr_number])

    def compare_commits(self, repo: str, base: str, head: str) -> dict[str, Any]:
        self._maybe_fail("compare_commits")
        key = (base, head)
        if key not in self.compares:
            raise GitHubAPIError(f"Compare {base}...{head} not found", status_code=404)
        return self.compares[key]

    def list_check_runs(self, repo: str, ref: str) -> list[dict[str, Any]]:
        self._maybe_fail("list_check_runs")
        if ref in self.check_runs_sequence and self.check_runs_sequence[ref]:
            seq = self.check_runs_sequence[ref]
            return list(seq.pop(0) if len(seq) > 1 else seq[0])
        return list(self.check_runs.get(ref, []))

    def list_check_suites(self, repo: str, ref: str) -> list[dict[str, Any]]:
        self._maybe_fail("list_check_suites")
        return list(self.check_suites.get(ref, []))

    def get_commit(self, repo: str, sha: str) -> dict[str, Any]:
        self._maybe_fail("get_commit")
        if sha not in self.commits:
            raise GitHubAPIError(f"Commit {sha} not found", status_code=404)
        return self.commits[sha]

    def list_workflow_runs(
        self,
        repo: str,
        *,
        head_sha: str | None = None,
        branch: str | None = None,
        per_page: int = 30,
    ) -> list[dict[str, Any]]:
        self._maybe_fail("list_workflow_runs")
        self.workflow_run_queries.append((head_sha, branch))
        if head_sha is not None:
            return list(self.workflow_runs_by_sha.get(head_sha, []))[:per_page]
        if branch is not None:
            return list(self.workflow_runs_by_branch.get(branch, []))[:per_page]
        return []

    def is_workflow_active(self, repo: str, filename: str) -> bool:
        self.workflow_lookups.append(filename)
        self._maybe_fail("is_workflow_active")
        return self.workflows.get(filename) == "active"

    def list_issue_events(
        self,
        repo: str,
        issue_number: int,
        *,
        per_page: int = 50,
    ) -> list[dict[str, Any]]:
        self._maybe_fail("list_issue_events")
        return list(self.issue_events.get(issue_number, []))[:per_page]

    def graphql(self, query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        self._maybe_fail("graphql")
        if not self.graphql_responses:
            raise GitHubAPIError("No fake GraphQL response configured")
        return self.graphql_responses.pop(0)


@pytest.fixture
def sample_config() -> Config:
    return Config(
        repo=RepoConfig(default_branch="main", branch_prefix="agent/issue-", allow_fork_prs=False),
        bots=BotsConfig(
            worker_login="ci-worker[bot]",
            reviewer_login="ci-reviewer[bot]",
            commit_author_name="agent-worker[bot]",
            commit_author_email="agent-worker[bot]@users.noreply.github.com",
        ),
        labels=LabelsConfig(
            ready_for_work="Ready for work",
            ai_pr="ai-pr",
            review_requested="ai-review-requested",
            review_pending="ai-review-pending",
            approved="ai-approved",
            needs_human="needs-human",
            workflow_changes="workflow-changes",
            container_labels=("epic", "initiative"),
        ),
        checks=ChecksConfig(
            required=("Unit Tests", "Lint", "Secret Scan"),
            green_conclusions=("success", "neutral", "skipped"),
            poll_interval_seconds=10,
            poll_timeout_seconds=60,
        ),
        limits=LimitsConfig(
            review_no_verdict_retries=2,
            ci_fix_retries=2,
            review_round_limit=7,
            watchdog_grace_minutes=180,
            watchdog_max_prs=25,
        ),
        security=SecurityConfig(
            protected_paths=(r"^.github/", r"^.opencode/", r"^.agentic-ci.toml$"),
        ),
        agent=AgentConfig(runtime="opencode", model="", timeout_minutes=120),
        hitl=HitlConfig(backend="github_comment", question_timeout_seconds=5400),
    )


@pytest.fixture
def fake_client() -> FakeGitHubClient:
    return FakeGitHubClient()


@dataclass
class FakeIssueTrackerClient:
    """In-memory fake implementing the full `IssueTrackerClient` protocol.

    Issue keys are the string identifiers the tracker protocol exposes
    (`"42"` for the GitHub adapter, `"REC-42"` for Linear); not-found lookups
    raise `TrackerNotFoundError` with `status_code=404` exactly like the live
    clients, so preflight not-found handling is exercised offline.
    """

    issues: dict[str, TrackerIssue] = field(default_factory=dict)
    comments: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    # Optional state-name -> state-*type* mapping, used by `set_workflow_state`
    # when no explicit `state_type` kwarg is passed. Lets tests model a real
    # Linear workspace (setting a state moves its type) and catch
    # misconfigurations like `state_ready` naming a non-intake-type state.
    state_types: dict[str, str] = field(default_factory=dict)

    # Error injection maps: method_name -> exception, and issue_id -> exception
    errors: dict[str, Exception] = field(default_factory=dict)
    issue_errors: dict[str, Exception] = field(default_factory=dict)

    # Recorded mutations for assertions
    posted_comments: list[tuple[str, str, str]] = field(default_factory=list)
    added_labels: list[tuple[str, list[str]]] = field(default_factory=list)
    removed_labels: list[tuple[str, str]] = field(default_factory=list)
    state_transitions: list[tuple[str, str]] = field(default_factory=list)
    ready_listed_labels: list[tuple[str, int]] = field(default_factory=list)

    def _maybe_fail(self, method: str, issue_id: str | None = None) -> None:
        if method in self.errors:
            raise self.errors[method]
        if issue_id is not None and issue_id in self.issue_errors:
            raise self.issue_errors[issue_id]

    def _get_issue_or_404(self, issue_id: str) -> TrackerIssue:
        issue = self.issues.get(issue_id)
        if issue is None:
            raise TrackerNotFoundError(f"Issue {issue_id} not found", status_code=404)
        return issue

    def get_issue(self, issue_id: str) -> TrackerIssue:
        self._maybe_fail("get_issue", issue_id)
        return self._get_issue_or_404(issue_id)

    def list_ready_issues(
        self, label: str, *, limit: int = READY_ISSUES_DEFAULT_LIMIT
    ) -> list[TrackerIssue]:
        self._maybe_fail("list_ready_issues")
        # Mirror the live clients' fail-closed guards: a blank label would
        # match every issue and a negative limit would truncate wrongly.
        if not isinstance(label, str) or not label.strip():
            raise TrackerAPIError(
                "list_ready_issues requires a non-empty ready-label "
                "(an empty label would list every open issue)"
            )
        if limit is not None and limit < 0:
            raise TrackerAPIError(f"list_ready_issues limit must be non-negative, got {limit}")
        self.ready_listed_labels.append((label, limit if limit is not None else -1))
        ready = [issue for issue in self.issues.values() if issue.is_open and label in issue.labels]
        return ready[:limit] if limit is not None else ready

    def list_issue_comments(self, issue_id: str) -> list[dict[str, Any]]:
        self._maybe_fail("list_issue_comments", issue_id)
        self._get_issue_or_404(issue_id)
        return list(self.comments.get(issue_id, []))

    def post_issue_comment(self, issue_id: str, body: str) -> dict[str, Any]:
        self._maybe_fail("post_issue_comment", issue_id)
        self._get_issue_or_404(issue_id)
        self.posted_comments.append((issue_id, body, ""))
        comment = {"id": len(self.posted_comments), "body": body}
        self.comments.setdefault(issue_id, []).append(comment)
        return comment

    def add_labels(self, issue_id: str, labels: list[str]) -> None:
        self._maybe_fail("add_labels", issue_id)
        self._get_issue_or_404(issue_id)
        self.added_labels.append((issue_id, list(labels)))
        merged = dict.fromkeys(self.issues[issue_id].labels)  # preserves order
        for lbl in labels:
            merged[lbl] = None
        self.issues[issue_id] = replace(self.issues[issue_id], labels=tuple(merged))

    def remove_label(self, issue_id: str, label: str) -> None:
        self._maybe_fail("remove_label", issue_id)
        self._get_issue_or_404(issue_id)
        self.removed_labels.append((issue_id, label))
        self.issues[issue_id] = replace(
            self.issues[issue_id],
            labels=tuple(lbl for lbl in self.issues[issue_id].labels if lbl != label),
        )

    def set_workflow_state(
        self, issue_id: str, state_name: str, *, state_type: str | None = None
    ) -> None:
        self._maybe_fail("set_workflow_state", issue_id)
        self._get_issue_or_404(issue_id)
        self.state_transitions.append((issue_id, state_name))
        updates: dict[str, Any] = {"state_name": state_name}
        resolved_type = state_type if state_type is not None else self.state_types.get(state_name)
        if resolved_type is not None:
            # Mirror `UrllibLinearClient`: setting a state moves its type (an
            # issue in an actionable state type is open; completed/canceled
            # types are not).
            updates["state_type"] = resolved_type
            updates["is_open"] = resolved_type in ("backlog", "unstarted", "started")
        self.issues[issue_id] = replace(self.issues[issue_id], **updates)

    # REC-77 auth-probe fake: `verify_account_id` is the accountId the probe
    # reports (default matches `_write_jira_cfg`'s worker_author_id so
    # existing Jira CLI tests keep passing the identity gate); the call log
    # lets CLI tests assert the probe runs exactly once per invocation and
    # aborts listing on failure.
    verify_account_id: str = "jira-worker-account-id"
    verify_credentials_calls: list[str] = field(default_factory=list)

    def verify_credentials(self) -> str:
        """Mirror `UrllibJiraClient.verify_credentials` (REC-77 auth gate)."""
        self._maybe_fail("verify_credentials")
        self.verify_credentials_calls.append(self.verify_account_id)
        return self.verify_account_id


def make_tracker_issue(
    identifier: str,
    *,
    title: str = "Issue",
    description: str = "",
    url: str = "",
    is_open: bool = True,
    state_name: str = "In Progress",
    state_type: str = "started",
    labels: tuple[str, ...] = (),
) -> TrackerIssue:
    """Convenience builder for `FakeIssueTrackerClient.issues` entries."""
    return TrackerIssue(
        id=f"uuid-{identifier}",
        identifier=identifier,
        title=title,
        description=description,
        url=url,
        is_open=is_open,
        state_name=state_name,
        state_type=state_type,
        labels=tuple(labels),
    )


@pytest.fixture
def fake_tracker() -> FakeIssueTrackerClient:
    return FakeIssueTrackerClient()
