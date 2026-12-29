"""Tests for HTML comment markers and preflight TOCTOU / fork-PR / workflow-changes guards."""

from __future__ import annotations

from dataclasses import replace

import pytest

from recursion_foundry_ci.config import (
    Config,
    JiraConfig,
    LinearConfig,
    PrAdmissionConfig,
    RepoConfig,
    TrackerConfig,
)
from recursion_foundry_ci.github import GitHubAPIError
from recursion_foundry_ci.jira import JiraAPIError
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
    extract_linked_issue_id,
    extract_linked_issue_number,
    is_pr_admitted,
)
from recursion_foundry_ci.tracker import (
    TrackerAPIError,
    TrackerNotFoundError,
    create_issue_tracker,
)
from tests.conftest import FakeGitHubClient, FakeIssueTrackerClient, make_tracker_issue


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


def test_pr_preflight_terminal_labels_preserve_linked_issue_fields_github(
    fake_client: FakeGitHubClient,
    sample_config: Config,
) -> None:
    """`blocked_label:{needs-human,ai-approved}` returns must keep the linked
    issue fields that downstream escalation/mirroring steps read (REC-69)."""
    fake_client.issues[45] = {"number": 45, "state": "open", "labels": [{"name": "Triage"}]}
    fake_client.prs[24] = {
        "number": 24,
        "state": "open",
        "labels": [{"name": "ai-pr"}, {"name": "needs-human"}],
        "head": {"ref": "agent/issue-45", "sha": "sha", "repo": {"full_name": "org/repo"}},
        "base": {"ref": "main", "repo": {"full_name": "org/repo"}},
    }
    fake_client.prs[25] = {
        "number": 25,
        "state": "open",
        "labels": [{"name": "ai-pr"}, {"name": "ai-approved"}],
        "head": {"ref": "agent/issue-45", "sha": "sha", "repo": {"full_name": "org/repo"}},
        "base": {"ref": "main", "repo": {"full_name": "org/repo"}},
    }

    res_nh = check_pr_preflight(fake_client, "org/repo", 24, sample_config)
    assert res_nh.proceed is False
    assert res_nh.blocked is True
    assert res_nh.escalate is False
    assert res_nh.reason == "blocked_label:needs-human"
    assert res_nh.linked_issue_number == 45
    assert res_nh.linked_issue_id is None
    assert res_nh.linked_issue_labels == ("Triage",)

    res_approved = check_pr_preflight(fake_client, "org/repo", 25, sample_config)
    assert res_approved.proceed is False
    assert res_approved.blocked is True
    assert res_approved.escalate is False
    assert res_approved.reason == "blocked_label:ai-approved"
    assert res_approved.linked_issue_number == 45
    assert res_approved.linked_issue_id is None
    assert res_approved.linked_issue_labels == ("Triage",)

    # Deleted linked issue (404): the numeric ID and labels were cleared, and
    # neither field is resurrected on the terminal-label returns.
    fake_client.prs[26] = {
        "number": 26,
        "state": "open",
        "labels": [{"name": "ai-pr"}, {"name": "needs-human"}],
        "head": {"ref": "agent/issue-778", "sha": "sha", "repo": {"full_name": "org/repo"}},
        "base": {"ref": "main", "repo": {"full_name": "org/repo"}},
    }
    fake_client.prs[27] = {
        "number": 27,
        "state": "open",
        "labels": [{"name": "ai-pr"}, {"name": "ai-approved"}],
        "head": {"ref": "agent/issue-778", "sha": "sha", "repo": {"full_name": "org/repo"}},
        "base": {"ref": "main", "repo": {"full_name": "org/repo"}},
    }
    res_404_nh = check_pr_preflight(fake_client, "org/repo", 26, sample_config)
    assert res_404_nh.reason == "blocked_label:needs-human"
    assert res_404_nh.linked_issue_number is None
    assert res_404_nh.linked_issue_id is None
    assert res_404_nh.linked_issue_labels == ()
    res_404_approved = check_pr_preflight(fake_client, "org/repo", 27, sample_config)
    assert res_404_approved.reason == "blocked_label:ai-approved"
    assert res_404_approved.linked_issue_number is None
    assert res_404_approved.linked_issue_id is None
    assert res_404_approved.linked_issue_labels == ()


# ---------------------------------------------------------------------------
# String issue identifiers (REC-37 / Phase 2)
# ---------------------------------------------------------------------------


def test_extract_linked_issue_id_github() -> None:
    assert extract_linked_issue_id("agent/issue-42", "agent/issue-") == "42"
    assert extract_linked_issue_id("agent/issue-42-fix-auth", "agent/issue-") == "42"
    assert extract_linked_issue_id("feature/other-42", "agent/issue-") is None
    assert extract_linked_issue_id("", "agent/issue-") is None
    assert extract_linked_issue_id("agent/issue-42", "") is None


def test_extract_linked_issue_id_linear_strict_prefix_and_team_scoping() -> None:
    # Team key matched case-insensitively, normalized uppercase; suffixes tolerated.
    assert (
        extract_linked_issue_id(
            "agent/issue-rec-42-fix-auth",
            "agent/issue-",
            tracker_backend="linear",
            linear_team_key="REC",
        )
        == "REC-42"
    )
    assert (
        extract_linked_issue_id(
            "agent/issue-REC-42",
            "agent/issue-",
            tracker_backend="linear",
            linear_team_key="rec",
        )
        == "REC-42"
    )
    # Strict prefix: an extra `issue-` segment is NOT tolerated when the
    # configured branch prefix lacks it (avoids ambiguous prefix matching).
    assert (
        extract_linked_issue_id(
            "agent/issue-REC-42",
            "agent/",
            tracker_backend="linear",
            linear_team_key="REC",
        )
        is None
    )
    # A different team's branch never matches the configured team key.
    assert (
        extract_linked_issue_id(
            "agent/issue-ABC-42", "agent/issue-", tracker_backend="linear", linear_team_key="REC"
        )
        is None
    )
    # Empty team key matches nothing (fail closed, no bogus API lookups).
    assert (
        extract_linked_issue_id(
            "agent/issue-REC-42", "agent/issue-", tracker_backend="linear", linear_team_key=""
        )
        is None
    )
    # Canonical numbers only: REC-0 / REC-007 must not silently resolve.
    assert (
        extract_linked_issue_id(
            "agent/issue-rec-007", "agent/issue-", tracker_backend="linear", linear_team_key="REC"
        )
        is None
    )
    assert (
        extract_linked_issue_id(
            "agent/issue-rec-0", "agent/issue-", tracker_backend="linear", linear_team_key="REC"
        )
        is None
    )


def test_extract_linked_issue_id_unknown_backend_fails_closed() -> None:
    # "jira" is now a supported backend; "gitlab" (programmatic garbage) raises
    # even with an empty head_ref (validation precedes the empty-branch
    # short-circuit).
    with pytest.raises(TrackerAPIError, match="Unknown"):
        extract_linked_issue_id("agent/issue-42", "agent/issue-", tracker_backend="gitlab")
    with pytest.raises(TrackerAPIError, match="Unknown"):
        extract_linked_issue_id("", "agent/issue-", tracker_backend="gitlab")


def test_issue_preflight_tracker_client_linear_guards(
    fake_tracker: FakeIssueTrackerClient,
    sample_config: Config,
) -> None:
    linear_config = Config(
        repo=sample_config.repo,
        bots=sample_config.bots,
        labels=sample_config.labels,
        checks=sample_config.checks,
        limits=sample_config.limits,
        security=sample_config.security,
        agent=sample_config.agent,
        hitl=sample_config.hitl,
        tracker=TrackerConfig(backend="linear"),
        linear=LinearConfig(team_key="REC"),
    )
    fake_tracker.issues["REC-42"] = make_tracker_issue(
        "REC-42",
        state_name="In Progress",
        state_type="started",
        labels=("Ready for work",),
    )
    # "started" is excluded from the DEFAULT intake allowlist (PR 3b claim
    # semantics: an issue W1 claimed is in a started state and must never
    # re-qualify, even via a stray dispatch) — preflight blocks it.
    res_started = check_issue_preflight(fake_tracker, "org/repo", "REC-42", linear_config)
    assert res_started.proceed is False
    assert res_started.reason == "disallowed_state_type:started"

    # Operators can re-allow started states explicitly via config.
    override_config = Config(
        repo=sample_config.repo,
        bots=sample_config.bots,
        labels=sample_config.labels,
        checks=sample_config.checks,
        limits=sample_config.limits,
        security=sample_config.security,
        agent=sample_config.agent,
        hitl=sample_config.hitl,
        tracker=TrackerConfig(backend="linear"),
        linear=LinearConfig(
            team_key="REC", intake_allowed_state_types=("backlog", "unstarted", "started")
        ),
    )
    res_ok = check_issue_preflight(fake_tracker, "org/repo", "REC-42", override_config)
    assert res_ok.proceed is True
    assert res_ok.issue_id == "REC-42"
    assert res_ok.issue_number is None
    assert res_ok.to_dict()["issue_number"] is None

    # Completed (state type not in intake allowlist) -> blocked even if labeled.
    fake_tracker.issues["REC-43"] = make_tracker_issue(
        "REC-43",
        state_name="Done",
        state_type="completed",
        labels=("Ready for work",),
    )
    res_state = check_issue_preflight(fake_tracker, "org/repo", "REC-43", linear_config)
    assert res_state.proceed is False
    assert res_state.reason == "disallowed_state_type:completed"

    # Not open (canceled) -> blocked with the state name in the reason.
    fake_tracker.issues["REC-44"] = make_tracker_issue(
        "REC-44",
        state_name="Canceled",
        state_type="canceled",
        is_open=False,
        labels=("Ready for work",),
    )
    res_not_open = check_issue_preflight(fake_tracker, "org/repo", "REC-44", linear_config)
    assert res_not_open.proceed is False
    assert res_not_open.reason == "issue_not_open:Canceled"

    # Missing ready label, needs-human, container, workflow-changes (label order).
    # state_type="unstarted" keeps these fixtures on the label guards: the new
    # default intake allowlist excludes "started", which would shadow them.
    fake_tracker.issues["REC-45"] = make_tracker_issue("REC-45", state_type="unstarted", labels=())
    assert check_issue_preflight(fake_tracker, "org/repo", "REC-45", linear_config).reason == (
        "missing_label:Ready for work"
    )

    fake_tracker.issues["REC-46"] = make_tracker_issue(
        "REC-46", state_type="unstarted", labels=("Ready for work", "needs-human")
    )
    res_nh = check_issue_preflight(fake_tracker, "org/repo", "REC-46", linear_config)
    assert res_nh.reason == "blocked_label:needs-human"

    fake_tracker.issues["REC-47"] = make_tracker_issue(
        "REC-47", state_type="unstarted", labels=("Ready for work", "epic")
    )
    res_epic = check_issue_preflight(fake_tracker, "org/repo", "REC-47", linear_config)
    assert res_epic.needs_container_guidance is True
    assert res_epic.matched_container_labels == ("epic",)

    fake_tracker.issues["REC-48"] = make_tracker_issue(
        "REC-48", state_type="unstarted", labels=("Ready for work", "workflow-changes")
    )
    res_wf = check_issue_preflight(fake_tracker, "org/repo", "REC-48", linear_config)
    assert res_wf.reason == "workflow_changes:workflow-changes"

    # Fail closed: not-found and other tracker errors propagate.
    with pytest.raises(TrackerNotFoundError):
        check_issue_preflight(fake_tracker, "org/repo", "REC-999", linear_config)
    fake_tracker.issue_errors["REC-50"] = TrackerAPIError("network down")
    with pytest.raises(TrackerAPIError):
        check_issue_preflight(fake_tracker, "org/repo", "REC-50", linear_config)


def test_issue_preflight_tracker_client_github_numeric_shape(
    fake_tracker: FakeIssueTrackerClient,
    sample_config: Config,
) -> None:
    """GitHub-backend tracker clients keep numeric identifiers canonical."""
    fake_tracker.issues["42"] = make_tracker_issue(
        "42", state_name="open", state_type="", labels=("Ready for work",)
    )
    res = check_issue_preflight(fake_tracker, "org/repo", "42", sample_config)
    assert res.proceed is True
    assert res.issue_number == 42
    assert res.issue_id == ""
    assert res.to_dict()["issue_number"] == 42


def test_pr_preflight_linear_linked_issue_via_tracker_client(
    fake_client: FakeGitHubClient,
    fake_tracker: FakeIssueTrackerClient,
    sample_config: Config,
) -> None:
    linear_config = Config(
        repo=sample_config.repo,
        bots=sample_config.bots,
        labels=sample_config.labels,
        checks=sample_config.checks,
        limits=sample_config.limits,
        security=sample_config.security,
        agent=sample_config.agent,
        hitl=sample_config.hitl,
        tracker=TrackerConfig(backend="linear"),
        linear=LinearConfig(team_key="REC"),
    )
    fake_client.prs[30] = {
        "number": 30,
        "state": "open",
        "labels": [{"name": "ai-pr"}],
        "head": {"ref": "agent/issue-rec-99", "sha": "sha", "repo": {"full_name": "org/repo"}},
        "base": {"ref": "main", "repo": {"full_name": "org/repo"}},
    }

    # workflow-changes on the Linear issue -> hard block + escalate.
    fake_tracker.issues["REC-99"] = make_tracker_issue("REC-99", labels=("workflow-changes",))
    res_wf = check_pr_preflight(
        fake_client, "org/repo", 30, linear_config, tracker_client=fake_tracker
    )
    assert res_wf.proceed is False
    assert res_wf.escalate is True
    assert res_wf.linked_issue_id == "REC-99"
    assert res_wf.linked_issue_number is None

    # needs-human on the Linear issue -> silent block.
    fake_tracker.issues["REC-99"] = make_tracker_issue("REC-99", labels=("needs-human",))
    res_nh = check_pr_preflight(
        fake_client, "org/repo", 30, linear_config, tracker_client=fake_tracker
    )
    assert res_nh.blocked is True
    assert res_nh.escalate is False
    assert "linked_issue_blocked:REC-99" in res_nh.reason

    # Terminal labels on the PR itself still preserve the linked Linear issue
    # fields on both early returns (REC-69).
    fake_tracker.issues["REC-99"] = make_tracker_issue("REC-99", labels=("In Progress",))
    fake_client.prs[33] = {
        "number": 33,
        "state": "open",
        "labels": [{"name": "ai-pr"}, {"name": "needs-human"}],
        "head": {"ref": "agent/issue-rec-99", "sha": "sha", "repo": {"full_name": "org/repo"}},
        "base": {"ref": "main", "repo": {"full_name": "org/repo"}},
    }
    fake_client.prs[34] = {
        "number": 34,
        "state": "open",
        "labels": [{"name": "ai-pr"}, {"name": "ai-approved"}],
        "head": {"ref": "agent/issue-rec-99", "sha": "sha", "repo": {"full_name": "org/repo"}},
        "base": {"ref": "main", "repo": {"full_name": "org/repo"}},
    }
    res_blocked_nh = check_pr_preflight(
        fake_client, "org/repo", 33, linear_config, tracker_client=fake_tracker
    )
    assert res_blocked_nh.proceed is False
    assert res_blocked_nh.blocked is True
    assert res_blocked_nh.escalate is False
    assert res_blocked_nh.reason == "blocked_label:needs-human"
    assert res_blocked_nh.linked_issue_id == "REC-99"
    assert res_blocked_nh.linked_issue_number is None
    assert res_blocked_nh.linked_issue_labels == ("In Progress",)

    res_blocked_approved = check_pr_preflight(
        fake_client, "org/repo", 34, linear_config, tracker_client=fake_tracker
    )
    assert res_blocked_approved.proceed is False
    assert res_blocked_approved.blocked is True
    assert res_blocked_approved.escalate is False
    assert res_blocked_approved.reason == "blocked_label:ai-approved"
    assert res_blocked_approved.linked_issue_id == "REC-99"
    assert res_blocked_approved.linked_issue_number is None
    assert res_blocked_approved.linked_issue_labels == ("In Progress",)

    # Deleted Linear issue (not-found) degrades gracefully.
    del fake_tracker.issues["REC-99"]
    res_deleted = check_pr_preflight(
        fake_client, "org/repo", 30, linear_config, tracker_client=fake_tracker
    )
    assert res_deleted.proceed is True
    assert res_deleted.linked_issue_id is None

    # 404 + terminal PR labels: all three linked-issue fields stay None/().
    res_404_nh = check_pr_preflight(
        fake_client, "org/repo", 33, linear_config, tracker_client=fake_tracker
    )
    assert res_404_nh.reason == "blocked_label:needs-human"
    assert res_404_nh.linked_issue_id is None
    assert res_404_nh.linked_issue_number is None
    assert res_404_nh.linked_issue_labels == ()
    res_404_approved = check_pr_preflight(
        fake_client, "org/repo", 34, linear_config, tracker_client=fake_tracker
    )
    assert res_404_approved.reason == "blocked_label:ai-approved"
    assert res_404_approved.linked_issue_id is None
    assert res_404_approved.linked_issue_number is None
    assert res_404_approved.linked_issue_labels == ()

    # A non-agent-branch PR carrying a terminal label also keeps the linked
    # issue fields empty — nothing to resolve, nothing to drop.
    fake_client.prs[35] = {
        "number": 35,
        "state": "open",
        "labels": [{"name": "ai-pr"}, {"name": "needs-human"}],
        "head": {"ref": "feature/other", "sha": "sha", "repo": {"full_name": "org/repo"}},
        "base": {"ref": "main", "repo": {"full_name": "org/repo"}},
    }
    res_no_branch_nh = check_pr_preflight(
        fake_client, "org/repo", 35, linear_config, tracker_client=fake_tracker
    )
    assert res_no_branch_nh.reason == "blocked_label:needs-human"
    assert res_no_branch_nh.linked_issue_id is None
    assert res_no_branch_nh.linked_issue_number is None
    assert res_no_branch_nh.linked_issue_labels == ()

    # Non-not-found tracker errors propagate fail-closed.
    fake_tracker.issue_errors["REC-99"] = TrackerAPIError("network down")
    with pytest.raises(TrackerAPIError):
        check_pr_preflight(fake_client, "org/repo", 30, linear_config, tracker_client=fake_tracker)

    # A Linear-linked branch WITHOUT tracker_client fails closed: skipping the
    # linked-issue guards silently would open the exact TOCTOU hole they close.
    fake_tracker.issue_errors.clear()
    fake_tracker.issues["REC-99"] = make_tracker_issue("REC-99", labels=("workflow-changes",))
    with pytest.raises(TrackerAPIError):
        check_pr_preflight(fake_client, "org/repo", 30, linear_config)

    # Unrelated-team branches never trigger tracker lookups (team-key scoping).
    fake_client.prs[31] = {
        "number": 31,
        "state": "open",
        "labels": [{"name": "ai-pr"}],
        "head": {"ref": "agent/issue-ABC-99", "sha": "sha", "repo": {"full_name": "org/repo"}},
        "base": {"ref": "main", "repo": {"full_name": "org/repo"}},
    }
    res_unrelated = check_pr_preflight(fake_client, "org/repo", 31, linear_config)
    assert res_unrelated.proceed is True


def test_pr_preflight_github_backend_still_legacy_via_tracker_client(
    fake_client: FakeGitHubClient,
    fake_tracker: FakeIssueTrackerClient,
    sample_config: Config,
) -> None:
    """GitHub backend + tracker_client routes the linked issue through the protocol."""
    fake_tracker.issues["99"] = make_tracker_issue(
        "99", state_type="", labels=("workflow-changes",)
    )
    fake_client.prs[32] = {
        "number": 32,
        "state": "open",
        "labels": [{"name": "ai-pr"}],
        "head": {"ref": "agent/issue-99", "sha": "sha", "repo": {"full_name": "org/repo"}},
        "base": {"ref": "main", "repo": {"full_name": "org/repo"}},
    }
    res = check_pr_preflight(
        fake_client, "org/repo", 32, sample_config, tracker_client=fake_tracker
    )
    assert res.proceed is False
    assert res.escalate is True
    assert res.linked_issue_number == 99
    assert res.linked_issue_id is None


def test_issue_preflight_linear_backend_with_raw_github_client_fails_closed(
    fake_client: FakeGitHubClient,
    sample_config: Config,
) -> None:
    """backend=linear + raw GitHubClient must not silently run GitHub label guards."""
    linear_config = Config(
        repo=sample_config.repo,
        bots=sample_config.bots,
        labels=sample_config.labels,
        checks=sample_config.checks,
        limits=sample_config.limits,
        security=sample_config.security,
        agent=sample_config.agent,
        hitl=sample_config.hitl,
        tracker=TrackerConfig(backend="linear"),
        linear=LinearConfig(team_key="REC"),
    )
    with pytest.raises(TrackerAPIError):
        check_issue_preflight(fake_client, "org/repo", "REC-42", linear_config)


def test_pr_preflight_tracker_not_found_clears_both_linked_identifiers(
    fake_client: FakeGitHubClient,
    fake_tracker: FakeIssueTrackerClient,
    sample_config: Config,
) -> None:
    """The tracker not-found branch must clear numeric AND string IDs (parity
    with the legacy GitHub-404 branch when GitHub-backend PRs route through
    `tracker_client`)."""
    fake_tracker.issues["99"] = make_tracker_issue("99", state_type="", labels=())
    fake_client.prs[40] = {
        "number": 40,
        "state": "open",
        "labels": [{"name": "ai-pr"}],
        "head": {"ref": "agent/issue-99", "sha": "sha", "repo": {"full_name": "org/repo"}},
        "base": {"ref": "main", "repo": {"full_name": "org/repo"}},
    }
    res_found = check_pr_preflight(
        fake_client, "org/repo", 40, sample_config, tracker_client=fake_tracker
    )
    assert res_found.proceed is True
    assert res_found.linked_issue_number == 99

    del fake_tracker.issues["99"]
    res_deleted = check_pr_preflight(
        fake_client, "org/repo", 40, sample_config, tracker_client=fake_tracker
    )
    assert res_deleted.proceed is True
    assert res_deleted.linked_issue_number is None
    assert res_deleted.linked_issue_id is None


def test_extract_linked_issue_id_linear_case_insensitivity_scoped_to_team_key() -> None:
    # The team key is case-insensitive...
    assert (
        extract_linked_issue_id(
            "agent/issue-rec-42", "agent/issue-", tracker_backend="linear", linear_team_key="REC"
        )
        == "REC-42"
    )
    # ...but the branch prefix is matched case-SENSITIVELY (git refs are).
    assert (
        extract_linked_issue_id(
            "AGENT/issue-rec-42", "agent/issue-", tracker_backend="linear", linear_team_key="REC"
        )
        is None
    )


# ---------------------------------------------------------------------------
# Jira branch parsing (REC-60)
# ---------------------------------------------------------------------------


def test_extract_linked_issue_id_jira_project_key_scoping() -> None:
    # Project key matched case-insensitively, normalized uppercase; suffixes tolerated.
    assert (
        extract_linked_issue_id(
            "agent/issue-proj-42-fix-auth",
            "agent/issue-",
            tracker_backend="jira",
            jira_project_key="PROJ",
        )
        == "PROJ-42"
    )
    assert (
        extract_linked_issue_id(
            "agent/issue-PROJ-42",
            "agent/issue-",
            tracker_backend="jira",
            jira_project_key="proj",
        )
        == "PROJ-42"
    )
    # Underscore project keys parse (PROJ_1-42 is a legal Jira key).
    assert (
        extract_linked_issue_id(
            "agent/issue-proj_1-42",
            "agent/issue-",
            tracker_backend="jira",
            jira_project_key="PROJ_1",
        )
        == "PROJ_1-42"
    )
    # Strict prefix: an extra `issue-` segment is NOT tolerated when the
    # configured branch prefix lacks it (parity with Linear).
    assert (
        extract_linked_issue_id(
            "agent/issue-PROJ-42",
            "agent/",
            tracker_backend="jira",
            jira_project_key="PROJ",
        )
        is None
    )
    # A different project's branch never matches the configured project key.
    assert (
        extract_linked_issue_id(
            "agent/issue-OTHER-42", "agent/issue-", tracker_backend="jira", jira_project_key="PROJ"
        )
        is None
    )
    # Canonical numbers only: PROJ-0 / PROJ-007 must not silently resolve.
    assert (
        extract_linked_issue_id(
            "agent/issue-proj-007", "agent/issue-", tracker_backend="jira", jira_project_key="PROJ"
        )
        is None
    )
    assert (
        extract_linked_issue_id(
            "agent/issue-PROJ-0", "agent/issue-", tracker_backend="jira", jira_project_key="PROJ"
        )
        is None
    )
    # Non-numeric trailing junk (`-42abc`) is not a tolerated suffix shape.
    assert (
        extract_linked_issue_id(
            "agent/issue-PROJ-42abc",
            "agent/issue-",
            tracker_backend="jira",
            jira_project_key="PROJ",
        )
        is None
    )
    # Branch prefix is matched case-SENSITIVELY (git refs are).
    assert (
        extract_linked_issue_id(
            "AGENT/issue-proj-42", "agent/issue-", tracker_backend="jira", jira_project_key="PROJ"
        )
        is None
    )
    # Empty / whitespace-only project key matches nothing (fail closed,
    # parity with Linear's empty team key).
    assert (
        extract_linked_issue_id(
            "agent/issue-PROJ-42", "agent/issue-", tracker_backend="jira", jira_project_key=""
        )
        is None
    )
    assert (
        extract_linked_issue_id(
            "agent/issue-PROJ-42", "agent/issue-", tracker_backend="jira", jira_project_key="   "
        )
        is None
    )
    # Malformed project keys match nothing (canonical ^[A-Z][A-Z0-9_]*$ only).
    assert (
        extract_linked_issue_id(
            "agent/issue-MY-PROJ-42",
            "agent/issue-",
            tracker_backend="jira",
            jira_project_key="MY-PROJ",
        )
        is None
    )
    assert (
        extract_linked_issue_id(
            "agent/issue-123-42", "agent/issue-", tracker_backend="jira", jira_project_key="123"
        )
        is None
    )


def test_issue_preflight_tracker_client_jira_guards(
    fake_tracker: FakeIssueTrackerClient,
    sample_config: Config,
) -> None:
    """Jira intake enforces the status-category allowlist and the shared label
    guard sequence, keeping `issue_number=None` for string identifiers."""
    jira_config = Config(
        repo=sample_config.repo,
        bots=sample_config.bots,
        labels=sample_config.labels,
        checks=sample_config.checks,
        limits=sample_config.limits,
        security=sample_config.security,
        agent=sample_config.agent,
        hitl=sample_config.hitl,
        tracker=TrackerConfig(backend="jira"),
        jira=JiraConfig(project_key="PROJ", worker_author_id="acct-123"),
    )
    # "new" is in the DEFAULT intake allowlist -> proceeds, string identity.
    fake_tracker.issues["PROJ-42"] = make_tracker_issue(
        "PROJ-42",
        state_name="To Do",
        state_type="new",
        is_open=True,
        labels=("Ready for work",),
    )
    res_ok = check_issue_preflight(fake_tracker, "org/repo", "PROJ-42", jira_config)
    assert res_ok.proceed is True
    assert res_ok.issue_id == "PROJ-42"
    assert res_ok.issue_number is None
    assert res_ok.to_dict()["issue_number"] is None
    assert res_ok.to_dict()["issue_id"] == "PROJ-42"

    # "indeterminate" is excluded from the default allowlist -> blocked; the
    # issue is open, so this is the state-category guard (after is_open,
    # before label guards).
    fake_tracker.issues["PROJ-43"] = make_tracker_issue(
        "PROJ-43",
        state_name="Waiting",
        state_type="indeterminate",
        is_open=True,
        labels=("Ready for work",),
    )
    res_indeterminate = check_issue_preflight(fake_tracker, "org/repo", "PROJ-43", jira_config)
    assert res_indeterminate.proceed is False
    assert res_indeterminate.reason == "disallowed_state_type:indeterminate"

    # Operators can re-allow indeterminate states explicitly via config.
    override_config = Config(
        repo=sample_config.repo,
        bots=sample_config.bots,
        labels=sample_config.labels,
        checks=sample_config.checks,
        limits=sample_config.limits,
        security=sample_config.security,
        agent=sample_config.agent,
        hitl=sample_config.hitl,
        tracker=TrackerConfig(backend="jira"),
        jira=JiraConfig(
            project_key="PROJ",
            worker_author_id="acct-123",
            intake_allowed_state_categories=("new", "indeterminate"),
        ),
    )
    res_override = check_issue_preflight(fake_tracker, "org/repo", "PROJ-43", override_config)
    assert res_override.proceed is True

    # Done (not open) -> blocked with the state name in the reason.
    fake_tracker.issues["PROJ-44"] = make_tracker_issue(
        "PROJ-44",
        state_name="Done",
        state_type="done",
        is_open=False,
        labels=("Ready for work",),
    )
    res_not_open = check_issue_preflight(fake_tracker, "org/repo", "PROJ-44", jira_config)
    assert res_not_open.proceed is False
    assert res_not_open.reason == "issue_not_open:Done"

    # Missing ready label, needs-human, container, workflow-changes (label order).
    fake_tracker.issues["PROJ-45"] = make_tracker_issue(
        "PROJ-45", state_type="new", is_open=True, labels=()
    )
    assert check_issue_preflight(fake_tracker, "org/repo", "PROJ-45", jira_config).reason == (
        "missing_label:Ready for work"
    )

    fake_tracker.issues["PROJ-46"] = make_tracker_issue(
        "PROJ-46", state_type="new", is_open=True, labels=("Ready for work", "needs-human")
    )
    res_nh = check_issue_preflight(fake_tracker, "org/repo", "PROJ-46", jira_config)
    assert res_nh.reason == "blocked_label:needs-human"

    fake_tracker.issues["PROJ-47"] = make_tracker_issue(
        "PROJ-47", state_type="new", is_open=True, labels=("Ready for work", "epic")
    )
    res_epic = check_issue_preflight(fake_tracker, "org/repo", "PROJ-47", jira_config)
    assert res_epic.needs_container_guidance is True
    assert res_epic.matched_container_labels == ("epic",)

    fake_tracker.issues["PROJ-48"] = make_tracker_issue(
        "PROJ-48",
        state_type="new",
        is_open=True,
        labels=("Ready for work", "workflow-changes"),
    )
    res_wf = check_issue_preflight(fake_tracker, "org/repo", "PROJ-48", jira_config)
    assert res_wf.reason == "workflow_changes:workflow-changes"

    # Fail closed: not-found and other tracker errors propagate.
    with pytest.raises(TrackerNotFoundError):
        check_issue_preflight(fake_tracker, "org/repo", "PROJ-999", jira_config)
    fake_tracker.issue_errors["PROJ-50"] = TrackerAPIError("network down")
    with pytest.raises(TrackerAPIError):
        check_issue_preflight(fake_tracker, "org/repo", "PROJ-50", jira_config)


def test_issue_preflight_jira_backend_with_raw_github_client_fails_closed(
    fake_client: FakeGitHubClient,
    sample_config: Config,
) -> None:
    """backend=jira + raw GitHubClient must not silently run GitHub label guards."""
    jira_config = Config(
        repo=sample_config.repo,
        bots=sample_config.bots,
        labels=sample_config.labels,
        checks=sample_config.checks,
        limits=sample_config.limits,
        security=sample_config.security,
        agent=sample_config.agent,
        hitl=sample_config.hitl,
        tracker=TrackerConfig(backend="jira"),
        jira=JiraConfig(project_key="PROJ"),
    )
    with pytest.raises(TrackerAPIError, match="jira"):
        check_issue_preflight(fake_client, "org/repo", "PROJ-42", jira_config)


def test_check_issue_preflight_unknown_backend_fails_closed(
    fake_client: FakeGitHubClient,
    fake_tracker: FakeIssueTrackerClient,
    sample_config: Config,
) -> None:
    """A programmatic unknown backend must not fall through to legacy guards."""
    bogus_config = Config(
        repo=sample_config.repo,
        bots=sample_config.bots,
        labels=sample_config.labels,
        tracker=TrackerConfig(backend="gitlab"),
    )
    with pytest.raises(TrackerAPIError, match="Unknown"):
        check_issue_preflight(fake_tracker, "org/repo", "REC-42", bogus_config)


def test_pr_preflight_jira_linked_issue_via_tracker_client(
    fake_client: FakeGitHubClient,
    fake_tracker: FakeIssueTrackerClient,
    sample_config: Config,
) -> None:
    jira_config = Config(
        repo=sample_config.repo,
        bots=sample_config.bots,
        labels=sample_config.labels,
        checks=sample_config.checks,
        limits=sample_config.limits,
        security=sample_config.security,
        agent=sample_config.agent,
        hitl=sample_config.hitl,
        tracker=TrackerConfig(backend="jira"),
        jira=JiraConfig(project_key="PROJ", worker_author_id="acct-123"),
    )
    fake_client.prs[60] = {
        "number": 60,
        "state": "open",
        "labels": [{"name": "ai-pr"}],
        "head": {"ref": "agent/issue-proj-99", "sha": "sha", "repo": {"full_name": "org/repo"}},
        "base": {"ref": "main", "repo": {"full_name": "org/repo"}},
    }

    # Resolves the linked Jira issue: string identity, no numeric number.
    fake_tracker.issues["PROJ-99"] = make_tracker_issue(
        "PROJ-99", state_type="new", is_open=True, labels=()
    )
    res_ok = check_pr_preflight(
        fake_client, "org/repo", 60, jira_config, tracker_client=fake_tracker
    )
    assert res_ok.proceed is True
    assert res_ok.linked_issue_id == "PROJ-99"
    assert res_ok.linked_issue_number is None

    # workflow-changes on the Jira issue -> hard block + escalate.
    fake_tracker.issues["PROJ-99"] = make_tracker_issue(
        "PROJ-99", state_type="new", is_open=True, labels=("workflow-changes",)
    )
    res_wf = check_pr_preflight(
        fake_client, "org/repo", 60, jira_config, tracker_client=fake_tracker
    )
    assert res_wf.proceed is False
    assert res_wf.escalate is True
    assert res_wf.linked_issue_id == "PROJ-99"
    assert res_wf.linked_issue_number is None

    # needs-human on the Jira issue -> silent block.
    fake_tracker.issues["PROJ-99"] = make_tracker_issue(
        "PROJ-99", state_type="new", is_open=True, labels=("needs-human",)
    )
    res_nh = check_pr_preflight(
        fake_client, "org/repo", 60, jira_config, tracker_client=fake_tracker
    )
    assert res_nh.blocked is True
    assert res_nh.escalate is False
    assert "linked_issue_blocked:PROJ-99" in res_nh.reason

    # Terminal labels on the PR itself still preserve the linked Jira issue
    # fields on both early returns (REC-69).
    fake_tracker.issues["PROJ-99"] = make_tracker_issue(
        "PROJ-99", state_type="new", is_open=True, labels=("In Progress",)
    )
    fake_client.prs[63] = {
        "number": 63,
        "state": "open",
        "labels": [{"name": "ai-pr"}, {"name": "needs-human"}],
        "head": {"ref": "agent/issue-proj-99", "sha": "sha", "repo": {"full_name": "org/repo"}},
        "base": {"ref": "main", "repo": {"full_name": "org/repo"}},
    }
    fake_client.prs[64] = {
        "number": 64,
        "state": "open",
        "labels": [{"name": "ai-pr"}, {"name": "ai-approved"}],
        "head": {"ref": "agent/issue-proj-99", "sha": "sha", "repo": {"full_name": "org/repo"}},
        "base": {"ref": "main", "repo": {"full_name": "org/repo"}},
    }
    res_blocked_nh = check_pr_preflight(
        fake_client, "org/repo", 63, jira_config, tracker_client=fake_tracker
    )
    assert res_blocked_nh.proceed is False
    assert res_blocked_nh.blocked is True
    assert res_blocked_nh.escalate is False
    assert res_blocked_nh.reason == "blocked_label:needs-human"
    assert res_blocked_nh.linked_issue_id == "PROJ-99"
    assert res_blocked_nh.linked_issue_number is None
    assert res_blocked_nh.linked_issue_labels == ("In Progress",)

    res_blocked_approved = check_pr_preflight(
        fake_client, "org/repo", 64, jira_config, tracker_client=fake_tracker
    )
    assert res_blocked_approved.proceed is False
    assert res_blocked_approved.blocked is True
    assert res_blocked_approved.escalate is False
    assert res_blocked_approved.reason == "blocked_label:ai-approved"
    assert res_blocked_approved.linked_issue_id == "PROJ-99"
    assert res_blocked_approved.linked_issue_number is None
    assert res_blocked_approved.linked_issue_labels == ("In Progress",)

    # A PR that itself carries workflow-changes still resolves the linked
    # Jira issue on the early-return path.
    fake_tracker.issues["PROJ-99"] = make_tracker_issue(
        "PROJ-99", state_type="new", is_open=True, labels=()
    )
    fake_client.prs[61] = {
        "number": 61,
        "state": "open",
        "labels": [{"name": "ai-pr"}, {"name": "workflow-changes"}],
        "head": {"ref": "agent/issue-proj-99", "sha": "sha", "repo": {"full_name": "org/repo"}},
        "base": {"ref": "main", "repo": {"full_name": "org/repo"}},
    }
    res_pr_wf = check_pr_preflight(
        fake_client, "org/repo", 61, jira_config, tracker_client=fake_tracker
    )
    assert res_pr_wf.proceed is False
    assert res_pr_wf.escalate is True
    assert res_pr_wf.reason == "workflow_changes_on_pr:workflow-changes"
    assert res_pr_wf.linked_issue_id == "PROJ-99"
    assert res_pr_wf.linked_issue_number is None

    # Deleted Jira issue (not-found) degrades gracefully, clearing the string ID.
    del fake_tracker.issues["PROJ-99"]
    res_deleted = check_pr_preflight(
        fake_client, "org/repo", 60, jira_config, tracker_client=fake_tracker
    )
    assert res_deleted.proceed is True
    assert res_deleted.linked_issue_id is None

    # 404 + terminal PR labels: all three linked-issue fields stay None/().
    res_404_nh = check_pr_preflight(
        fake_client, "org/repo", 63, jira_config, tracker_client=fake_tracker
    )
    assert res_404_nh.reason == "blocked_label:needs-human"
    assert res_404_nh.linked_issue_id is None
    assert res_404_nh.linked_issue_number is None
    assert res_404_nh.linked_issue_labels == ()
    res_404_approved = check_pr_preflight(
        fake_client, "org/repo", 64, jira_config, tracker_client=fake_tracker
    )
    assert res_404_approved.reason == "blocked_label:ai-approved"
    assert res_404_approved.linked_issue_id is None
    assert res_404_approved.linked_issue_number is None
    assert res_404_approved.linked_issue_labels == ()

    # A non-agent-branch PR carrying a terminal label also keeps the linked
    # issue fields empty — nothing to resolve, nothing to drop.
    fake_client.prs[65] = {
        "number": 65,
        "state": "open",
        "labels": [{"name": "ai-pr"}, {"name": "needs-human"}],
        "head": {"ref": "feature/other", "sha": "sha", "repo": {"full_name": "org/repo"}},
        "base": {"ref": "main", "repo": {"full_name": "org/repo"}},
    }
    res_no_branch_nh = check_pr_preflight(
        fake_client, "org/repo", 65, jira_config, tracker_client=fake_tracker
    )
    assert res_no_branch_nh.reason == "blocked_label:needs-human"
    assert res_no_branch_nh.linked_issue_id is None
    assert res_no_branch_nh.linked_issue_number is None
    assert res_no_branch_nh.linked_issue_labels == ()

    # Non-not-found tracker errors propagate fail-closed — including the
    # client's cross-project `JiraAPIError`, which must never be swallowed as
    # a deleted linked issue.
    fake_tracker.issue_errors["PROJ-99"] = JiraAPIError(
        "Jira issue 'PROJ-99' belongs to project 'OTHER', not 'PROJ'; refusing cross-project access"
    )
    with pytest.raises(JiraAPIError):
        check_pr_preflight(fake_client, "org/repo", 60, jira_config, tracker_client=fake_tracker)
    fake_tracker.issue_errors["PROJ-99"] = TrackerAPIError("network down")
    with pytest.raises(TrackerAPIError):
        check_pr_preflight(fake_client, "org/repo", 60, jira_config, tracker_client=fake_tracker)

    # A Jira-linked branch WITHOUT tracker_client fails closed: skipping the
    # linked-issue guards silently would open the exact TOCTOU hole they close.
    fake_tracker.issue_errors.clear()
    fake_tracker.issues["PROJ-99"] = make_tracker_issue(
        "PROJ-99", state_type="new", is_open=True, labels=("workflow-changes",)
    )
    with pytest.raises(TrackerAPIError, match="jira"):
        check_pr_preflight(fake_client, "org/repo", 60, jira_config)

    # Unrelated project-key branches never trigger tracker lookups (project-key
    # scoping).
    fake_client.prs[62] = {
        "number": 62,
        "state": "open",
        "labels": [{"name": "ai-pr"}],
        "head": {"ref": "agent/issue-OTHER-99", "sha": "sha", "repo": {"full_name": "org/repo"}},
        "base": {"ref": "main", "repo": {"full_name": "org/repo"}},
    }
    res_unrelated = check_pr_preflight(fake_client, "org/repo", 62, jira_config)
    assert res_unrelated.proceed is True


def test_pr_preflight_unknown_backend_fails_closed(
    fake_client: FakeGitHubClient,
    sample_config: Config,
) -> None:
    """A programmatic unknown backend must not fall through to legacy guards."""
    bogus_config = Config(
        repo=sample_config.repo,
        bots=sample_config.bots,
        labels=sample_config.labels,
        tracker=TrackerConfig(backend="gitlab"),
    )
    fake_client.prs[63] = {
        "number": 63,
        "state": "open",
        "labels": [{"name": "ai-pr"}],
        "head": {"ref": "agent/issue-99", "sha": "sha", "repo": {"full_name": "org/repo"}},
        "base": {"ref": "main", "repo": {"full_name": "org/repo"}},
    }
    with pytest.raises(TrackerAPIError, match="Unknown"):
        check_pr_preflight(fake_client, "org/repo", 63, bogus_config)


# ---------------------------------------------------------------------------
# [pr_admission] policy (REC-99)
# ---------------------------------------------------------------------------


def _admission_pr(
    *labels: str,
    author: str | None = "octocat",
    draft: bool = False,
    head_repo: str | None = "org/repo",
    ref: str = "feature/x",
) -> dict[str, object]:
    return {
        "number": 1,
        "state": "open",
        "draft": draft,
        "user": {"login": author} if author is not None else None,
        "labels": [{"name": label} for label in labels],
        "head": {
            "ref": ref,
            "sha": "sha-1",
            "repo": {"full_name": head_repo} if head_repo is not None else None,
        },
        "base": {"ref": "main", "repo": {"full_name": "org/repo"}},
    }


LABEL_MODE = PrAdmissionConfig()
AUTHORS_MODE = PrAdmissionConfig(mode="authors", allowed_authors=("Copilot", "claude[bot]"))
SAME_REPO_MODE = PrAdmissionConfig(mode="same_repo")
ALL_MODES = (LABEL_MODE, AUTHORS_MODE, SAME_REPO_MODE)


@pytest.mark.parametrize(
    ("policy", "pr", "reason"),
    [
        (LABEL_MODE, _admission_pr("ai-pr"), "ok"),
        (LABEL_MODE, _admission_pr(author="Copilot"), "missing_label:ai-pr"),
        (AUTHORS_MODE, _admission_pr("ai-pr"), "ok"),
        (AUTHORS_MODE, _admission_pr(author="copilot"), "ok"),
        (AUTHORS_MODE, _admission_pr(author="Claude[bot]"), "ok"),
        (AUTHORS_MODE, _admission_pr(author="claude"), "author_not_allowed:claude"),
        (AUTHORS_MODE, _admission_pr(author=None), "author_not_allowed:unknown"),
        (AUTHORS_MODE, _admission_pr(author=""), "author_not_allowed:unknown"),
        (SAME_REPO_MODE, _admission_pr(), "ok"),
        (SAME_REPO_MODE, _admission_pr(author="Dependabot[bot]"), "dependency_bot:Dependabot[bot]"),
        (SAME_REPO_MODE, _admission_pr(author="renovate[bot]"), "dependency_bot:renovate[bot]"),
        (SAME_REPO_MODE, _admission_pr("ai-pr", author="dependabot[bot]"), "ok"),
        # A mode that bypassed parse_config must not admit unlabelled PRs.
        (PrAdmissionConfig(mode="bogus"), _admission_pr(), "missing_label:ai-pr"),
    ],
)
def test_admission_modes(
    sample_config: Config, policy: PrAdmissionConfig, pr: dict[str, object], reason: str
) -> None:
    result = is_pr_admitted(pr, replace(sample_config, pr_admission=policy), "org/repo")
    assert (result.admitted, result.reason) == (reason == "ok", reason)


@pytest.mark.parametrize("policy", ALL_MODES, ids=lambda p: p.mode)
def test_admission_checks_shared_by_every_mode(
    sample_config: Config, policy: PrAdmissionConfig
) -> None:
    config = replace(sample_config, pr_admission=replace(policy, exclude_labels=("wip",)))

    def reason(pr: dict[str, object], cfg: Config = config) -> str:
        return is_pr_admitted(pr, cfg, "org/repo").reason

    assert reason(_admission_pr("ai-pr", "wip")) == "excluded_label:wip"
    assert reason(_admission_pr("ai-pr", "WIP")) == "excluded_label:wip"
    upper = replace(config, pr_admission=replace(policy, exclude_labels=("WIP",)))
    assert reason(_admission_pr("ai-pr", "wip"), upper) == "excluded_label:WIP"
    assert (
        reason(_admission_pr("ai-pr", author="CI-Reviewer[bot]"))
        == "author_is_reviewer:CI-Reviewer[bot]"
    )

    draft = _admission_pr("ai-pr", draft=True)
    assert reason(draft) == "pr_is_draft"
    with_drafts = replace(config, pr_admission=replace(policy, include_drafts=True))
    assert reason(draft, with_drafts) == "ok"

    allow_forks = replace(config, repo=replace(config.repo, allow_fork_prs=True))
    for head_repo in ("attacker/repo", None):
        fork = _admission_pr("ai-pr", head_repo=head_repo)
        assert reason(fork) == "fork_pr_disallowed"
        assert reason(fork, allow_forks) == "ok"


@pytest.mark.parametrize(
    ("pr", "is_fork"),
    [
        (_admission_pr("workflow-changes", ref="agent/issue-42"), False),
        (_admission_pr("ai-pr", "workflow-changes", draft=True, ref="agent/issue-42"), False),
        (
            _admission_pr("ai-pr", draft=True, head_repo="attacker/repo", ref="agent/issue-42"),
            True,
        ),
        (_admission_pr("ai-pr", "workflow-changes", "wip", ref="agent/issue-42"), False),
    ],
)
def test_pr_preflight_rejects_before_escalation_and_linked_issue_lookup(
    fake_client: FakeGitHubClient,
    sample_config: Config,
    pr: dict[str, object],
    is_fork: bool,
) -> None:
    config = replace(sample_config, pr_admission=PrAdmissionConfig(exclude_labels=("wip",)))
    fake_client.prs[1] = pr
    # Any linked-issue lookup would raise.
    fake_client.errors["get_issue"] = AssertionError("linked issue must not be fetched")

    res = check_pr_preflight(fake_client, "org/repo", 1, config)

    assert (res.proceed, res.blocked, res.escalate) == (False, True, False)
    assert res.reason == is_pr_admitted(pr, config, "org/repo").reason
    assert (res.head_ref, res.head_sha, res.is_fork) == ("agent/issue-42", "sha-1", is_fork)


@pytest.mark.parametrize("through_adapter", [False, True])
@pytest.mark.parametrize(
    ("labels", "reason"),
    [
        (["ready for work"], "ok"),
        (["READY FOR WORK", "Needs-Human"], "blocked_label:needs-human"),
        (["Ready for work", "Epic"], "container_issue:epic"),
        (["Ready for work", "Workflow-Changes"], "workflow_changes:workflow-changes"),
        (["Ready for work", "Epics"], "ok"),
    ],
)
def test_case_of_github_issue_labels_does_not_matter(
    fake_client: FakeGitHubClient,
    sample_config: Config,
    labels: list[str],
    reason: str,
    through_adapter: bool,
) -> None:
    """GitHub has one label per name, whatever its case, and `if:` ignores case too."""
    fake_client.issues[1] = {
        "number": 1,
        "state": "open",
        "labels": [{"name": label} for label in labels],
    }
    client = (
        create_issue_tracker(sample_config, github_client=fake_client, repo="org/repo")
        if through_adapter
        else fake_client
    )
    result = check_issue_preflight(client, "org/repo", 1, sample_config)
    assert (result.reason, result.proceed) == (reason, reason == "ok")


def test_case_of_jira_labels_matters(sample_config: Config) -> None:
    """Removing `ready-for-work` would leave `Ready-For-Work` on, and W1 would start again."""
    config = replace(
        sample_config,
        labels=replace(sample_config.labels, ready_for_work="ready-for-work"),
        tracker=TrackerConfig(backend="jira"),
        jira=JiraConfig(base_url="https://acme.atlassian.net", project_key="PROJ"),
    )
    issue = make_tracker_issue("PROJ-1", state_type="new", labels=("Ready-For-Work",))
    client = FakeIssueTrackerClient(issues={"PROJ-1": issue})
    result = check_issue_preflight(client, "org/repo", "PROJ-1", config)
    assert result.reason == "missing_label:ready-for-work"


@pytest.mark.parametrize(
    ("labels", "reason"),
    [
        (["AI-PR"], "ok"),
        (["ai-pr", "Needs-Human"], "blocked_label:needs-human"),
        (["ai-pr", "AI-Approved"], "blocked_label:ai-approved"),
    ],
)
def test_case_of_pr_labels_does_not_matter(
    fake_client: FakeGitHubClient, sample_config: Config, labels: list[str], reason: str
) -> None:
    fake_client.prs[1] = _admission_pr(*labels)
    result = check_pr_preflight(fake_client, "org/repo", 1, sample_config)
    assert (result.reason, result.proceed) == (reason, reason == "ok")


@pytest.mark.parametrize("on_github", ["same", "Same"])
@pytest.mark.parametrize(
    ("roles", "issue_reason", "pr_reason"),
    [
        ({"needs_human": "same", "container_labels": ("Same",)}, "blocked_label", "blocked_label"),
        ({"approved": "same", "container_labels": ("Same",)}, "container_issue", "blocked_label"),
        ({"needs_human": "same", "approved": "Same"}, "blocked_label", "blocked_label"),
        (
            {"workflow_changes": "same", "review_pending": "Same"},
            "workflow_changes",
            "workflow_changes_on_pr",
        ),
    ],
)
def test_no_role_is_lost_if_names_differ_only_in_case(
    fake_client: FakeGitHubClient,
    sample_config: Config,
    roles: dict[str, object],
    issue_reason: str,
    pr_reason: str,
    on_github: str,
) -> None:
    config = replace(sample_config, labels=replace(sample_config.labels, **roles))
    names = [{"name": "Ready for work"}, {"name": on_github}]
    fake_client.issues[1] = {"number": 1, "state": "open", "labels": names}
    fake_client.prs[1] = _admission_pr("ai-pr", on_github)
    issue = check_issue_preflight(fake_client, "org/repo", 1, config)
    pr = check_pr_preflight(fake_client, "org/repo", 1, config)
    assert (issue.proceed, issue.reason.split(":")[0]) == (False, issue_reason)
    assert (pr.proceed, pr.reason.split(":")[0]) == (False, pr_reason)


def test_case_of_labels_on_the_linked_issue_does_not_matter(
    fake_client: FakeGitHubClient, sample_config: Config
) -> None:
    fake_client.prs[1] = _admission_pr("ai-pr", ref="agent/issue-42")
    fake_client.issues[42] = {"number": 42, "state": "open", "labels": [{"name": "Needs-Human"}]}
    assert not check_pr_preflight(fake_client, "org/repo", 1, sample_config).proceed


def _labeled(label: str, actor: str | None, event: str = "labeled") -> dict[str, object]:
    return {
        "event": event,
        "label": {"name": label},
        "actor": {"login": actor} if actor is not None else None,
    }


@pytest.mark.parametrize(
    ("events", "fixes_allowed"),
    [
        ([_labeled("ai-pr", "octocat")], True),
        ([_labeled("ai-pr", "ci-worker[bot]")], True),
        ([_labeled("ai-pr", "CI-Reviewer[bot]")], False),
        ([_labeled("AI-PR", "octocat")], True),
        ([_labeled("ai-pr", "octocat"), _labeled("AI-PR", "ci-reviewer[bot]")], False),
        ([_labeled("ai-pr", "octocat"), _labeled("ai-pr", "ci-reviewer[bot]")], False),
        ([_labeled("ai-pr", "ci-reviewer[bot]"), _labeled("ai-pr", "octocat")], True),
        # Other events say nothing about who opted the PR in.
        ([_labeled("ai-pr", "ci-reviewer[bot]"), _labeled("bug", "octocat")], False),
        ([_labeled("ai-pr", "ci-reviewer[bot]"), _labeled("ai-pr", "me", "unlabeled")], False),
        ([_labeled("ai-pr", None)], False),
        ([], False),
    ],
)
def test_reviewer_cannot_opt_a_pr_into_fixes(
    fake_client: FakeGitHubClient,
    sample_config: Config,
    events: list[dict[str, object]],
    fixes_allowed: bool,
) -> None:
    """In `same_repo` mode the reviewer reads untrusted PRs with a token that can label."""
    config = replace(sample_config, pr_admission=SAME_REPO_MODE)
    fake_client.prs[1] = _admission_pr("ai-pr")
    fake_client.issue_events[1] = events
    result = check_pr_preflight(fake_client, "org/repo", 1, config)
    assert (result.proceed, result.fixes_allowed) == (True, fixes_allowed)

    fake_client.errors["list_issue_events"] = GitHubAPIError("boom", status_code=500)
    with pytest.raises(GitHubAPIError):
        check_pr_preflight(fake_client, "org/repo", 1, config)
    # The other modes review only PRs that were already opted in.
    assert check_pr_preflight(fake_client, "org/repo", 1, sample_config).fixes_allowed is True


@pytest.mark.parametrize(
    ("policy", "pr", "admitted", "fixes_allowed"),
    [
        (LABEL_MODE, _admission_pr("ai-pr"), True, True),
        (LABEL_MODE, _admission_pr(), False, False),
        (AUTHORS_MODE, _admission_pr("ai-pr"), True, True),
        (AUTHORS_MODE, _admission_pr(author="Copilot"), True, True),
        (SAME_REPO_MODE, _admission_pr("ai-pr"), True, True),
        (SAME_REPO_MODE, _admission_pr(), True, False),
        (SAME_REPO_MODE, _admission_pr(author="dependabot[bot]"), False, False),
        (SAME_REPO_MODE, _admission_pr("ai-pr", draft=True), False, False),
    ],
)
def test_pr_preflight_allows_fixes_only_on_prs_that_opted_in(
    fake_client: FakeGitHubClient,
    sample_config: Config,
    policy: PrAdmissionConfig,
    pr: dict[str, object],
    admitted: bool,
    fixes_allowed: bool,
) -> None:
    """REC-102: `same_repo` reviews every PR but does not invite commits to them."""
    config = replace(sample_config, pr_admission=policy)
    fake_client.issue_events[1] = [_labeled("ai-pr", "octocat")]

    def flags(*extra: str) -> tuple[bool, object, object]:
        labels = [*pr["labels"], *({"name": name} for name in extra)]  # type: ignore[misc]
        fake_client.prs[1] = {**pr, "labels": labels}
        result = check_pr_preflight(fake_client, "org/repo", 1, config)
        out = result.to_dict()
        return result.proceed, out["admitted"], out["fixes_allowed"]

    assert flags() == (admitted, admitted, fixes_allowed)
    # A blocked PR still reports how it was admitted (W4 and W5 read it).
    for label in ("needs-human", "ai-approved", "workflow-changes"):
        assert flags(label) == (False, admitted, fixes_allowed)


@pytest.mark.parametrize("with_tracker", [False, True])
@pytest.mark.parametrize("label", ["workflow-changes", "needs-human"])
def test_pr_preflight_blocked_by_linked_issue_reports_admission(
    fake_client: FakeGitHubClient, sample_config: Config, label: str, with_tracker: bool
) -> None:
    """W4 ignores blocked approvals on PRs that preflight does not report as admitted."""
    fake_client.prs[1] = _admission_pr("ai-pr", ref="agent/issue-42")
    fake_client.issues[42] = {"number": 42, "state": "open", "labels": [{"name": label}]}
    tracker = FakeIssueTrackerClient()
    tracker.issues["42"] = make_tracker_issue("42", labels=(label,))
    result = check_pr_preflight(
        fake_client,
        "org/repo",
        1,
        sample_config,
        tracker_client=tracker if with_tracker else None,
    )
    assert "issue" in result.reason
    assert (result.proceed, result.admitted, result.fixes_allowed) == (False, True, True)
