"""Tests for HTML comment markers and preflight TOCTOU / fork-PR / workflow-changes guards."""

from __future__ import annotations

import pytest

from recursion_foundry_ci.config import Config, RepoConfig
from recursion_foundry_ci.github import GitHubAPIError
from recursion_foundry_ci.markers import (
    MARKER_DEFERRED_WORKFLOWS,
    MARKER_WATCHDOG_FLAGGED,
    count_marker,
    extract_post_marker_section,
    has_marker_from_author,
    latest_marker_timestamp,
)
from recursion_foundry_ci.preflight import (
    check_issue_preflight,
    check_pr_preflight,
    extract_linked_issue_number,
)
from tests.conftest import FakeGitHubClient


def test_marker_utilities() -> None:
    comments = [
        {
            "user": {"login": "random-user"},
            "body": f"{MARKER_DEFERRED_WORKFLOWS}\nSpoofed",
            "created_at": "2026-10-01T10:00:00Z",
        },
        {
            "user": {"login": "ci-worker[bot]"},
            "body": f"Intro\n{MARKER_DEFERRED_WORKFLOWS}\n### Deferred\n- Add CI step\n",
            "created_at": "2026-10-01T11:00:00Z",
        },
        {
            "user": {"login": "bot"},
            "body": f"{MARKER_WATCHDOG_FLAGGED}\nFirst",
            "created_at": "2026-10-02T01:00:00Z",
        },
        {
            "user": {"login": "bot"},
            "body": f"{MARKER_WATCHDOG_FLAGGED}\nSecond",
            "created_at": "2026-10-03T01:00:00Z",
        },
    ]
    assert count_marker(comments, MARKER_DEFERRED_WORKFLOWS) == 2
    assert count_marker(comments, MARKER_DEFERRED_WORKFLOWS, author_login="ci-worker[bot]") == 1
    assert has_marker_from_author(comments, MARKER_DEFERRED_WORKFLOWS, "ci-worker[bot]") is True
    assert has_marker_from_author(comments, MARKER_DEFERRED_WORKFLOWS, "other[bot]") is False
    assert latest_marker_timestamp(comments, MARKER_WATCHDOG_FLAGGED) == "2026-10-03T01:00:00Z"
    # Marker anchored to the first line: the trailing disclosure section is spliced.
    assert (
        extract_post_marker_section(
            f"{MARKER_DEFERRED_WORKFLOWS}\n### Deferred\n- Add CI step\n",
            MARKER_DEFERRED_WORKFLOWS,
        )
        == "### Deferred\n- Add CI step"
    )
    # Mid-body markers are NOT a splice source (R-26): the contract requires the
    # marker on the first line of the comment, so echoed/embedded markers extract
    # nothing.
    assert extract_post_marker_section(comments[1]["body"], MARKER_DEFERRED_WORKFLOWS) == ""


def test_issue_preflight_blocks_containers_and_workflow_changes_and_fails_closed(
    fake_client: FakeGitHubClient,
    sample_config: Config,
) -> None:
    fake_client.issues[10] = {
        "number": 10,
        "state": "open",
        "labels": [{"name": "Ready for work"}, {"name": "epic"}],
    }
    res_epic = check_issue_preflight(fake_client, "org/repo", 10, sample_config)
    assert res_epic.proceed is False
    assert res_epic.needs_container_guidance is True
    assert res_epic.matched_container_labels == ("epic",)

    fake_client.issues[11] = {
        "number": 11,
        "state": "open",
        "labels": [{"name": "Ready for work"}, {"name": "workflow-changes"}],
    }
    res_wf = check_issue_preflight(fake_client, "org/repo", 11, sample_config)
    assert res_wf.proceed is False
    assert res_wf.needs_container_guidance is False
    assert "workflow_changes" in res_wf.reason

    fake_client.issues[12] = {"number": 12, "state": "open", "labels": [{"name": "Ready for work"}]}
    res_ok = check_issue_preflight(fake_client, "org/repo", 12, sample_config)
    assert res_ok.proceed is True

    # Fail closed on API error (TOCTOU guard must never proceed on stale state)
    fake_client.issue_errors[13] = GitHubAPIError("timeout")
    with pytest.raises(GitHubAPIError):
        check_issue_preflight(fake_client, "org/repo", 13, sample_config)


def test_pr_preflight_fork_gate_and_linked_issue_workflow_changes(
    fake_client: FakeGitHubClient,
    sample_config: Config,
) -> None:
    assert extract_linked_issue_number("agent/issue-42", "agent/issue-") == 42
    assert extract_linked_issue_number("feature/other-42", "agent/issue-") is None

    # Fork PR rejected by default
    fake_client.prs[1] = {
        "number": 1,
        "state": "open",
        "labels": [{"name": "ai-pr"}],
        "head": {"ref": "agent/issue-42", "sha": "aaa", "repo": {"full_name": "attacker/repo"}},
        "base": {"ref": "main", "repo": {"full_name": "org/repo"}},
    }
    res_fork = check_pr_preflight(fake_client, "org/repo", 1, sample_config)
    assert res_fork.proceed is False
    assert res_fork.is_fork is True
    assert res_fork.reason == "fork_pr_disallowed"

    # Fork PR allowed when allow_fork_prs=True
    allow_fork_cfg = Config(
        repo=RepoConfig(default_branch="main", branch_prefix="agent/issue-", allow_fork_prs=True),
        bots=sample_config.bots,
        labels=sample_config.labels,
        checks=sample_config.checks,
        limits=sample_config.limits,
        security=sample_config.security,
        agent=sample_config.agent,
        hitl=sample_config.hitl,
    )
    fake_client.issues[42] = {"number": 42, "state": "open", "labels": []}
    res_fork_allowed = check_pr_preflight(fake_client, "org/repo", 1, allow_fork_cfg)
    assert res_fork_allowed.proceed is True

    # Deleted fork (head.repo is None) rejected fail-closed
    fake_client.prs[2] = {
        "number": 2,
        "state": "open",
        "labels": [{"name": "ai-pr"}],
        "head": {"ref": "agent/issue-42", "sha": "aaa", "repo": None},
        "base": {"ref": "main", "repo": {"full_name": "org/repo"}},
    }
    res_deleted_fork = check_pr_preflight(fake_client, "org/repo", 2, sample_config)
    assert res_deleted_fork.proceed is False
    assert res_deleted_fork.is_fork is True

    # Linked issue carries `workflow-changes` -> hard block + escalate
    fake_client.issues[99] = {
        "number": 99,
        "state": "open",
        "labels": [{"name": "workflow-changes"}],
    }
    fake_client.prs[3] = {
        "number": 3,
        "state": "open",
        "labels": [{"name": "ai-pr"}],
        "head": {"ref": "agent/issue-99", "sha": "bbb", "repo": {"full_name": "org/repo"}},
        "base": {"ref": "main", "repo": {"full_name": "org/repo"}},
    }
    res_linked = check_pr_preflight(fake_client, "org/repo", 3, sample_config)
    assert res_linked.proceed is False
    assert res_linked.escalate is True
    assert res_linked.linked_issue_number == 99

    # Terminal labels (`needs-human`, `ai-approved`) -> blocked without escalation
    fake_client.prs[4] = {
        "number": 4,
        "state": "open",
        "labels": [{"name": "ai-pr"}, {"name": "needs-human"}],
        "head": {"ref": "agent/issue-42", "sha": "ccc", "repo": {"full_name": "org/repo"}},
        "base": {"ref": "main", "repo": {"full_name": "org/repo"}},
    }
    res_nh = check_pr_preflight(fake_client, "org/repo", 4, sample_config)
    assert res_nh.proceed is False
    assert res_nh.blocked is True
    assert res_nh.escalate is False


def test_pr_preflight_new_guards(
    fake_client: FakeGitHubClient,
    sample_config: Config,
) -> None:
    # Suffix branches (re-runs, hand-edited) still resolve the linked issue.
    assert extract_linked_issue_number("agent/issue-42-fix-auth", "agent/issue-") == 42

    # Closed PR is blocked.
    fake_client.prs[20] = {
        "number": 20,
        "state": "closed",
        "labels": [{"name": "ai-pr"}],
        "head": {"ref": "agent/issue-42", "sha": "sha", "repo": {"full_name": "org/repo"}},
        "base": {"ref": "main", "repo": {"full_name": "org/repo"}},
    }
    res_closed = check_pr_preflight(fake_client, "org/repo", 20, sample_config)
    assert res_closed.proceed is False
    assert res_closed.reason == "pr_not_open:closed"

    # Draft PR is blocked.
    fake_client.prs[21] = {
        "number": 21,
        "state": "open",
        "draft": True,
        "labels": [{"name": "ai-pr"}],
        "head": {"ref": "agent/issue-42", "sha": "sha", "repo": {"full_name": "org/repo"}},
        "base": {"ref": "main", "repo": {"full_name": "org/repo"}},
    }
    res_draft = check_pr_preflight(fake_client, "org/repo", 21, sample_config)
    assert res_draft.proceed is False
    assert res_draft.reason == "pr_is_draft"

    # needs-human on the linked issue pauses the PR loop too.
    fake_client.issues[50] = {"number": 50, "state": "open", "labels": [{"name": "needs-human"}]}
    fake_client.prs[22] = {
        "number": 22,
        "state": "open",
        "labels": [{"name": "ai-pr"}],
        "head": {"ref": "agent/issue-50", "sha": "sha", "repo": {"full_name": "org/repo"}},
        "base": {"ref": "main", "repo": {"full_name": "org/repo"}},
    }
    res_parked = check_pr_preflight(fake_client, "org/repo", 22, sample_config)
    assert res_parked.proceed is False
    assert res_parked.escalate is False
    assert "linked_issue_blocked" in res_parked.reason

    # Deleted linked issue (404) degrades gracefully instead of crashing the guard.
    fake_client.prs[23] = {
        "number": 23,
        "state": "open",
        "labels": [{"name": "ai-pr"}],
        "head": {"ref": "agent/issue-777", "sha": "sha", "repo": {"full_name": "org/repo"}},
        "base": {"ref": "main", "repo": {"full_name": "org/repo"}},
    }
    res_deleted_issue = check_pr_preflight(fake_client, "org/repo", 23, sample_config)
    assert res_deleted_issue.proceed is True
    assert res_deleted_issue.linked_issue_number is None
