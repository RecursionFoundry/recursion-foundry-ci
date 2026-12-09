"""Outcome mirroring from the GitHub PR state machine to the linked tracker issue.

REC-41 (PR 3c): W2/W3/W4/W5 escalations and W4's approval path mirror a
compact outcome to the linked tracker issue (label + optional workflow state
+ PR-link comment) through the backend-agnostic `IssueTrackerClient`.

Design contract:

* **GitHub-backend mirroring is a documented no-op.** The GitHub-side
  escalation already happened in the calling workflow (labels/comments on
  the PR itself); on the default `github` tracker backend there is no
  separate tracker issue to mirror to, so every helper here is a documented
  no-op. Callers can therefore invoke unconditionally, without branching on
  the backend in shell.
* **Backend-dispatched state names.** Workflow-state names and the
  dispatchability vocabulary are resolved from the config section matching
  `[tracker].backend` (`jira` -> `[jira]`, everything else -> `[linear]`)
  by `resolve_tracker_state_config` — the single dispatch point shared with
  the W6 watchdog (watchdog.py), so the two modules can never disagree
  about which state name an outcome maps to.
* **Add-only label policy.** Mirroring NEVER removes a label and NEVER
  re-applies the intake `ready_for_work` label (an outcome mirror that
  re-applied the ready label would re-qualify a claimed issue for the
  poller). The only sanctioned ready-label re-application is the W6 orphan
  sweep's explicit re-qualification path (watchdog.py).
* **Comment idempotency via markers.** Label and state mutations are
  naturally idempotent; the PR-link comment is posted at most once per
  outcome, gated by a dedicated mirror marker counted over existing tracker
  comments. Markers are counted WITHOUT author filtering: posting a marker
  requires tracker write access to the issue, which is a stronger trust
  boundary than authorship on the tracker side (GitHub-side marker counting
  keeps its strict `github-actions[bot]` author filter).
* **Fail-closed on tracker errors.** The helper never swallows
  `TrackerAPIError`; callers choose the policy (best-effort `|| true` in the
  escalation workflows, fail-loud via `mutation_errors` in the watchdog).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from recursion_foundry_ci.config import Config
from recursion_foundry_ci.markers import (
    MARKER_MIRROR_APPROVED,
    MARKER_MIRROR_NEEDS_HUMAN,
    count_marker,
)
from recursion_foundry_ci.tracker import IssueTrackerClient

MIRROR_OUTCOMES = ("needs-human", "approved")

# Control characters never belong in a tracker comment; strip them so a
# hostile `REASON`/`CHECK_DETAILS` env value cannot smuggle markup-adjacent
# bytes into the mirrored body.
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")


class MirrorOutcomeError(ValueError):
    """Raised for invalid mirror arguments (unknown outcome, empty PR ref)."""


@dataclass(frozen=True)
class MirrorOutcomeResult:
    """Outcome of one `tracker-mirror-outcome` invocation."""

    ok: bool
    issue_id: str
    outcome: str
    # Documented no-op reason: "" when mirroring ran, otherwise
    # "no_linked_issue" (empty --issue), "backend_not_linear", or
    # "mirror_disabled" (`[tracker].mirror_pr_lifecycle = false`, REC-79:
    # approved-outcome mirroring delegated to native tracker integrations).
    noop: str = ""
    commented: bool = False
    added_labels: tuple[str, ...] = field(default_factory=tuple)
    state_set: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "issue_id": self.issue_id,
            "outcome": self.outcome,
            "noop": self.noop,
            "commented": self.commented,
            "added_labels": list(self.added_labels),
            "state_set": self.state_set,
        }


def _sanitize_free_text(value: str) -> str:
    return _CONTROL_CHARS_RE.sub("", value).strip()


@dataclass(frozen=True)
class TrackerStateNames:
    """Backend-dispatched workflow-state configuration.

    The single resolution point for mirroring and the W6 watchdog: state
    names and the dispatchability vocabulary come from the config section
    matching `[tracker].backend` (`jira` -> `[jira]`, everything else ->
    `[linear]`; the `github` backend has no tracker issue to mirror to and
    is gated to a documented no-op upstream in the CLI).
    """

    # Config section the names were resolved from (`"jira"` or `"linear"`),
    # for operator-facing reason strings that quote the setting verbatim.
    config_section: str
    state_needs_human: str
    state_in_review: str
    # Dispatchable state the W6 orphan sweep restores on re-qualification
    # (empty = sweep escalates instead of re-queuing non-intake states).
    state_ready: str
    # Dispatchability vocabulary: Linear state *types* or Jira state
    # *categories* (`new` / `indeterminate` / `done`, per the Jira
    # architecture contract §8).
    intake_allowed_states: tuple[str, ...]
    # Vocabulary noun and config setting name for operator-facing strings
    # ("type"/"intake_allowed_state_types" vs "category"/
    # "intake_allowed_state_categories").
    state_type_word: str
    intake_allowed_setting: str


def resolve_tracker_state_config(config: Config) -> TrackerStateNames:
    """Resolve workflow-state names from the section matching the backend."""
    if config.tracker.backend == "jira":
        return TrackerStateNames(
            config_section="jira",
            state_needs_human=config.jira.state_needs_human,
            state_in_review=config.jira.state_in_review,
            state_ready=config.jira.state_ready,
            intake_allowed_states=config.jira.intake_allowed_state_categories,
            state_type_word="category",
            intake_allowed_setting="intake_allowed_state_categories",
        )
    return TrackerStateNames(
        config_section="linear",
        state_needs_human=config.linear.state_needs_human,
        state_in_review=config.linear.state_in_review,
        state_ready=config.linear.state_ready,
        intake_allowed_states=config.linear.intake_allowed_state_types,
        state_type_word="type",
        intake_allowed_setting="intake_allowed_state_types",
    )


def resolve_outcome_config(outcome: str, config: Config) -> tuple[str, str, str]:
    """Map a mirror outcome to `(marker, label, state)` from config.

    The label and state names come from the declarative config so workspace
    naming drift never reaches the mirroring logic, dispatched through
    `resolve_tracker_state_config` on `[tracker].backend`:
    * `needs-human` -> `labels.needs_human` + `<backend>.state_needs_human`
    * `approved`    -> `labels.approved`    + `<backend>.state_in_review`

    An empty state name keeps `set_workflow_state` at its documented no-op
    (config-disabled mapping), never an error.
    """
    outcome = outcome.strip()
    states = resolve_tracker_state_config(config)
    if outcome == "needs-human":
        return (
            MARKER_MIRROR_NEEDS_HUMAN,
            config.labels.needs_human,
            states.state_needs_human,
        )
    if outcome == "approved":
        return (
            MARKER_MIRROR_APPROVED,
            config.labels.approved,
            states.state_in_review,
        )
    raise MirrorOutcomeError(
        f"Unknown --outcome {outcome!r}; expected one of {', '.join(MIRROR_OUTCOMES)}"
    )


def build_mirror_comment(
    *,
    outcome: str,
    marker: str,
    pr_number: int,
    pr_url: str,
    reason: str,
) -> str:
    """Build the marker-first-line mirror comment body.

    The marker MUST stay on the first line: `count_marker` matches anywhere,
    but the first-line convention keeps the marker greppable and mirrors the
    GitHub escalation-comment contract.
    """
    outcome_text = (
        "Needs human attention" if outcome == "needs-human" else "Automated review approved"
    )
    clean_url = _sanitize_free_text(pr_url)
    pr_ref = f"PR [#{pr_number}]({clean_url})" if clean_url else f"PR #{pr_number}"
    lines = [marker, f"{outcome_text}: {pr_ref}."]
    clean_reason = _sanitize_free_text(reason)
    if clean_reason:
        lines.append("")
        lines.append(clean_reason)
    return "\n".join(lines)


def mirror_tracker_outcome(
    tracker: IssueTrackerClient,
    config: Config,
    *,
    issue_id: str,
    outcome: str,
    pr_number: int,
    pr_url: str = "",
    reason: str = "",
) -> MirrorOutcomeResult:
    """Mirror one outcome to `issue_id` through the tracker client.

    Raises `MirrorOutcomeError` for invalid arguments and propagates
    `TrackerAPIError` from the tracker (fail-closed; the caller owns the
    retry/suppress policy).

    With `[tracker].mirror_pr_lifecycle = false` (REC-79), approved-outcome
    mirroring is a documented no-op (`noop="mirror_disabled"`, no tracker
    calls): the routine PR-lifecycle transitions are delegated to the native
    Linear/Jira GitHub integrations. Needs-human escalations always run.
    """
    if not isinstance(issue_id, str) or not issue_id.strip():
        raise MirrorOutcomeError("mirror_tracker_outcome requires a non-empty issue identifier")
    if not isinstance(pr_number, int) or pr_number <= 0:
        raise MirrorOutcomeError(f"PR number must be a positive integer, got {pr_number!r}")
    if outcome.strip() == "approved" and not config.tracker.mirror_pr_lifecycle:
        return MirrorOutcomeResult(
            ok=True,
            issue_id=issue_id,
            outcome="approved",
            noop="mirror_disabled",
        )

    marker, label_name, state_name = resolve_outcome_config(outcome, config)
    body = build_mirror_comment(
        outcome=outcome.strip(),
        marker=marker,
        pr_number=pr_number,
        pr_url=pr_url,
        reason=reason,
    )

    # Add-only mutations: never remove labels (an outcome mirror has no
    # business un-parking anything) and never re-apply the intake label.
    tracker.add_labels(issue_id, [label_name])
    if state_name:
        tracker.set_workflow_state(issue_id, state_name)

    commented = False
    comments = tracker.list_issue_comments(issue_id)
    if count_marker(comments, marker) == 0:
        tracker.post_issue_comment(issue_id, body)
        commented = True

    return MirrorOutcomeResult(
        ok=True,
        issue_id=issue_id,
        outcome=outcome.strip(),
        commented=commented,
        added_labels=(label_name,),
        state_set=state_name,
    )
