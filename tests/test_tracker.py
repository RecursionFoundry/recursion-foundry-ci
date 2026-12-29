"""Tests for the issue-tracker protocol, GitHub adapter, and factory."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest

from recursion_foundry_ci.config import JiraConfig, LinearConfig, TrackerConfig
from recursion_foundry_ci.github import GitHubAPIError
from recursion_foundry_ci.jira import UrllibJiraClient
from recursion_foundry_ci.linear import UrllibLinearClient
from recursion_foundry_ci.tracker import (
    GitHubIssueTrackerAdapter,
    IssueTrackerClient,
    TrackerAPIError,
    TrackerNotFoundError,
    create_issue_tracker,
)
from tests.conftest import FakeIssueTrackerClient, make_tracker_issue

REPO = "org/repo"
READY_LABEL = "Ready for work"


def _github_issue(
    number: int = 7,
    *,
    state: str = "open",
    labels: list[str] | None = None,
    **overrides: Any,
) -> dict[str, Any]:
    issue: dict[str, Any] = {
        "id": 1000 + number,
        "number": number,
        "state": state,
        "title": f"Issue {number}",
        "body": f"Body of issue {number}",
        "html_url": f"https://github.example/{REPO}/issues/{number}",
        "labels": [{"name": label} for label in (labels or [])],
    }
    issue.update(overrides)
    return issue


def test_adapter_satisfies_runtime_checkable_protocol(fake_client) -> None:
    adapter = GitHubIssueTrackerAdapter(fake_client, REPO)
    assert isinstance(adapter, IssueTrackerClient)


def test_get_issue_normalizes_github_payload(fake_client) -> None:
    fake_client.issues[7] = _github_issue(7, labels=["Ready for work", "epic"], state="open")
    adapter = GitHubIssueTrackerAdapter(fake_client, REPO)
    issue = adapter.get_issue("7")
    assert issue.id == "1007"
    assert issue.identifier == "7"
    assert issue.title == "Issue 7"
    assert issue.description == "Body of issue 7"
    assert issue.url == f"https://github.example/{REPO}/issues/7"
    assert issue.is_open is True
    assert issue.state_name == "open"
    assert issue.state_type == ""
    assert issue.labels == ("Ready for work", "epic")


def test_get_issue_closed_state_maps_to_is_open_false(fake_client) -> None:
    fake_client.issues[8] = _github_issue(8, state="closed")
    issue = GitHubIssueTrackerAdapter(fake_client, REPO).get_issue("8")
    assert issue.is_open is False


def test_get_issue_rejects_non_numeric_identifier(fake_client) -> None:
    adapter = GitHubIssueTrackerAdapter(fake_client, REPO)
    with pytest.raises(TrackerNotFoundError, match="must be decimal digits"):
        adapter.get_issue("REC-42")


def test_get_issue_rejects_pr_shaped_payload_fail_closed(fake_client) -> None:
    # The GitHub Issues endpoint returns PRs as issue-shaped payloads; the
    # adapter must never let one enter the issue intake/verdict path.
    fake_client.issues[9] = _github_issue(9, pull_request={"url": "https://api.github.example"})
    adapter = GitHubIssueTrackerAdapter(fake_client, REPO)
    with pytest.raises(TrackerAPIError, match="pull request"):
        adapter.get_issue("9")


def test_get_issue_translates_404_to_tracker_not_found(fake_client) -> None:
    fake_client.issue_errors[7] = GitHubAPIError("Issue not found", status_code=404)
    adapter = GitHubIssueTrackerAdapter(fake_client, REPO)
    with pytest.raises(TrackerNotFoundError) as excinfo:
        adapter.get_issue("7")
    assert excinfo.value.status_code == 404


def test_tracker_errors_share_single_base_hierarchy() -> None:
    assert issubclass(TrackerNotFoundError, TrackerAPIError)
    err = TrackerAPIError("boom", status_code=502, url="https://x", body="b")
    assert (err.status_code, err.url, err.body) == (502, "https://x", "b")


def test_get_issue_translates_api_errors_fail_closed(fake_client) -> None:
    fake_client.issue_errors[7] = GitHubAPIError(
        "GitHub API GET https://api.github.com failed with HTTP 502: bad gateway",
        status_code=502,
    )
    adapter = GitHubIssueTrackerAdapter(fake_client, REPO)
    with pytest.raises(TrackerAPIError, match="HTTP 502") as excinfo:
        adapter.get_issue("7")
    assert not isinstance(excinfo.value, TrackerNotFoundError)
    assert excinfo.value.status_code == 502


def test_list_ready_issues_filters_state_labels_and_prs(fake_client) -> None:
    fake_client.issues = {
        1: _github_issue(1, labels=[READY_LABEL]),
        2: _github_issue(2, labels=["other"]),  # wrong label
        3: _github_issue(3, state="closed", labels=[READY_LABEL]),  # closed
        4: _github_issue(4, labels=[READY_LABEL], pull_request={"url": "x"}),  # PR
        5: _github_issue(5, labels=[READY_LABEL]),
    }
    adapter = GitHubIssueTrackerAdapter(fake_client, REPO)
    ready = adapter.list_ready_issues(READY_LABEL)
    assert [issue.identifier for issue in ready] == ["1", "5"]
    assert all(issue.labels == (READY_LABEL,) for issue in ready)


def test_list_ready_issues_honors_limit(fake_client) -> None:
    fake_client.issues = {
        1: _github_issue(1, labels=[READY_LABEL]),
        2: _github_issue(2, labels=[READY_LABEL]),
        3: _github_issue(3, labels=[READY_LABEL]),
    }
    adapter = GitHubIssueTrackerAdapter(fake_client, REPO)
    ready = adapter.list_ready_issues(READY_LABEL, limit=2)
    assert [issue.identifier for issue in ready] == ["1", "2"]


def test_list_ready_issues_translates_api_errors_fail_closed(fake_client) -> None:
    fake_client.errors["list_open_issues"] = GitHubAPIError(
        "GitHub API GET ... failed with HTTP 500: oops", status_code=500
    )
    adapter = GitHubIssueTrackerAdapter(fake_client, REPO)
    with pytest.raises(TrackerAPIError, match="HTTP 500"):
        adapter.list_ready_issues(READY_LABEL)


def test_list_issue_comments_normalizes_marker_contract(fake_client) -> None:
    # markers.py reads exactly comment["user"]["login"], ["body"], ["created_at"].
    fake_client.comments[7] = [
        {
            "id": 5,
            "user": {"login": "ci-worker[bot]"},
            "body": "marker: approved",
            "created_at": "2026-11-28T00:00:00Z",
            "html_url": "https://github.example/comments/5",
        },
        {"id": 6, "body": "ghost comment"},
    ]
    adapter = GitHubIssueTrackerAdapter(fake_client, REPO)
    comments = adapter.list_issue_comments("7")
    assert comments[0]["user"] == {"login": "ci-worker[bot]"}
    assert comments[0]["body"] == "marker: approved"
    assert comments[0]["created_at"] == "2026-11-28T00:00:00Z"
    # Extra pass-through keys survive normalization.
    assert comments[0]["html_url"] == "https://github.example/comments/5"
    # Missing author identity normalizes to an empty login, never a KeyError.
    assert comments[1]["user"] == {"login": ""}


def test_comment_and_label_mutations_delegate_to_github_client(fake_client) -> None:
    fake_client.issues[7] = _github_issue(7)
    adapter = GitHubIssueTrackerAdapter(fake_client, REPO)

    comment = adapter.post_issue_comment("7", "working on it")
    assert comment["body"] == "working on it"
    assert fake_client.posted_comments == [(REPO, 7, "working on it")]

    assert adapter.add_labels("7", ["ai-pr"]) is None
    assert fake_client.added_labels == [(REPO, 7, ["ai-pr"])]

    assert adapter.remove_label("7", "Ready for work") is None
    assert fake_client.removed_labels == [(REPO, 7, "Ready for work")]


def test_mutation_api_errors_translate_fail_closed(fake_client) -> None:
    fake_client.issues[7] = _github_issue(7)
    fake_client.errors["post_issue_comment"] = GitHubAPIError(
        "GitHub API POST ... failed with HTTP 422: unprocessable", status_code=422
    )
    adapter = GitHubIssueTrackerAdapter(fake_client, REPO)
    with pytest.raises(TrackerAPIError, match="HTTP 422"):
        adapter.post_issue_comment("7", "hi")


def test_set_workflow_state_is_documented_noop_on_github(fake_client) -> None:
    fake_client.issues[7] = _github_issue(7)
    adapter = GitHubIssueTrackerAdapter(fake_client, REPO)
    assert adapter.set_workflow_state("7", "In Progress") is None
    # No mutations, no errors recorded against the backing client.
    assert fake_client.posted_comments == []
    assert fake_client.added_labels == []
    assert fake_client.removed_labels == []


def test_create_issue_tracker_factory_selects_github_backend(sample_config, fake_client) -> None:
    tracker = create_issue_tracker(sample_config, github_client=fake_client, repo=REPO)
    assert isinstance(tracker, GitHubIssueTrackerAdapter)
    assert isinstance(tracker, IssueTrackerClient)


def test_github_labels_are_spelled_as_configured(sample_config, fake_client) -> None:
    config = replace(sample_config, labels=replace(sample_config.labels, needs_human="Stop"))
    fake_client.issues[7] = _github_issue(7, labels=["ready for work", "STOP", "Bug"])
    tracker = create_issue_tracker(config, github_client=fake_client, repo=REPO)
    expected = ("Ready for work", "Stop", "Bug")
    assert tracker.get_issue("7").labels == expected
    assert [issue.labels for issue in tracker.list_ready_issues(READY_LABEL)] == [expected]


def _linear_backend_config(sample_config):
    return replace(
        sample_config,
        tracker=TrackerConfig(backend="linear"),
        linear=LinearConfig(team_key="REC"),
    )


def test_create_issue_tracker_factory_builds_linear_backend(
    monkeypatch, sample_config, fake_client
) -> None:
    monkeypatch.setenv("LINEAR_API_KEY", "lin_api_test-key")
    tracker = create_issue_tracker(
        _linear_backend_config(sample_config), github_client=fake_client, repo=REPO
    )
    assert isinstance(tracker, UrllibLinearClient)
    assert isinstance(tracker, IssueTrackerClient)


def test_create_issue_tracker_factory_fails_closed_without_linear_api_key(
    monkeypatch, sample_config, fake_client
) -> None:
    monkeypatch.delenv("LINEAR_API_KEY", raising=False)
    with pytest.raises(TrackerAPIError, match="API key is required"):
        create_issue_tracker(
            _linear_backend_config(sample_config), github_client=fake_client, repo=REPO
        )


def test_create_issue_tracker_factory_fails_closed_without_team_key(
    sample_config, fake_client
) -> None:
    # A programmatically built Config bypasses parse_config validation (which
    # requires team_key when backend="linear"); the factory must fail closed.
    linear_config = replace(
        sample_config,
        tracker=TrackerConfig(backend="linear"),
        linear=LinearConfig(team_key=""),
    )
    with pytest.raises(TrackerAPIError, match="team_key"):
        create_issue_tracker(linear_config, github_client=fake_client, repo=REPO)


def test_create_issue_tracker_factory_rejects_unknown_backend(sample_config, fake_client) -> None:
    # A programmatically built Config bypasses parse_config validation; the
    # factory must never silently fall back to the GitHub adapter.
    weird_config = replace(sample_config, tracker=TrackerConfig(backend="gitlab"))
    with pytest.raises(TrackerAPIError, match="Unknown .tracker."):
        create_issue_tracker(weird_config, github_client=fake_client, repo=REPO)


JIRA_BASE_URL = "https://jira.example.com"
JIRA_EMAIL = "worker@example.com"
JIRA_TOKEN = "t0ken"


def _jira_backend_config(sample_config, **jira_overrides: Any):
    jira_kwargs: dict[str, Any] = {
        "base_url": JIRA_BASE_URL,
        "project_key": "REC",
        "worker_author_id": "acc-worker",
    }
    jira_kwargs.update(jira_overrides)
    return replace(
        sample_config,
        tracker=TrackerConfig(backend="jira"),
        jira=JiraConfig(**jira_kwargs),
    )


def _clean_jira_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("JIRA_EMAIL", raising=False)
    monkeypatch.delenv("JIRA_API_TOKEN", raising=False)


def test_create_issue_tracker_factory_builds_jira_backend(
    monkeypatch, sample_config, fake_client
) -> None:
    _clean_jira_env(monkeypatch)
    monkeypatch.setenv("JIRA_EMAIL", JIRA_EMAIL)
    monkeypatch.setenv("JIRA_API_TOKEN", JIRA_TOKEN)
    tracker = create_issue_tracker(
        _jira_backend_config(sample_config), github_client=fake_client, repo=REPO
    )
    assert isinstance(tracker, UrllibJiraClient)
    assert isinstance(tracker, IssueTrackerClient)
    assert tracker._project_key == "REC"
    assert tracker._base_url == JIRA_BASE_URL


def test_create_issue_tracker_factory_fails_closed_without_jira_email(
    monkeypatch, sample_config, fake_client
) -> None:
    _clean_jira_env(monkeypatch)
    monkeypatch.setenv("JIRA_API_TOKEN", JIRA_TOKEN)
    with pytest.raises(TrackerAPIError, match="email is required"):
        create_issue_tracker(
            _jira_backend_config(sample_config), github_client=fake_client, repo=REPO
        )


def test_create_issue_tracker_factory_fails_closed_without_jira_api_token(
    monkeypatch, sample_config, fake_client
) -> None:
    _clean_jira_env(monkeypatch)
    monkeypatch.setenv("JIRA_EMAIL", JIRA_EMAIL)
    with pytest.raises(TrackerAPIError, match="token is required"):
        create_issue_tracker(
            _jira_backend_config(sample_config), github_client=fake_client, repo=REPO
        )


def test_create_issue_tracker_factory_fails_closed_without_jira_base_url(
    monkeypatch, sample_config, fake_client
) -> None:
    # A programmatically built Config bypasses parse_config validation
    # (which requires base_url/project_key when backend="jira"); the factory
    # must fail closed on bypass — checked BEFORE any env lookup, so a
    # missing credential cannot mask the real configuration bug.
    _clean_jira_env(monkeypatch)
    with pytest.raises(TrackerAPIError, match="requires non-empty"):
        create_issue_tracker(
            _jira_backend_config(sample_config, base_url="   "),
            github_client=fake_client,
            repo=REPO,
        )


def test_create_issue_tracker_factory_fails_closed_without_jira_project_key(
    monkeypatch, sample_config, fake_client
) -> None:
    _clean_jira_env(monkeypatch)
    with pytest.raises(TrackerAPIError, match="requires non-empty"):
        create_issue_tracker(
            _jira_backend_config(sample_config, project_key=""),
            github_client=fake_client,
            repo=REPO,
        )


def test_create_issue_tracker_factory_fails_closed_on_invalid_jira_base_url(
    monkeypatch, sample_config, fake_client
) -> None:
    # A plaintext base_url is rejected by the client's strict https:// origin
    # validation, surfacing inside the tracker error hierarchy
    # (JiraAPIError derives from TrackerAPIError).
    _clean_jira_env(monkeypatch)
    monkeypatch.setenv("JIRA_EMAIL", JIRA_EMAIL)
    monkeypatch.setenv("JIRA_API_TOKEN", JIRA_TOKEN)
    with pytest.raises(TrackerAPIError, match="https:// origin"):
        create_issue_tracker(
            _jira_backend_config(sample_config, base_url="http://jira.example.com"),
            github_client=fake_client,
            repo=REPO,
        )


def test_list_ready_issues_rejects_blank_label_fail_closed(fake_client) -> None:
    # The Issues API treats a blank `labels` param as "no filter"; an empty
    # ready-label would silently mark every open issue ready-for-work.
    fake_client.issues[1] = _github_issue(1, labels=[READY_LABEL])
    adapter = GitHubIssueTrackerAdapter(fake_client, REPO)
    for bad_label in ("", "   ", None):
        with pytest.raises(TrackerAPIError, match="non-empty ready-label"):
            adapter.list_ready_issues(bad_label)


def test_get_issue_rejects_lenient_numeric_parses(fake_client) -> None:
    # int() alone would silently resolve these to a DIFFERENT issue
    # ("007" -> 7, " 42" -> 42, "1_0" -> 10, Arabic-Indic digits -> 42).
    adapter = GitHubIssueTrackerAdapter(fake_client, REPO)
    for bad in ("007", " 42", "42 ", "+42", "-7", "1_0", "٤٢", "", "0x10", 7, None):
        with pytest.raises(TrackerNotFoundError, match="decimal digits"):
            adapter.get_issue(bad)


def test_get_issue_accepts_plain_decimal_identifiers(fake_client) -> None:
    fake_client.issues[42] = _github_issue(42)
    issue = GitHubIssueTrackerAdapter(fake_client, REPO).get_issue("42")
    assert issue.identifier == "42"


def test_get_issue_degrades_dict_label_without_name_instead_of_raising(fake_client) -> None:
    # A degraded/hostile payload must surface through the tracker error
    # hierarchy (or degrade), never escape as a bare KeyError.
    fake_client.issues[7] = {
        "id": 1007,
        "number": 7,
        "state": "open",
        "title": "t",
        "body": "b",
        "html_url": "u",
        "labels": [{}],
    }
    issue = GitHubIssueTrackerAdapter(fake_client, REPO).get_issue("7")
    assert issue.labels == ("",)


def test_list_issue_comments_null_fields_do_not_stringify_as_none(fake_client) -> None:
    fake_client.comments[7] = [
        {"id": 1, "body": None, "user": None, "created_at": None},
    ]
    comments = GitHubIssueTrackerAdapter(fake_client, REPO).list_issue_comments("7")
    assert comments[0]["body"] == ""
    assert comments[0]["created_at"] == ""
    assert comments[0]["user"] == {"login": ""}


def test_label_mutation_errors_translate_fail_closed(fake_client) -> None:
    fake_client.issues[7] = _github_issue(7)
    fake_client.errors["add_labels"] = GitHubAPIError(
        "GitHub API POST ... failed with HTTP 500: oops", status_code=500
    )
    fake_client.errors["remove_label"] = GitHubAPIError(
        "GitHub API DELETE ... failed with HTTP 500: oops", status_code=500
    )
    adapter = GitHubIssueTrackerAdapter(fake_client, REPO)
    with pytest.raises(TrackerAPIError, match="HTTP 500"):
        adapter.add_labels("7", ["ai-pr"])
    with pytest.raises(TrackerAPIError, match="HTTP 500"):
        adapter.remove_label("7", "Ready for work")


def test_list_ready_issues_limit_bounds_fetch_before_pr_filter(fake_client) -> None:
    # Mirrors the live client: `limit` truncates pagination BEFORE PR-shaped
    # entries are dropped, so a PR can consume a pagination slot and callers
    # may receive fewer than `limit` issues (fail-closed direction).
    fake_client.issues = {
        1: _github_issue(1, labels=[READY_LABEL]),
        2: _github_issue(2, labels=[READY_LABEL], pull_request={"url": "x"}),
        3: _github_issue(3, labels=[READY_LABEL]),
    }
    adapter = GitHubIssueTrackerAdapter(fake_client, REPO)
    ready = adapter.list_ready_issues(READY_LABEL, limit=2)
    assert [issue.identifier for issue in ready] == ["1"]


def test_list_ready_issues_rejects_negative_limit_fail_closed(fake_client) -> None:
    # `_paginate_list` would reinterpret a negative cap as "almost unbounded";
    # the adapter must reject it instead of silently widening the listing.
    fake_client.issues[1] = _github_issue(1, labels=[READY_LABEL])
    adapter = GitHubIssueTrackerAdapter(fake_client, REPO)
    with pytest.raises(TrackerAPIError, match="non-negative"):
        adapter.list_ready_issues(READY_LABEL, limit=-1)
    # limit=0 stays legal and yields nothing (fail-closed).
    assert adapter.list_ready_issues(READY_LABEL, limit=0) == []


def test_list_ready_issues_rejects_non_object_entries_fail_closed() -> None:
    # Defense-in-depth for third-party GitHubClient implementations: a
    # valid-JSON list of scalars must raise TrackerAPIError, not TypeError.
    class _ScalarItemsClient:
        def list_open_issues(
            self, repo: str, *, label: str | None = None, limit: int | None = None
        ):
            return [None, 5, "str"]

    with pytest.raises(TrackerAPIError, match="non-object entry"):
        GitHubIssueTrackerAdapter(_ScalarItemsClient(), REPO).list_ready_issues(READY_LABEL)


def test_list_issue_comments_rejects_non_object_entries_fail_closed(fake_client) -> None:
    fake_client.comments[7] = ["not-a-dict"]
    with pytest.raises(TrackerAPIError, match="JSON object"):
        GitHubIssueTrackerAdapter(fake_client, REPO).list_issue_comments("7")


def test_get_issue_json_nulls_degrade_to_empty_strings_not_none(fake_client) -> None:
    # Null free-form fields must degrade to "", never the literal "None"
    # (mirrors the comment normalizer's guard).
    fake_client.issues[7] = {
        "id": None,
        "number": None,
        "state": None,
        "title": None,
        "body": None,
        "html_url": None,
        "labels": [None],
    }
    issue = GitHubIssueTrackerAdapter(fake_client, REPO).get_issue("7")
    assert issue.id == ""
    assert issue.identifier == ""
    assert issue.title == ""
    assert issue.url == ""
    assert issue.state_name == ""
    assert issue.is_open is False
    assert issue.labels == ("",)


class _UnfilteredIssueClient:
    """Stub that returns PR-shaped entries from `list_open_issues` unfiltered."""

    def list_open_issues(self, repo: str, *, label: str | None = None, limit: int | None = None):
        return [
            {
                "id": 1,
                "number": 7,
                "state": "open",
                "title": "t",
                "body": "b",
                "html_url": "u",
                "labels": [{"name": label}],
            },
            {
                "id": 2,
                "number": 8,
                "state": "open",
                "title": "t",
                "body": "b",
                "html_url": "u",
                "labels": [{"name": label}],
                "pull_request": {"url": "x"},
            },
        ]


def test_list_ready_issues_re_filters_pr_shaped_entries_defensively() -> None:
    # The adapter's own PR re-filter (defense-in-depth against third-party
    # GitHubClient implementations that don't pre-filter) must drop PRs.
    adapter = GitHubIssueTrackerAdapter(_UnfilteredIssueClient(), REPO)  # type: ignore[arg-type]
    ready = adapter.list_ready_issues(READY_LABEL)
    assert [issue.identifier for issue in ready] == ["7"]


def test_fake_tracker_set_workflow_state_updates_actionability(
    fake_tracker: FakeIssueTrackerClient,
) -> None:
    fake_tracker.issues["REC-9"] = make_tracker_issue("REC-9")
    fake_tracker.set_workflow_state("REC-9", "Done", state_type="completed")
    done = fake_tracker.get_issue("REC-9")
    assert done.state_name == "Done"
    assert done.state_type == "completed"
    assert done.is_open is False

    fake_tracker.set_workflow_state("REC-9", "In Progress", state_type="started")
    active = fake_tracker.get_issue("REC-9")
    assert active.is_open is True


def test_mutations_reject_pr_shaped_payload_fail_closed(fake_client) -> None:
    fake_client.issues[9] = _github_issue(9, pull_request={"url": "https://api.github.example"})
    adapter = GitHubIssueTrackerAdapter(fake_client, REPO)
    with pytest.raises(TrackerAPIError, match="pull request"):
        adapter.post_issue_comment("9", "do not mutate PR")
    with pytest.raises(TrackerAPIError, match="pull request"):
        adapter.add_labels("9", ["needs-human"])
    with pytest.raises(TrackerAPIError, match="pull request"):
        adapter.remove_label("9", "ai-review-requested")
    assert fake_client.posted_comments == []
    assert fake_client.added_labels == []
    assert fake_client.removed_labels == []


def test_create_issue_tracker_github_validates_repo_and_translates_env_error(
    monkeypatch, sample_config, fake_client
) -> None:
    with pytest.raises(TrackerAPIError, match="non-empty repository"):
        create_issue_tracker(sample_config, github_client=fake_client, repo="   ")

    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    with pytest.raises(TrackerAPIError, match="token is required"):
        create_issue_tracker(sample_config, github_client=None, repo=REPO)
