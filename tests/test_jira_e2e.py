"""Cross-module end-to-end offline state-machine tests for the Jira backend (REC-59).

Per-module unit tests live in `test_jira.py` (client/ADF/transport/pagination/
scope guards), `test_config.py` (Jira schema), `test_tracker.py` (factory), and
the per-module Jira cases in `test_preflight` / `test_mirroring` /
`test_watchdog` / `test_cli`; this file composes them, chaining the full
GitHub-PR + Jira-issue journey over the same in-memory fakes used by
`test_e2e_linear.py` — plus the REAL `UrllibJiraClient` over an in-memory fake
transport (monkeypatched `client._open`, route-dispatching like
`test_jira.py`'s `_routed_client` pattern), so ADF serialization/extraction
(`text_to_adf` <-> `adf_to_text`) is proven end-to-end rather than bypassed by
the plain-string fake tracker:

    W1 `preflight-issue` -> W1 claim -> `decide-pr-body` (ADF marker
    round-trip + spoofing guard) -> W1 post-PR claim mirror ->
    W2-W5 `preflight-pr` cross-tracker guards -> `tracker-mirror-outcome` ->
    W6 watchdog flag-only sync + orphan sweep.

The regression invariant verified at every stage: outcome mirroring NEVER
re-applies the intake `ready_for_work` label (an outcome mirror that did would
re-qualify a claimed issue for the scheduled poller) and never removes a
label. Across the whole journey the label is re-applied exactly once by the
system's sanctioned paths — the W6 orphan sweep's explicit re-queue of a
stranded claim (the stage-2 re-add is a modeled external writer, immediately
re-removed and blocked by the status-category filter).

All identifiers use the `PROJ-N` grammar; the intake label is a space-free
token (`ready-for-work`) per Jira's label constraint (labels cannot contain
spaces) documented in `.agentic-ci.example.toml` and the README.
"""

from __future__ import annotations

import json
import re
import urllib.parse
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import pytest

from recursion_foundry_ci.config import Config, JiraConfig, TrackerConfig
from recursion_foundry_ci.jira import UrllibJiraClient, adf_to_text, text_to_adf
from recursion_foundry_ci.markers import (
    MARKER_DEFERRED_WORKFLOWS,
    MARKER_MIRROR_APPROVED,
    MARKER_MIRROR_NEEDS_HUMAN,
    MARKER_MIRROR_REQUEUED,
    MARKER_WATCHDOG_FLAGGED,
)
from recursion_foundry_ci.mirroring import mirror_tracker_outcome
from recursion_foundry_ci.preflight import check_issue_preflight, check_pr_preflight
from recursion_foundry_ci.recovery import decide_pr_body
from recursion_foundry_ci.watchdog import run_orphan_sweep, run_watchdog_scan
from tests.conftest import FakeGitHubClient

NOW = datetime(2026, 10, 10, 12, 0, 0, tzinfo=UTC)
OLD_TS = "2026-10-10T06:00:00Z"  # 6h ago (> 180 min grace window)
REPO = "org/repo"

BASE_URL = "https://jira.example.com"
PROJECT_KEY = "PROJ"
EMAIL = "worker@example.com"
TOKEN = "t0ken"
# Stable Atlassian accountId of the API-token identity (realistic form).
WORKER_ACCOUNT_ID = "712020:rfci-worker"
SPOOFED_ACCOUNT_ID = "712020:mallory"
CREATED_TS = "2026-10-10T06:00:00.000+0000"


def _jira_config(sample_config: Config) -> Config:
    """Jira-backend config mirroring `test_e2e_linear._linear_config`: a
    non-empty needs-human state (so the transition path runs) and a
    dispatchable `state_ready` ("To Do", a `new`-category state) for the
    orphan sweep's re-queue. The intake label is space-free per Jira's label
    constraint."""
    return replace(
        sample_config,
        # mirror_pr_lifecycle=True: the E2E approved-outcome mirror tests
        # exercise the real mirror; the mirror_disabled default is covered
        # in test_mirroring/test_cli (REC-79).
        tracker=TrackerConfig(backend="jira", mirror_pr_lifecycle=True),
        jira=JiraConfig(
            base_url=BASE_URL,
            project_key=PROJECT_KEY,
            worker_author_id=WORKER_ACCOUNT_ID,
            state_in_progress="In Progress",
            state_in_review="In Review",
            state_needs_human="Needs Human",
            state_ready="To Do",
        ),
        labels=replace(sample_config.labels, ready_for_work="ready-for-work"),
    )


def _category_for(status_name: str) -> str:
    """Model a real Jira workflow: every state name maps to its category."""
    return {
        "To Do": "new",
        "Backlog": "new",
        "In Progress": "indeterminate",
        "In Review": "indeterminate",
        "Needs Human": "indeterminate",
        "Done": "done",
    }.get(status_name, "indeterminate")


# Realistic Jira workflow transitions: `to.name` targets, like test_jira's
# `_transitions_payload` (the client matches `to.name` first, then `name`).
_TRANSITIONS = [
    {"id": "11", "name": "Go to progress", "to": {"name": "In Progress"}},
    {"id": "21", "name": "Go to review", "to": {"name": "In Review"}},
    {"id": "31", "name": "Escalate", "to": {"name": "Needs Human"}},
    {"id": "41", "name": "Back to To Do", "to": {"name": "To Do"}},
    {"id": "51", "name": "Done", "to": {"name": "Done"}},
]


class _FakeJiraSite:
    """In-memory Jira Cloud REST v3 backend served through a patched `client._open`.

    State mutates exactly like the real service: label adds/removes apply to
    the issue's label list, transitions move the status name (and therefore
    the derived `statusCategory`), and posted comment bodies are STORED AS ADF
    — reads re-flatten through `adf_to_text`, so the E2E journey exercises the
    real ADF round-trip on every comment.
    """

    def __init__(self) -> None:
        self.issues: dict[str, dict[str, Any]] = {}
        self.added_labels: list[tuple[str, list[str]]] = []
        self.removed_labels: list[tuple[str, str]] = []
        self.state_transitions: list[tuple[str, str]] = []
        self.posted_comments: list[tuple[str, str]] = []  # (key, plain-text body)
        self.search_jql_bodies: list[str] = []
        self._next_comment_id = 100

    # -- seeding -----------------------------------------------------------

    def seed_issue(
        self,
        key: str,
        *,
        summary: str = "Issue",
        labels: tuple[str, ...] = (),
        status_name: str = "To Do",
        created: str = CREATED_TS,
    ) -> None:
        self.issues[key] = {
            "id": f"100{len(self.issues) + 1}",
            "summary": summary,
            "status_name": status_name,
            "labels": list(labels),
            "comments": [],
            "created": created,
        }

    def seed_comment(self, key: str, body: str, *, author: str) -> None:
        """Seed a comment posted by an arbitrary identity (e.g. a spoofed
        marker author); stored as ADF like every real comment."""
        self.issues[key]["comments"].append(
            {
                "id": str(self._next_comment_id),
                "author": {"accountId": author},
                "body": text_to_adf(body),
                "created": CREATED_TS,
            }
        )
        self._next_comment_id += 1

    # -- payload rendering ---------------------------------------------------

    def _issue_payload(self, key: str) -> dict[str, Any]:
        issue = self.issues[key]
        return {
            "id": issue["id"],
            "key": key,
            "fields": {
                "summary": issue["summary"],
                "description": text_to_adf("Body of " + key),
                "status": {
                    "name": issue["status_name"],
                    "statusCategory": {"key": _category_for(issue["status_name"])},
                },
                "labels": list(issue["labels"]),
                "project": {"key": PROJECT_KEY},
            },
        }

    # -- request dispatch ------------------------------------------------------

    def handle(self, req: Any) -> Any:
        """Route one request; returns the response body (`None` -> 204)."""
        parsed = urllib.parse.urlsplit(req.full_url)
        route = f"{req.get_method()} {parsed.path}"
        parts = parsed.path.strip("/").split("/")
        # /rest/api/3/issue/{key}[...]
        issue_key = urllib.parse.unquote(parts[4]) if len(parts) > 4 else ""
        if route == "POST /rest/api/3/search/jql":
            body = json.loads(req.data.decode("utf-8"))
            self.search_jql_bodies.append(body["jql"])
            # Honor the JQL server-side (real Jira would): parse the escaped
            # `labels = "..."` literal and the `statusCategory != Done`
            # filter, so client-side re-filtering is not silently masking a
            # non-filtering fake.
            label_match = re.search(r'labels = "((?:\\.|[^"\\])*)"', body["jql"])
            assert label_match is not None, "fake search requires a labels = clause"
            label = label_match.group(1).replace('\\"', '"').replace("\\\\", "\\")
            ordered = sorted(self.issues.items(), key=lambda kv: kv[1]["created"])
            filtered = [
                (key, issue)
                for key, issue in ordered
                if label in issue["labels"] and _category_for(issue["status_name"]) != "done"
            ]
            return {
                "issues": [self._issue_payload(key) for key, _ in filtered],
                "isLast": True,
            }
        if route == f"GET /rest/api/3/issue/{issue_key}":
            return self._issue_payload(issue_key)
        if route == f"PUT /rest/api/3/issue/{issue_key}":
            body = json.loads(req.data.decode("utf-8"))
            ops = body["update"]["labels"]
            labels = self.issues[issue_key]["labels"]
            for op in ops:
                if "add" in op:
                    name = op["add"]
                    self.added_labels.append((issue_key, [name]))
                    if name not in labels:
                        labels.append(name)
                else:
                    name = op["remove"]
                    self.removed_labels.append((issue_key, name))
                    self.issues[issue_key]["labels"] = [
                        existing for existing in labels if existing != name
                    ]
                    labels = self.issues[issue_key]["labels"]
            return None
        if route == f"GET /rest/api/3/issue/{issue_key}/comment":
            comments = self.issues[issue_key]["comments"]
            return {"total": len(comments), "comments": comments, "startAt": 0}
        if route == f"POST /rest/api/3/issue/{issue_key}/comment":
            body = json.loads(req.data.decode("utf-8"))
            comment = {
                "id": str(self._next_comment_id),
                # The API-token identity authors every comment the client
                # posts — exactly the real posting identity.
                "author": {"accountId": WORKER_ACCOUNT_ID},
                "body": body["body"],
                "created": CREATED_TS,
            }
            self._next_comment_id += 1
            self.issues[issue_key]["comments"].append(comment)
            self.posted_comments.append((issue_key, adf_to_text(body["body"])))
            return comment
        if route == f"GET /rest/api/3/issue/{issue_key}/transitions":
            return {"transitions": _TRANSITIONS}
        if route == f"POST /rest/api/3/issue/{issue_key}/transitions":
            body = json.loads(req.data.decode("utf-8"))
            transition_id = body["transition"]["id"]
            transition = next(t for t in _TRANSITIONS if t["id"] == transition_id)
            target = transition["to"]["name"]
            self.issues[issue_key]["status_name"] = target
            self.state_transitions.append((issue_key, target))
            return None
        raise AssertionError(f"Unexpected request: {route} ({req.full_url})")


class _FakeResponse:
    """Context-managed fake transport response (`None` body -> empty 200)."""

    def __init__(self, body: Any) -> None:
        self._bytes = b"" if body is None else json.dumps(body).encode("utf-8")
        self.status = 200

    def read(self) -> bytes:
        return self._bytes

    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, *args: object) -> None:
        return None


@pytest.fixture
def site() -> _FakeJiraSite:
    return _FakeJiraSite()


@pytest.fixture
def jira_client(site: _FakeJiraSite, monkeypatch: pytest.MonkeyPatch) -> UrllibJiraClient:
    """The REAL `UrllibJiraClient` over the fake transport (patched `_open`)."""
    client = UrllibJiraClient(
        email=EMAIL,
        api_token=TOKEN,
        base_url=BASE_URL,
        project_key=PROJECT_KEY,
    )
    monkeypatch.setattr(client, "_open", lambda req: _FakeResponse(site.handle(req)))
    return client


def _seed_stuck_pr(gh: FakeGitHubClient, pr_number: int, ident: str = "PROJ-43") -> None:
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


def test_e2e_jira_full_journey_never_reapplies_ready_label(
    fake_client: FakeGitHubClient,
    sample_config: Config,
    site: _FakeJiraSite,
    jira_client: UrllibJiraClient,
) -> None:
    """Full W1->W2-W5->W6 journey with the real Jira client: every stage's
    mutations are asserted, and the intake `ready-for-work` label is
    re-applied EXACTLY once across the whole journey — by the orphan sweep's
    re-queue, never by an outcome mirror."""
    config = _jira_config(sample_config)
    ready_label = config.labels.ready_for_work

    # --- Stage 1: W1 intake preflight (Jira backend, real UrllibJiraClient).
    site.seed_issue("PROJ-42", labels=(ready_label,), status_name="To Do")
    ready_issues = jira_client.list_ready_issues(ready_label)
    assert [issue.identifier for issue in ready_issues] == ["PROJ-42"]
    # JQL scoping: project-escaped + label-escaped, oldest first.
    jql = site.search_jql_bodies[-1]
    assert f'project = "{PROJECT_KEY}"' in jql
    assert f'labels = "{ready_label}"' in jql
    assert "statusCategory != Done" in jql
    assert "ORDER BY created ASC" in jql
    pf = check_issue_preflight(jira_client, REPO, "PROJ-42", config)
    assert (pf.proceed, pf.issue_id, pf.issue_number) == (True, "PROJ-42", None)

    # --- Stage 2: W1 claim (modeled after issue-to-pr.yml's claim step):
    # remove the ready label and move the issue in-progress BEFORE the worker.
    jira_client.remove_label("PROJ-42", ready_label)
    jira_client.set_workflow_state("PROJ-42", config.jira.state_in_progress)
    assert site.removed_labels == [("PROJ-42", ready_label)]
    issue = jira_client.get_issue("PROJ-42")
    assert issue.state_name == "In Progress"
    assert issue.state_type == "indeterminate"
    # Poller non-recursion: a claimed (non-`new`-category) issue must not
    # re-qualify for intake even if the ready label were re-added by a
    # racing writer.
    jira_client.add_labels("PROJ-42", [ready_label])
    re_pf = check_issue_preflight(jira_client, REPO, "PROJ-42", config)
    assert re_pf.proceed is False
    assert re_pf.reason == "disallowed_state_type:indeterminate"
    jira_client.remove_label("PROJ-42", ready_label)

    # --- Stage 3: W1 PR-body decision — ADF round-trip + spoofing guard.
    # A marker comment from any other accountId is strictly ignored, even
    # after round-tripping through the real ADF serialization/extraction.
    site.seed_comment(
        "PROJ-42",
        f"{MARKER_DEFERRED_WORKFLOWS}\npwn",
        author=SPOOFED_ACCOUNT_ID,
    )
    spoofed_comments = jira_client.list_issue_comments("PROJ-42")
    # The seeded ADF body flattened back to the exact seeded text.
    assert [c["body"] for c in spoofed_comments] == [f"{MARKER_DEFERRED_WORKFLOWS}\npwn"]
    assert [c["user"]["login"] for c in spoofed_comments] == [SPOOFED_ACCOUNT_ID]
    decision = decide_pr_body(
        "PROJ-42",
        "success",
        spoofed_comments,
        config.jira.worker_author_id,
        tracker_backend="jira",
    )
    assert decision.closes_issue is True
    assert decision.body.startswith("Closes PROJ-42.")
    # The worker posts the real marker through the client (ADF), and the
    # round-trip back through `adf_to_text` preserves the marker verbatim.
    worker_body = f"{MARKER_DEFERRED_WORKFLOWS}\nProtected paths need human edits"
    jira_client.post_issue_comment("PROJ-42", worker_body)
    worker_comments = jira_client.list_issue_comments("PROJ-42")
    assert worker_comments[-1]["user"]["login"] == WORKER_ACCOUNT_ID
    assert worker_comments[-1]["body"] == worker_body
    decision = decide_pr_body(
        "PROJ-42",
        "success",
        worker_comments,
        config.jira.worker_author_id,
        tracker_backend="jira",
    )
    assert decision.closes_issue is False
    assert decision.reason == "deferred_workflows_marker"
    assert decision.body.startswith("Part of PROJ-42.")
    assert "Protected paths need human edits" in decision.body
    # A crashed worker never auto-closes either.
    decision = decide_pr_body(
        "PROJ-42", "failure", [], config.jira.worker_author_id, tracker_backend="jira"
    )
    assert decision.closes_issue is False
    assert decision.reason == "worker_outcome:failure"

    # --- Stage 4: W1 post-PR claim mirror (modeled after issue-to-pr.yml's
    # safety-net step): in-review state + `ai-pr` claim marker + PR link.
    jira_client.set_workflow_state("PROJ-42", config.jira.state_in_review)
    jira_client.add_labels("PROJ-42", [config.labels.ai_pr])
    jira_client.post_issue_comment("PROJ-42", "PR [#18](https://github.com/org/repo/pull/18)")

    # --- Stage 5: W2 `preflight-pr` — a healthy Jira-linked branch proceeds.
    fake_client.prs[18] = {
        "number": 18,
        "state": "OPEN",
        "labels": [{"name": "ai-pr"}],
        "head": {
            "ref": "agent/issue-PROJ-42",
            "sha": "sha-18",
            "repo": {"full_name": REPO},
        },
        "base": {"ref": "main", "repo": {"full_name": REPO}},
    }
    pr_pf = check_pr_preflight(fake_client, REPO, 18, config, tracker_client=jira_client)
    assert pr_pf.proceed is True
    assert pr_pf.linked_issue_id == "PROJ-42"
    assert pr_pf.linked_issue_labels == ("ai-pr",)

    # --- Stage 6: cross-tracker escalation. A human parks the Jira issue;
    # the PR loop must pause through `preflight-pr` — silently for
    # needs-human, loudly (escalate) for workflow-changes.
    jira_client.add_labels("PROJ-42", [config.labels.needs_human])
    pr_pf = check_pr_preflight(fake_client, REPO, 18, config, tracker_client=jira_client)
    assert pr_pf.proceed is False
    assert (pr_pf.blocked, pr_pf.escalate) == (True, False)
    assert pr_pf.reason == "linked_issue_blocked:PROJ-42:needs-human"
    site.issues["PROJ-42"]["labels"] = ["ai-pr", "workflow-changes"]
    pr_pf = check_pr_preflight(fake_client, REPO, 18, config, tracker_client=jira_client)
    assert pr_pf.proceed is False
    assert (pr_pf.blocked, pr_pf.escalate) == (True, True)
    assert pr_pf.reason == "workflow_changes_on_issue:PROJ-42"
    site.issues["PROJ-42"]["labels"] = ["ai-pr"]

    # --- Stage 7: W2-W5 escalation mirroring (`tracker-mirror-outcome`) on
    # the REAL Jira client: needs-human label + Needs Human transition +
    # ADF marker comment.
    mirror_tracker_outcome(
        jira_client,
        config,
        issue_id="PROJ-42",
        outcome="needs-human",
        pr_number=18,
        pr_url=f"https://github.com/{REPO}/pull/18",
        reason="round limit reached",
    )
    assert site.added_labels[-1] == ("PROJ-42", ["needs-human"])
    assert site.state_transitions[-1] == ("PROJ-42", "Needs Human")
    last_posted = site.posted_comments[-1]
    assert last_posted[0] == "PROJ-42"
    assert last_posted[1].startswith(MARKER_MIRROR_NEEDS_HUMAN)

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
    site.seed_issue("PROJ-43", labels=("ai-pr",), status_name="In Progress")
    _seed_stuck_pr(fake_client, 19, "PROJ-43")
    report = run_watchdog_scan(
        fake_client,
        REPO,
        config,
        dry_run=False,
        now=NOW,
        tracker_client=jira_client,
    )
    assert report.mutation_errors == 0
    cand19 = next(c for c in report.candidates if c.pr_number == 19)
    assert (cand19.stuck, cand19.linked_issue_id, cand19.tracker_mirror_error) == (
        True,
        "PROJ-43",
        None,
    )
    cand18 = next(c for c in report.candidates if c.pr_number == 18)
    assert cand18.stuck is False
    assert cand18.reason == "latest_verdict:APPROVED"
    # GitHub-side flag-only escalation on PR 19...
    assert fake_client.added_labels == [(REPO, 19, ["needs-human"])]
    assert fake_client.posted_comments[0][2].startswith(MARKER_WATCHDOG_FLAGGED)
    # ...mirrored add-only onto the linked tracker issue (label, state, ADF
    # marker comment — through the real client).
    assert site.added_labels[-1] == ("PROJ-43", ["needs-human"])
    assert site.state_transitions[-1] == ("PROJ-43", "Needs Human")
    assert site.posted_comments[-1][1].startswith(MARKER_MIRROR_NEEDS_HUMAN)

    # --- Stage 9: W6 orphan sweep over `ai_pr`-claimed tracker issues.
    # PROJ-42 and PROJ-43 have open PRs (healthy claims); PROJ-44 is
    # stranded in a started state -> re-queue with a state reset; PROJ-45
    # stranded a SECOND time (requeue marker) -> escalate instead of
    # looping; PROJ-46 already escalated through the mirror channel
    # (needs-human marker, no blocking label — the crash-window shape) ->
    # skip; PROJ-47 carries a blocking label -> skip.
    site.seed_issue("PROJ-44", labels=("ai-pr",), status_name="In Progress")
    site.seed_issue("PROJ-45", labels=("ai-pr",), status_name="In Progress")
    site.seed_comment(
        "PROJ-45",
        f"{MARKER_MIRROR_REQUEUED}\nRe-qualified agent/issue-PROJ-45 once.",
        author=WORKER_ACCOUNT_ID,
    )
    site.seed_issue("PROJ-46", labels=("ai-pr",), status_name="In Progress")
    site.seed_comment(
        "PROJ-46",
        f"{MARKER_MIRROR_NEEDS_HUMAN}\nNeeds human attention: PR #99.",
        author=WORKER_ACCOUNT_ID,
    )
    site.seed_issue(
        "PROJ-47", labels=("ai-pr", config.labels.needs_human), status_name="In Progress"
    )
    fake_client.graphql_responses = [
        # Iteration order = insertion order: PROJ-42..PROJ-47.
        {"data": {"repository": {"openPrs": {"totalCount": 1}}}},  # PROJ-42: PR 18
        {"data": {"repository": {"openPrs": {"totalCount": 1}}}},  # PROJ-43: PR 19
        {  # PROJ-44: stranded
            "data": {
                "repository": {
                    "openPrs": {"totalCount": 0},
                    "mergedPrs": {"totalCount": 0},
                    "closedPrs": {"totalCount": 0},
                }
            }
        },
        {  # PROJ-45: stranded again
            "data": {
                "repository": {
                    "openPrs": {"totalCount": 0},
                    "mergedPrs": {"totalCount": 0},
                    "closedPrs": {"totalCount": 0},
                }
            }
        },
        {  # PROJ-46: crash-window escalation marker
            "data": {
                "repository": {
                    "openPrs": {"totalCount": 0},
                    "mergedPrs": {"totalCount": 0},
                    "closedPrs": {"totalCount": 0},
                }
            }
        },
        {  # PROJ-47: blocking label
            "data": {
                "repository": {
                    "openPrs": {"totalCount": 0},
                    "mergedPrs": {"totalCount": 0},
                    "closedPrs": {"totalCount": 0},
                }
            }
        },
    ]
    sweep = run_orphan_sweep(fake_client, jira_client, REPO, config, dry_run=False, now=NOW)
    actions = {c.issue_id: c.action for c in sweep.candidates}
    assert actions == {
        "PROJ-42": "skip_open_pr",
        "PROJ-43": "skip_open_pr",
        "PROJ-44": "requeue",
        "PROJ-45": "escalate",
        "PROJ-46": "skip_already_escalated",
        "PROJ-47": "skip_blocking_label",
    }
    requeued = next(c for c in sweep.candidates if c.issue_id == "PROJ-44")
    assert requeued.state_reset is True
    # The re-queue restores a dispatchable state (`[jira].state_ready` = a
    # `new`-category state) and re-applies the ready label (the ONE
    # sanctioned re-application), leaving the claim marker removed.
    issue = jira_client.get_issue("PROJ-44")
    assert issue.state_name == "To Do"
    assert issue.state_type == "new"
    assert ready_label in issue.labels
    assert config.labels.ai_pr not in issue.labels
    # The escalated/blocked issues were never re-qualified.
    for escalated in ("PROJ-45", "PROJ-46", "PROJ-47"):
        assert ready_label not in jira_client.get_issue(escalated).labels
        assert config.labels.ai_pr in jira_client.get_issue(escalated).labels

    # --- Journey-level non-recursion invariant: across the ENTIRE journey the
    # intake label was re-applied only by the stage-2 race probe (modeled
    # writer, immediately re-removed — and blocked by the category filter
    # anyway) and the orphan sweep's sanctioned re-queue; it was removed only
    # by the W1 claim and that probe. No outcome mirror ever touched it.
    ready_adds = [e for e in site.added_labels if ready_label in e[1]]
    assert ready_adds == [
        ("PROJ-42", [ready_label]),  # stage-2 race probe (re-removed below)
        ("PROJ-44", [ready_label]),  # orphan-sweep re-queue
    ]
    ready_removes = [r for r in site.removed_labels if r[1] == ready_label]
    assert ready_removes == [("PROJ-42", ready_label)] * 2
    # End-state poller view: only the re-qualified stranded claim is
    # dispatchable — the escalated/claimed issues never re-enter intake.
    ready_issues = jira_client.list_ready_issues(ready_label)
    assert [issue.identifier for issue in ready_issues] == ["PROJ-44"]


def test_e2e_jira_approval_outcome_mirror_idempotent_never_reapplies_ready_label(
    fake_client: FakeGitHubClient,
    sample_config: Config,
    site: _FakeJiraSite,
    jira_client: UrllibJiraClient,
) -> None:
    """W4's approved outcome mirror (`ai-approved` label + in-review state +
    ADF marker comment) must leave the claimed issue poller-invisible: the
    intake label is never re-applied, and the marker comment round-trips
    through ADF byte-identically."""
    config = _jira_config(sample_config)
    site.seed_issue("PROJ-42", labels=("ai-pr",), status_name="In Progress")
    fake_client.prs[18] = {
        "number": 18,
        "state": "OPEN",
        "labels": [{"name": "ai-pr"}],
        "head": {"ref": "agent/issue-PROJ-42", "sha": "sha-18", "repo": {"full_name": REPO}},
        "base": {"ref": "main", "repo": {"full_name": REPO}},
    }

    result = mirror_tracker_outcome(
        jira_client,
        config,
        issue_id="PROJ-42",
        outcome="approved",
        pr_number=18,
        pr_url=f"https://github.com/{REPO}/pull/18",
    )
    assert result.ok is True
    assert result.added_labels == ("ai-approved",)
    assert result.state_set == "In Review"
    assert site.posted_comments[0][1].startswith(MARKER_MIRROR_APPROVED)
    # The mirror comment was serialized as ADF by the client and re-flattened
    # by the fake's read path EXACTLY as posted (round-trip preservation).
    comments = jira_client.list_issue_comments("PROJ-42")
    assert comments[0]["body"] == site.posted_comments[0][1]
    assert comments[0]["user"]["login"] == WORKER_ACCOUNT_ID
    # Add-only: nothing removed, nothing re-qualified.
    assert site.removed_labels == []
    assert config.labels.ready_for_work not in jira_client.get_issue("PROJ-42").labels
    assert jira_client.list_ready_issues(config.labels.ready_for_work) == []
    # W2-W5 preflight against the linked issue stays unaffected by the mirror
    # (the PR-side `ai-approved` label is the authoritative terminal guard):
    pr_pf = check_pr_preflight(fake_client, REPO, 18, config, tracker_client=jira_client)
    assert pr_pf.proceed is True
    assert pr_pf.linked_issue_labels == ("ai-pr", "ai-approved")
    # Re-running the mirror is idempotent: the label/state re-assert but the
    # PR-link comment is marker-gated (posted at most once per outcome).
    mirror_tracker_outcome(
        jira_client, config, issue_id="PROJ-42", outcome="approved", pr_number=18
    )
    assert len(site.posted_comments) == 1
    assert site.removed_labels == []
    assert config.labels.ready_for_work not in jira_client.get_issue("PROJ-42").labels


def test_e2e_jira_list_ready_jql_escapes_label_and_orders_oldest_first(
    site: _FakeJiraSite,
    jira_client: UrllibJiraClient,
) -> None:
    """`tracker-list-ready`'s JQL is project-scoped, escapes the label literal
    (quotes/backslashes), and dispatches oldest-first deterministically."""
    # Insertion order deliberately reversed relative to `created` order; the
    # two-issue labels include a double quote so the JQL escape is load-bearing.
    site.seed_issue("PROJ-7", labels=('weird"label',), created="2026-10-10T08:00:00.000+0000")
    site.seed_issue("PROJ-5", labels=('weird"label',), created="2026-10-10T02:00:00.000+0000")
    issues = jira_client.list_ready_issues('weird"label')
    assert [issue.identifier for issue in issues] == ["PROJ-5", "PROJ-7"]
    jql = site.search_jql_bodies[-1]
    assert f'project = "{PROJECT_KEY}" AND labels = "weird\\"label"' in jql
