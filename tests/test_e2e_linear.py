"""Cross-module end-to-end offline state-machine tests for the Linear backend (REC-34).

Per-module unit tests live in `test_linear.py` / `test_tracker.py` /
`test_preflight.py` / `test_mirroring.py` / `test_watchdog.py` / `test_cli.py`;
this file chains the full GitHub-PR + Linear-issue journey over the in-memory
fakes, mirroring what the workflows execute:

    W1 `preflight-issue` → W1 claim → `decide-pr-body` (spoofing guard) →
    W1 post-PR claim mirror → W2–W5 `preflight-pr` cross-tracker guards →
    `tracker-mirror-outcome` → W6 watchdog flag-only sync → orphan sweep.

The regression invariant verified at every stage: outcome mirroring NEVER
re-applies the intake `ready_for_work` label (an outcome mirror that did would
re-qualify a claimed issue for the scheduled poller) and never removes a
label. Across the whole journey the label is re-applied exactly once by the
system's sanctioned paths — the W6 orphan sweep's explicit re-queue of a
stranded claim (the stage-2 re-add is a modeled external writer, immediately
re-removed and blocked by the state filter).
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime

from recursion_foundry_ci.config import Config, LinearConfig, TrackerConfig
from recursion_foundry_ci.markers import (
    MARKER_DEFERRED_WORKFLOWS,
    MARKER_MIRROR_APPROVED,
    MARKER_MIRROR_NEEDS_HUMAN,
    MARKER_WATCHDOG_FLAGGED,
)
from recursion_foundry_ci.mirroring import mirror_tracker_outcome
from recursion_foundry_ci.preflight import check_issue_preflight, check_pr_preflight
from recursion_foundry_ci.recovery import decide_pr_body
from recursion_foundry_ci.watchdog import run_orphan_sweep, run_watchdog_scan
from tests.conftest import FakeGitHubClient, FakeIssueTrackerClient, make_tracker_issue

NOW = datetime(2026, 10, 10, 12, 0, 0, tzinfo=UTC)
OLD_TS = "2026-10-10T06:00:00Z"  # 6h ago (> 180 min grace window)
REPO = "org/repo"


def _linear_config(sample_config: Config) -> Config:
    return replace(
        sample_config,
        # mirror_pr_lifecycle=True: the E2E approved-outcome mirror tests
        # exercise the real mirror; the mirror_disabled default is covered
        # in test_mirroring/test_cli (REC-79).
        tracker=TrackerConfig(backend="linear", mirror_pr_lifecycle=True),
        linear=LinearConfig(
            team_key="REC",
            worker_author_name="rf-ci-worker",
            state_in_progress="In Progress",
            state_in_review="In Review",
            state_needs_human="Needs Human",
            state_ready="Backlog",
        ),
    )


def _tracker_with_state_model() -> FakeIssueTrackerClient:
    """Fake tracker whose `state_types` model a real Linear workspace: setting
    a state moves its *type*, exactly like `UrllibLinearClient`."""
    tracker = FakeIssueTrackerClient()
    tracker.state_types = {
        "Todo": "unstarted",
        "Backlog": "backlog",
        "In Progress": "started",
        "In Review": "started",
        "Needs Human": "started",
    }
    return tracker


def _seed_stuck_pr(gh: FakeGitHubClient, pr_number: int, ident: str = "REC-43") -> None:
    """Seed a stuck `ai-pr` PR: changes-requested verdict, zero recent activity."""
    gh.prs[pr_number] = {
        "number": pr_number,
        "state": "OPEN",
        "head": {
            "ref": f"agent/issue-{ident}",
            "sha": f"sha-{pr_number}",
            "repo": {"full_name": "org/repo"},
        },
        "labels": [{"name": "ai-pr"}],
    }
    gh.reviews[pr_number] = [
        {
            "id": 500 + pr_number,
            "user": {"login": "ci-reviewer[bot]"},
            "state": "CHANGES_REQUESTED",
            "commit_id": f"sha-{pr_number}",
            "submitted_at": OLD_TS,
        }
    ]
    gh.workflow_runs_by_sha[f"sha-{pr_number}"] = []
    gh.workflow_runs_by_branch[f"agent/issue-{ident}"] = []
    gh.check_runs[f"sha-{pr_number}"] = []
    gh.issue_events[pr_number] = []
    gh.comments[pr_number] = []


def test_e2e_linear_escalation_journey_never_reapplies_ready_label(
    fake_client: FakeGitHubClient, sample_config: Config
) -> None:
    """Full W1→W2–W5→W6 journey over one tracker: every stage's mutations are
    asserted, and the intake `ready_for_work` label is re-applied EXACTLY once
    across the whole journey — by the orphan sweep's re-queue, never by an
    outcome mirror."""
    config = _linear_config(sample_config)
    tracker = _tracker_with_state_model()
    tracker.issues["REC-42"] = make_tracker_issue(
        "REC-42",
        title="Add Linear CLI",
        labels=("Ready for work",),
        state_name="Todo",
        state_type="unstarted",
    )

    # --- Stage 1: W1 intake preflight (Linear backend, tracker_client seam).
    pf = check_issue_preflight(tracker, REPO, "REC-42", config)
    assert (pf.proceed, pf.issue_id, pf.issue_number) == (True, "REC-42", None)

    # --- Stage 2: W1 claim (modeled after issue-to-pr.yml's claim step):
    # remove the ready label and move the issue in-progress BEFORE the worker.
    tracker.remove_label("REC-42", config.labels.ready_for_work)
    tracker.set_workflow_state("REC-42", config.linear.state_in_progress)
    assert tracker.removed_labels == [("REC-42", "Ready for work")]
    assert tracker.get_issue("REC-42").state_type == "started"
    # Poller non-recursion: a claimed (started-state) issue must not re-qualify
    # for intake even if the ready label were re-added by a racing writer.
    tracker.add_labels("REC-42", [config.labels.ready_for_work])
    re_pf = check_issue_preflight(tracker, REPO, "REC-42", config)
    assert re_pf.proceed is False
    assert re_pf.reason == "disallowed_state_type:started"
    tracker.remove_label("REC-42", config.labels.ready_for_work)

    # --- Stage 3: W1 PR-body decision with the spoofing guard. A deferred-work
    # marker from any other author is strictly ignored.
    spoofed = [
        {"user": {"login": "mallory@example.com"}, "body": f"{MARKER_DEFERRED_WORKFLOWS}\npwn"}
    ]
    decision = decide_pr_body(
        "REC-42", "success", spoofed, config.linear.worker_author_name, tracker_backend="linear"
    )
    assert decision.closes_issue is True
    assert decision.body.startswith("Closes REC-42.")
    worker_marker = [
        {
            "user": {"login": "rf-ci-worker"},
            "body": f"{MARKER_DEFERRED_WORKFLOWS}\nProtected paths need human edits",
        }
    ]
    decision = decide_pr_body(
        "REC-42",
        "success",
        worker_marker,
        config.linear.worker_author_name,
        tracker_backend="linear",
    )
    assert decision.closes_issue is False
    assert decision.reason == "deferred_workflows_marker"
    assert decision.body.startswith("Part of REC-42.")
    assert "Protected paths need human edits" in decision.body
    # A crashed worker never auto-closes either.
    decision = decide_pr_body(
        "REC-42", "failure", [], config.linear.worker_author_name, tracker_backend="linear"
    )
    assert decision.closes_issue is False
    assert decision.reason == "worker_outcome:failure"

    # --- Stage 4: W1 post-PR claim mirror (modeled after issue-to-pr.yml's
    # safety-net step): in-review state + `ai-pr` claim marker + PR link.
    tracker.set_workflow_state("REC-42", config.linear.state_in_review)
    tracker.add_labels("REC-42", [config.labels.ai_pr])
    tracker.post_issue_comment("REC-42", "PR [#18](https://github.com/org/repo/pull/18)")

    # --- Stage 5: W2 `preflight-pr` — a healthy Linear-linked branch proceeds.
    fake_client.prs[18] = {
        "number": 18,
        "state": "OPEN",
        "labels": [{"name": "ai-pr"}],
        "head": {
            "ref": "agent/issue-REC-42",
            "sha": "sha-18",
            "repo": {"full_name": REPO},
        },
        "base": {"ref": "main", "repo": {"full_name": REPO}},
    }
    pr_pf = check_pr_preflight(fake_client, REPO, 18, config, tracker_client=tracker)
    assert pr_pf.proceed is True
    assert pr_pf.linked_issue_id == "REC-42"
    assert pr_pf.linked_issue_labels == ("ai-pr",)

    # --- Stage 6: cross-tracker escalation. A human parks the Linear issue;
    # the PR loop must pause through `preflight-pr` — silently for needs-human,
    # loudly (escalate) for workflow-changes.
    tracker.add_labels("REC-42", [config.labels.needs_human])
    pr_pf = check_pr_preflight(fake_client, REPO, 18, config, tracker_client=tracker)
    assert pr_pf.proceed is False
    assert (pr_pf.blocked, pr_pf.escalate) == (True, False)
    assert pr_pf.reason == "linked_issue_blocked:REC-42:needs-human"
    tracker.issues["REC-42"] = replace(
        tracker.issues["REC-42"], labels=("ai-pr", "workflow-changes")
    )
    pr_pf = check_pr_preflight(fake_client, REPO, 18, config, tracker_client=tracker)
    assert pr_pf.proceed is False
    assert (pr_pf.blocked, pr_pf.escalate) == (True, True)
    assert pr_pf.reason == "workflow_changes_on_issue:REC-42"
    tracker.issues["REC-42"] = replace(tracker.issues["REC-42"], labels=("ai-pr",))

    # --- Stage 7: W2–W5 escalation mirroring (`tracker-mirror-outcome`).
    mirror_tracker_outcome(
        tracker,
        config,
        issue_id="REC-42",
        outcome="needs-human",
        pr_number=18,
        pr_url=f"https://github.com/{REPO}/pull/18",
        reason="round limit reached",
    )
    assert tracker.added_labels[-1] == ("REC-42", ["needs-human"])
    assert tracker.state_transitions[-1] == ("REC-42", "Needs Human")
    assert tracker.posted_comments[-1][1].startswith(MARKER_MIRROR_NEEDS_HUMAN)

    # --- Stage 8: W6 watchdog flag-only sync. PR 18 is approved at its
    # current head and labelled by W4 (healthy), so only PR 19 flags.
    fake_client.prs[18]["labels"].append({"name": "ai-approved"})
    fake_client.reviews[18] = [
        {
            "id": 400,
            "user": {"login": "ci-reviewer[bot]"},
            "state": "APPROVED",
            "commit_id": "sha-18",
            "submitted_at": OLD_TS,
        }
    ]
    tracker.issues["REC-43"] = make_tracker_issue(
        "REC-43", labels=("ai-pr",), state_name="In Progress"
    )
    _seed_stuck_pr(fake_client, 19, "REC-43")
    report = run_watchdog_scan(
        fake_client, REPO, config, dry_run=False, now=NOW, tracker_client=tracker
    )
    assert report.mutation_errors == 0
    cand19 = next(c for c in report.candidates if c.pr_number == 19)
    assert (cand19.stuck, cand19.linked_issue_id, cand19.tracker_mirror_error) == (
        True,
        "REC-43",
        None,
    )
    cand18 = next(c for c in report.candidates if c.pr_number == 18)
    assert cand18.stuck is False
    assert cand18.reason == "latest_verdict:APPROVED"
    # GitHub-side flag-only escalation on PR 19...
    assert fake_client.added_labels == [(REPO, 19, ["needs-human"])]
    assert fake_client.posted_comments[0][2].startswith(MARKER_WATCHDOG_FLAGGED)
    # ...mirrored add-only onto the linked tracker issue.
    assert tracker.added_labels[-1] == ("REC-43", ["needs-human"])
    assert tracker.state_transitions[-1] == ("REC-43", "Needs Human")

    # --- Stage 9: W6 orphan sweep over `ai_pr`-claimed tracker issues. PRs 18
    # and 19 are open (healthy claims); REC-44 has no PR on its branch and is
    # stranded in a started state -> re-queue with a state reset.
    tracker.issues["REC-44"] = make_tracker_issue(
        "REC-44", labels=("ai-pr",), state_name="In Progress"
    )
    fake_client.graphql_responses = [
        # Iteration order = insertion order: REC-42, REC-43, REC-44.
        {"data": {"repository": {"openPrs": {"totalCount": 1}}}},  # REC-42: PR 18
        {"data": {"repository": {"openPrs": {"totalCount": 1}}}},  # REC-43: PR 19
        {
            "data": {
                "repository": {
                    "openPrs": {"totalCount": 0},
                    "mergedPrs": {"totalCount": 0},
                    "closedPrs": {"totalCount": 0},
                }
            }
        },  # REC-44: stranded
    ]
    sweep = run_orphan_sweep(fake_client, tracker, REPO, config, dry_run=False, now=NOW)
    actions = {c.issue_id: c.action for c in sweep.candidates}
    assert actions == {
        "REC-42": "skip_open_pr",
        "REC-43": "skip_open_pr",
        "REC-44": "requeue",
    }
    requeued = next(c for c in sweep.candidates if c.issue_id == "REC-44")
    assert requeued.state_reset is True
    # The re-queue restores a dispatchable state and re-applies the ready label
    # (the ONE sanctioned re-application), leaving the claim marker removed.
    assert tracker.get_issue("REC-44").state_name == "Backlog"
    assert tracker.get_issue("REC-44").state_type == "backlog"
    assert tracker.get_issue("REC-44").labels == ("Ready for work",)

    # --- Journey-level non-recursion invariant: across the ENTIRE journey the
    # intake label was re-applied only by the stage-2 race probe (modeled
    # writer, immediately re-removed — and blocked by the state filter anyway)
    # and the orphan sweep's sanctioned re-queue; it was removed only by the
    # W1 claim and that probe. No outcome mirror ever touched it.
    ready_adds = [e for e in tracker.added_labels if config.labels.ready_for_work in e[1]]
    assert ready_adds == [
        ("REC-42", ["Ready for work"]),  # stage-2 race probe (re-removed below)
        ("REC-44", ["Ready for work"]),  # orphan-sweep re-queue
    ]
    ready_removes = [r for r in tracker.removed_labels if r[1] == config.labels.ready_for_work]
    assert ready_removes == [("REC-42", "Ready for work")] * 2
    # End-state poller view: only the re-qualified stranded claim is
    # dispatchable — the escalated/approved issues never re-enter intake.
    ready_issues = tracker.list_ready_issues(config.labels.ready_for_work)
    assert [issue.identifier for issue in ready_issues] == ["REC-44"]


def test_e2e_linear_approval_outcome_mirror_never_reapplies_ready_label(
    fake_client: FakeGitHubClient, sample_config: Config
) -> None:
    """W4's approved outcome mirror (`ai-approved` label + optional in-review
    state) must leave the claimed issue poller-invisible: the intake label is
    never re-applied, so the approved issue can never re-enter the loop."""
    config = _linear_config(sample_config)
    tracker = _tracker_with_state_model()
    tracker.issues["REC-42"] = make_tracker_issue(
        "REC-42", labels=("ai-pr",), state_name="In Progress"
    )
    fake_client.prs[18] = {
        "number": 18,
        "state": "OPEN",
        "labels": [{"name": "ai-pr"}],
        "head": {"ref": "agent/issue-REC-42", "sha": "sha-18", "repo": {"full_name": REPO}},
        "base": {"ref": "main", "repo": {"full_name": REPO}},
    }

    result = mirror_tracker_outcome(
        tracker,
        config,
        issue_id="REC-42",
        outcome="approved",
        pr_number=18,
        pr_url=f"https://github.com/{REPO}/pull/18",
    )
    assert result.ok is True
    assert result.added_labels == ("ai-approved",)
    assert result.state_set == "In Review"
    assert tracker.posted_comments[0][1].startswith(MARKER_MIRROR_APPROVED)
    # Add-only: nothing removed, nothing re-qualified.
    assert tracker.removed_labels == []
    assert config.labels.ready_for_work not in tracker.get_issue("REC-42").labels
    assert tracker.list_ready_issues(config.labels.ready_for_work) == []
    # W2–W5 preflight against the linked issue stays unaffected by the mirror
    # (the PR-side `ai-approved` label is the authoritative terminal guard):
    pr_pf = check_pr_preflight(fake_client, REPO, 18, config, tracker_client=tracker)
    assert pr_pf.proceed is True
    assert pr_pf.linked_issue_labels == ("ai-pr", "ai-approved")
    # Re-running the mirror is idempotent: the label/state re-assert but the
    # PR-link comment is marker-gated (posted at most once per outcome).
    mirror_tracker_outcome(tracker, config, issue_id="REC-42", outcome="approved", pr_number=18)
    assert len(tracker.posted_comments) == 1
    assert tracker.removed_labels == []
    assert config.labels.ready_for_work not in tracker.get_issue("REC-42").labels
