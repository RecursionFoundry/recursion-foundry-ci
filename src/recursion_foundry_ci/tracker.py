"""Pluggable issue-tracker abstraction for GitHub Issues, Linear, and future trackers.

The state machine consumes tracker operations (issue lookup, ready-label
listing, comments, labels, workflow states) through the `IssueTrackerClient`
protocol so the loop can be driven from GitHub Issues, Linear, or Jira
without changing the W1–W6 modules. GitHub PRs, checks, and reviews stay
strictly on `GitHubClient`; only issue-tracker operations route here.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from recursion_foundry_ci.config import VALID_TRACKER_BACKENDS, Config, LabelsConfig
from recursion_foundry_ci.github import GitHubAPIError, GitHubClient

READY_ISSUES_DEFAULT_LIMIT = 50
# Canonical decimal only: rejects leading zeros ("007" would silently resolve
# to issue 7, breaking identifier round-trip identity), signs, whitespace,
# underscores, and non-ASCII digits that bare int() would accept.
DECIMAL_ISSUE_ID_RE = re.compile(r"(?:0|[1-9][0-9]*)")


class TrackerAPIError(RuntimeError):
    """Raised on any issue-tracker HTTP, network, or API failure (fail-closed).

    Shared base of the tracker error hierarchy: backend-specific errors
    (`GitHubAPIError` translated at the adapter boundary, `LinearAPIError`
    from the Linear client) all derive from this class, so callers can guard
    every tracker operation with a single `except TrackerAPIError`.
    """

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        url: str | None = None,
        body: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.url = url
        self.body = body


class TrackerNotFoundError(TrackerAPIError):
    """Raised when the referenced issue does not exist (HTTP 404 / entity not found)."""


@dataclass(frozen=True)
class TrackerIssue:
    """Normalized issue shape, identical across tracker backends.

    `identifier` is the human-facing reference (`"42"` for GitHub, `"REC-42"`
    for Linear) used in branch names and outputs; `id` is the backend's
    stable primary key (GitHub issue id, Linear UUID).
    """

    id: str
    identifier: str
    title: str
    description: str
    url: str
    is_open: bool
    state_name: str
    state_type: str
    labels: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "identifier": self.identifier,
            "title": self.title,
            "description": self.description,
            "url": self.url,
            "is_open": self.is_open,
            "state_name": self.state_name,
            "state_type": self.state_type,
            "labels": list(self.labels),
        }


@runtime_checkable
class IssueTrackerClient(Protocol):
    """Minimal issue-tracker contract consumed by the state-machine modules."""

    def get_issue(self, issue_id: str) -> TrackerIssue: ...

    def list_ready_issues(
        self, label: str, *, limit: int = READY_ISSUES_DEFAULT_LIMIT
    ) -> list[TrackerIssue]: ...

    def list_issue_comments(self, issue_id: str) -> list[dict[str, Any]]: ...

    def post_issue_comment(self, issue_id: str, body: str) -> dict[str, Any]: ...

    def add_labels(self, issue_id: str, labels: list[str]) -> None: ...

    def remove_label(self, issue_id: str, label: str) -> None: ...

    def set_workflow_state(self, issue_id: str, state_name: str) -> None: ...


def _coerce_issue_number(issue_id: str) -> int:
    """Coerce a tracker issue identifier to a GitHub issue number (fail-closed).

    Strictly canonical decimal: bare `int()` would silently resolve lenient
    parses (`" 42"`, `"+42"`, `"007"`, `"1_0"`, non-ASCII digits) to a
    *different* issue instead of rejecting them, breaking identifier
    round-trip identity.
    """
    if not isinstance(issue_id, str) or not DECIMAL_ISSUE_ID_RE.fullmatch(issue_id):
        raise TrackerNotFoundError(
            f"GitHub issue identifiers must be decimal digits, got {issue_id!r}"
        )
    return int(issue_id)


def _translate_github_error(exc: GitHubAPIError) -> TrackerAPIError:
    """Re-raise a `GitHubAPIError` inside the tracker error hierarchy.

    `GitHubAPIError` messages embed "GitHub API" text and are caught by
    existing state-machine code, so they must not leak as-is from the
    adapter; translating preserves the HTTP context (`status_code`, `url`,
    `body`) while giving callers one catchable tracker error type.
    """
    translated: type[TrackerAPIError] = TrackerAPIError
    if exc.status_code == 404:
        translated = TrackerNotFoundError
    return translated(str(exc), status_code=exc.status_code, url=exc.url, body=exc.body)


def _normalize_github_issue(data: dict[str, Any], labels_config: LabelsConfig) -> TrackerIssue:
    """Map a GitHub Issues-API payload onto the normalized `TrackerIssue` shape."""
    state = str(data.get("state") or "").lower()
    labels = labels_config.spell(
        str(label.get("name") or "") if isinstance(label, dict) else str(label or "")
        for label in (data.get("labels") or [])
    )
    # `or ""` on every free-form field keeps JSON nulls from stringify-ing as
    # the literal string "None" (same guard as `_normalize_github_comment`).
    return TrackerIssue(
        id=str(data.get("id") or ""),
        identifier=str(data.get("number") or ""),
        title=str(data.get("title") or ""),
        description=str(data.get("body") or ""),
        url=str(data.get("html_url") or ""),
        is_open=state == "open",
        state_name=state,
        # GitHub has no workflow-state types; state tracking stays labels-first.
        state_type="",
        labels=labels,
    )


def _normalize_github_comment(raw: dict[str, Any]) -> dict[str, Any]:
    """Force the comment contract `markers.py` reads (`user.login`, `body`, `created_at`)."""
    if not isinstance(raw, dict):
        # A valid-JSON but malformed payload must fail closed inside the
        # tracker error hierarchy, never escape as a bare TypeError/ValueError.
        raise TrackerAPIError("GitHub comment payload must be a JSON object")
    normalized = dict(raw)
    user = raw.get("user")
    # `or ""` keeps JSON nulls (and other falsy values) from stringify-ing as
    # the literal string "None" inside the marker-contract fields.
    login = str(user.get("login") or "") if isinstance(user, dict) else ""
    normalized["user"] = {"login": login}
    normalized["body"] = str(raw.get("body") or "")
    normalized["created_at"] = str(raw.get("created_at") or "")
    return normalized


class GitHubIssueTrackerAdapter:
    """`IssueTrackerClient` implementation backed by the GitHub Issues REST API.

    Wraps an existing `GitHubClient` plus the `owner/name` slug so GitHub
    behavior is preserved unchanged; issue identifiers are the string form of
    GitHub issue numbers. GitHub has no first-class workflow states, so
    `set_workflow_state` is a documented no-op and state tracking stays
    labels-first (parity with `[labels]` state-machine configuration).
    """

    def __init__(
        self, github_client: GitHubClient, repo: str, labels: LabelsConfig | None = None
    ) -> None:
        self._client = github_client
        self._repo = repo
        self._labels = labels or LabelsConfig()
        self._verified_issues: set[int] = set()

    def _ensure_issue(self, number: int) -> dict[str, Any]:
        """Fetch and verify `number` is an issue (not a PR) in `self._repo`."""
        try:
            data = self._client.get_issue(self._repo, number)
        except GitHubAPIError as exc:
            raise _translate_github_error(exc) from exc
        if "pull_request" in data:
            # The Issues endpoint returns PRs as issue-shaped payloads; a PR
            # must never enter the issue intake/verdict/mutation path (fail-closed).
            raise TrackerAPIError(f"{self._repo}#{number} is a pull request, not an issue")
        self._verified_issues.add(number)
        return data

    def get_issue(self, issue_id: str) -> TrackerIssue:
        number = _coerce_issue_number(issue_id)
        data = self._ensure_issue(number)
        return _normalize_github_issue(data, self._labels)

    def list_ready_issues(
        self, label: str, *, limit: int = READY_ISSUES_DEFAULT_LIMIT
    ) -> list[TrackerIssue]:
        if not isinstance(label, str) or not label.strip():
            # Fail-closed guard: the Issues API treats a blank `labels` param as
            # "no filter", so an empty label would silently mark EVERY open
            # issue ready-for-work — the exact failure mode [labels] validation
            # rejects at parse time. Never let it reach the transport.
            raise TrackerAPIError(
                "list_ready_issues requires a non-empty ready-label "
                "(an empty label would list every open issue)"
            )
        if limit is not None and limit < 0:
            # `_paginate_list` would reinterpret a negative cap as "almost
            # unbounded" (`len(results) >= max_items` is immediately true,
            # truncating to a negative slice which yields nearly everything);
            # reject it instead of silently widening the listing.
            raise TrackerAPIError(f"list_ready_issues limit must be non-negative, got {limit}")
        try:
            raw_items = self._client.list_open_issues(self._repo, label=label, limit=limit)
        except GitHubAPIError as exc:
            raise _translate_github_error(exc) from exc
        # Defensive re-filter for third-party GitHubClient implementations;
        # `UrllibGitHubClient.list_open_issues` already drops PR-shaped entries
        # and rejects non-object entries.
        ready: list[TrackerIssue] = []
        for item in raw_items:
            if not isinstance(item, dict):
                raise TrackerAPIError(
                    f"Unexpected non-object entry in ready-issue list for {self._repo}"
                )
            if "pull_request" not in item:
                ready.append(_normalize_github_issue(item, self._labels))
        return ready

    def list_issue_comments(self, issue_id: str) -> list[dict[str, Any]]:
        number = _coerce_issue_number(issue_id)
        try:
            raw_comments = self._client.list_issue_comments(self._repo, number)
        except GitHubAPIError as exc:
            raise _translate_github_error(exc) from exc
        return [_normalize_github_comment(comment) for comment in raw_comments]

    def post_issue_comment(self, issue_id: str, body: str) -> dict[str, Any]:
        number = _coerce_issue_number(issue_id)
        if number not in self._verified_issues:
            self._ensure_issue(number)
        try:
            return self._client.post_issue_comment(self._repo, number, body)
        except GitHubAPIError as exc:
            raise _translate_github_error(exc) from exc

    def add_labels(self, issue_id: str, labels: list[str]) -> None:
        number = _coerce_issue_number(issue_id)
        if number not in self._verified_issues:
            self._ensure_issue(number)
        try:
            self._client.add_labels(self._repo, number, labels)
        except GitHubAPIError as exc:
            raise _translate_github_error(exc) from exc

    def remove_label(self, issue_id: str, label: str) -> None:
        number = _coerce_issue_number(issue_id)
        if number not in self._verified_issues:
            self._ensure_issue(number)
        try:
            self._client.remove_label(self._repo, number, label)
        except GitHubAPIError as exc:
            raise _translate_github_error(exc) from exc

    def set_workflow_state(self, issue_id: str, state_name: str) -> None:
        """No-op on GitHub: issues carry no workflow states beyond open/closed."""
        return None


def create_issue_tracker(
    config: Config,
    *,
    github_client: GitHubClient | None = None,
    repo: str = "",
) -> IssueTrackerClient:
    """Build the issue-tracker client selected by `[tracker].backend`.

    `backend = "github"` wraps `github_client` (or builds `UrllibGitHubClient`
    from env when omitted); `backend = "linear"` builds `UrllibLinearClient`
    from `LINEAR_API_KEY` and the `[linear]` settings (team scoping, API URL);
    `backend = "jira"` builds `UrllibJiraClient` from `JIRA_EMAIL` /
    `JIRA_API_TOKEN` and the `[jira]` settings (base_url, project_key).
    Every branch fails closed on missing or blank configuration — a
    programmatically built `Config` bypasses `parse_config` validation, so
    the factory re-checks what its branch needs.
    """
    backend = config.tracker.backend
    if backend == "github":
        resolved_repo = repo.strip()
        if not resolved_repo:
            raise TrackerAPIError(
                '[tracker].backend = "github" requires a non-empty repository (owner/name)'
            )
        if github_client is None:
            from recursion_foundry_ci.github import UrllibGitHubClient

            try:
                github_client = UrllibGitHubClient.from_env()
            except GitHubAPIError as exc:
                raise _translate_github_error(exc) from exc
        return GitHubIssueTrackerAdapter(github_client, resolved_repo, config.labels)
    if backend == "linear":
        # Imported lazily: `linear.py` imports the tracker protocol at module
        # scope, so an eager import here would be a circular import.
        from recursion_foundry_ci.linear import UrllibLinearClient

        if not config.linear.team_key:
            # A programmatically built Config can pair backend="linear" with
            # an empty team key (parse_config rejects it at parse time; the
            # factory must fail closed on bypass).
            raise TrackerAPIError(
                '[tracker].backend = "linear" requires [linear].team_key; '
                "the Linear client cannot scope issues or resolve states without it."
            )
        return UrllibLinearClient.from_env(
            team_key=config.linear.team_key,
            worker_author=config.linear.worker_author_name,
            api_url=config.linear.api_url,
        )
    if backend == "jira":
        # Imported lazily: `jira.py` imports the tracker protocol at module
        # scope, so an eager import here would be a circular import.
        from recursion_foundry_ci.jira import UrllibJiraClient

        base_url = str(config.jira.base_url or "").strip()
        project_key = str(config.jira.project_key or "").strip()
        if not base_url or not project_key:
            # A programmatically built Config can pair backend="jira" with
            # blank [jira] settings (parse_config rejects that pairing at
            # parse time; the factory must fail closed on bypass). Checked
            # here — before any env lookup — so a missing credential cannot
            # mask the real configuration bug.
            raise TrackerAPIError(
                '[tracker].backend = "jira" requires non-empty [jira].base_url and '
                "[jira].project_key; the Jira client cannot resolve a workspace "
                "origin or scope issues without them."
            )
        return UrllibJiraClient.from_env(
            base_url=config.jira.base_url,
            project_key=config.jira.project_key,
        )
    # A Config built programmatically bypasses parse_config validation; never
    # fall back to a different backend silently (fail-closed).
    valid = ", ".join(sorted(VALID_TRACKER_BACKENDS))
    raise TrackerAPIError(f"Unknown [tracker].backend {backend!r}; expected one of ({valid})")
