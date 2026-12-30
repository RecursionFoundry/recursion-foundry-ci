"""Command-line interface (`rf-ci`) for recursion-foundry-ci."""

from __future__ import annotations

import argparse
import io
import json
import os
import secrets
import sys
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, TextIO

from recursion_foundry_ci.checks import evaluate_checks_live, wait_for_checks
from recursion_foundry_ci.config import (
    DEFAULT_CONFIG_FILENAME,
    VALID_HITL_BACKENDS,
    Config,
    ConfigError,
    config_warnings,
    hitl_tracker_conflict,
    jira_label_problem,
    load_config,
)
from recursion_foundry_ci.github import GitHubAPIError, GitHubClient, UrllibGitHubClient
from recursion_foundry_ci.hitl import HitlContext, HitlError, create_hitl_backend
from recursion_foundry_ci.init import MODES, TRACKERS, InitError
from recursion_foundry_ci.init_apply import run_init
from recursion_foundry_ci.jira import JiraAPIError
from recursion_foundry_ci.linear import LinearAPIError
from recursion_foundry_ci.markers import MARKER_PROTECTED_PATHS_FLAGGED
from recursion_foundry_ci.mirroring import (
    MIRROR_OUTCOMES,
    MirrorOutcomeResult,
    mirror_tracker_outcome,
)
from recursion_foundry_ci.preflight import (
    check_issue_preflight,
    check_pr_preflight,
    extract_label_names,
    is_pr_admitted,
)
from recursion_foundry_ci.prompts import (
    PromptRenderError,
    PromptResolutionError,
    render_prompt,
    resolve_prompt_template,
)
from recursion_foundry_ci.protected_paths import (
    scan_compare_protected_paths,
    scan_pr_protected_paths,
)
from recursion_foundry_ci.pushes import pr_head_sha, read_pushes, wait_for_push
from recursion_foundry_ci.recovery import (
    JIRA_ISSUE_ID_RE,
    LINEAR_ISSUE_ID_RE,
    ci_fix_needs_scan,
    decide_ci_remediation_budget,
    decide_ci_remediation_post_run,
    decide_no_verdict_recovery,
    decide_noop_round_recovery,
    decide_pr_body,
)
from recursion_foundry_ci.reviews import (
    approves_commit,
    count_changes_requested,
    extract_commit_timestamp,
    finished_reviews,
    has_verdict_for_sha,
    is_approved_label_stale,
    latest_substantive_verdict,
    validate_approval_freshness,
)
from recursion_foundry_ci.tracker import (
    DECIMAL_ISSUE_ID_RE,
    READY_ISSUES_DEFAULT_LIMIT,
    IssueTrackerClient,
    TrackerAPIError,
    create_issue_tracker,
)
from recursion_foundry_ci.watchdog import (
    OrphanSweepReport,
    WatchdogAllFetchesFailedError,
    approval_holds_for_head,
    awaits_fix_for_head,
    run_orphan_sweep,
    run_watchdog_scan,
)


def write_github_outputs(path: str | Path, values: dict[str, Any]) -> None:
    """Append key=value entries to a GitHub Actions `$GITHUB_OUTPUT` file safely.

    Uses randomized heredoc delimiters for any multi-line string values so untrusted
    content cannot forge output lines.
    """
    out_path = Path(path)
    with out_path.open("a", encoding="utf-8") as fh:
        for key, raw_val in values.items():
            if raw_val is None:
                val_str = ""
            elif isinstance(raw_val, bool):
                val_str = "true" if raw_val else "false"
            elif isinstance(raw_val, (list, dict)):
                val_str = json.dumps(raw_val, separators=(",", ":"))
            else:
                val_str = str(raw_val)

            if "\x00" in val_str:
                val_str = val_str.replace("\x00", "")

            if "\n" in val_str or "\r" in val_str:
                delimiter = f"RF_CI_EOF_{secrets.token_hex(8)}"
                while delimiter in val_str:
                    delimiter = f"RF_CI_EOF_{secrets.token_hex(8)}"
                fh.write(f"{key}<<{delimiter}\n{val_str}\n{delimiter}\n")
            else:
                fh.write(f"{key}={val_str}\n")


def _resolve_repo(repo_arg: str | None) -> str:
    repo = (
        repo_arg or os.environ.get("GITHUB_REPOSITORY", "") or os.environ.get("GH_REPO", "")
    ).strip()
    if not repo:
        raise ValueError("Repository is required (--repo owner/name or GITHUB_REPOSITORY env var)")
    return repo


def _emit_json(
    payload: dict[str, Any],
    *,
    stdout: TextIO,
    github_output: str | None = None,
    output_fields: dict[str, Any] | None = None,
) -> None:
    stdout.write(json.dumps(payload, indent=2, sort_keys=False) + "\n")
    if github_output:
        write_github_outputs(github_output, output_fields if output_fields is not None else payload)


def _load_or_default_config(config_path: str | None) -> Config:
    resolved = (
        (config_path or "").strip()
        or os.environ.get("RF_CI_CONFIG", "").strip()
        or DEFAULT_CONFIG_FILENAME
    )
    return load_config(resolved)


def _resolve_hitl_backend_override(backend_arg: str | None) -> str | None:
    if backend_arg is not None and backend_arg.strip():
        return backend_arg.strip()
    env_backend = os.environ.get("RF_CI_HITL_BACKEND", "").strip()
    return env_backend or None


def _check_pitfalls(config: Config, err: TextIO) -> None:
    """Run the `validate-config` checks that go beyond parsing.

    A problem is an error in a local run, but only a warning in GitHub Actions: it must
    not stop a running loop. Warnings go to stderr, because stdout is parsed as JSON.
    """
    in_actions = os.environ.get("GITHUB_ACTIONS") == "true"
    problems = [jira_label_problem(config)]
    # The workflows' config steps do not pass RF_CI_HITL_BACKEND, so they cannot tell
    # whether the HITL_BACKEND repository variable overrides the file.
    if not in_actions or "RF_CI_HITL_BACKEND" in os.environ:
        override = _resolve_hitl_backend_override(None)
        problems.append(hitl_tracker_conflict(config, hitl_backend=override))
    found = [problem for problem in problems if problem]
    if found and not in_actions:
        raise ConfigError("\nERROR: ".join(found))
    for warning in [*found, *config_warnings(config)]:
        err.write(_actions_warning(warning) if in_actions else f"WARNING: {warning}\n")


def _actions_warning(message: str) -> str:
    """Format a workflow command. Encoding keeps config values from starting another one."""
    encoded = message.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    return f"::warning::{encoded}\n"


def _validate_issue_id(
    raw_issue: str,
    config: Config,
    *,
    allow_numeric_pr: bool = False,
) -> int | str:
    """Validate `--issue` against the active `[tracker].backend` (fail-closed).

    - `backend == "github"`: strictly canonical decimal (`"42"` -> `42`), no
      leading/trailing whitespace or leading zeros (`" 42"`, `"007"`, `"0"`
      are rejected to preserve exact identifier round-trip identity).
    - `backend == "linear"`: canonical uppercase `<TEAM>-<N>` scoped to
      `config.linear.team_key` (or also any positive canonical decimal when
      `hitl-notify` / `hitl-ask` targets a GitHub issue or PR number — the
      `github_comment` backend addresses both through the same numeric space).
    - `backend == "jira"`: canonical uppercase `<PROJECT_KEY>-<N>` scoped to
      `config.jira.project_key` (same numeric `allow_numeric_pr` escape hatch
      as Linear, with the identical github-backend behavior: the `github`
      branch runs first and ignores the flag).

    `allow_numeric_pr` is consumed only by `hitl-notify` / `hitl-ask`; every
    other subcommand keeps the strict canonical identifier.
    """
    if not isinstance(raw_issue, str):
        raise ValueError(f"--issue must be a string identifier, got {raw_issue!r}")
    backend = config.tracker.backend
    if backend == "github":
        if not DECIMAL_ISSUE_ID_RE.fullmatch(raw_issue) or int(raw_issue) <= 0:
            raise ValueError(
                "--issue must be a positive numeric GitHub issue number when "
                f'[tracker].backend = "github", got {raw_issue!r}'
            )
        return int(raw_issue)
    if backend == "linear":
        if allow_numeric_pr and DECIMAL_ISSUE_ID_RE.fullmatch(raw_issue):
            if int(raw_issue) <= 0:
                raise ValueError(
                    f"--issue numeric PR/issue number must be positive, got {raw_issue!r}"
                )
            return int(raw_issue)
        if not LINEAR_ISSUE_ID_RE.fullmatch(raw_issue):
            raise ValueError(
                "--issue must be a canonical uppercase TEAM-N Linear identifier "
                f'(e.g. "REC-42") when [tracker].backend = "linear", got {raw_issue!r}'
            )
        team_key = config.linear.team_key
        if not team_key:
            raise ConfigError('[linear].team_key is required when [tracker].backend = "linear"')
        if not raw_issue.startswith(f"{team_key}-"):
            raise ValueError(
                f"--issue {raw_issue!r} does not match configured [linear].team_key {team_key!r}"
            )
        return raw_issue
    if backend == "jira":
        if allow_numeric_pr and DECIMAL_ISSUE_ID_RE.fullmatch(raw_issue):
            if int(raw_issue) <= 0:
                raise ValueError(
                    f"--issue numeric PR/issue number must be positive, got {raw_issue!r}"
                )
            return int(raw_issue)
        if not JIRA_ISSUE_ID_RE.fullmatch(raw_issue):
            raise ValueError(
                "--issue must be a canonical uppercase PROJECT-N Jira identifier "
                f'(e.g. "PROJ-42") when [tracker].backend = "jira", got {raw_issue!r}'
            )
        project_key = config.jira.project_key
        if not project_key:
            # Bypass-guard for programmatically built Configs; parse-time
            # rejection of the empty pairing lives in config.py.
            raise ConfigError('[jira].project_key is required when [tracker].backend = "jira"')
        if not raw_issue.startswith(f"{project_key}-"):
            raise ValueError(
                f"--issue {raw_issue!r} does not match configured [jira].project_key "
                f"{project_key!r}"
            )
        return raw_issue
    raise ValueError(f"Unsupported [tracker].backend {backend!r}")


@dataclass(frozen=True)
class _BackendTrackerSettings:
    """Backend-dispatched tracker settings for CLI-local consumers.

    The single CLI resolution point for `validate-config`'s backend-agnostic
    `tracker_*` emission and `decide-pr-body`'s marker-author selection:
    state names and the worker identity come from the config section matching
    `[tracker].backend` (`jira` -> `[jira]`, `linear` -> `[linear]`).
    Mirroring/watchdog state resolution is NOT served here — that remains
    `mirroring.resolve_tracker_state_config` (REC-62's territory).

    `poller_max_dispatch` is `0` on `github` (documented: no poller dispatch
    for that backend); `linear`/`jira` values are always >= 1 (parse-time
    `minimum=1` validation).
    """

    poller_max_dispatch: int
    state_in_progress: str
    state_in_review: str
    state_needs_human: str
    state_done: str
    state_ready: str
    worker_author: str


def _resolve_backend_tracker_settings(config: Config) -> _BackendTrackerSettings:
    """Resolve tracker settings from the section matching `[tracker].backend`.

    On `github` the states are empty (issues carry no workflow states) and
    the worker author falls back to `bots.worker_login` (the only identity
    GitHub-backed marker verification has ever compared against).
    """
    backend = config.tracker.backend
    if backend == "linear":
        lin = config.linear
        return _BackendTrackerSettings(
            poller_max_dispatch=lin.poller_max_dispatch,
            state_in_progress=lin.state_in_progress,
            state_in_review=lin.state_in_review,
            state_needs_human=lin.state_needs_human,
            state_done=lin.state_done,
            state_ready=lin.state_ready,
            worker_author=lin.worker_author_name,
        )
    if backend == "jira":
        jira = config.jira
        return _BackendTrackerSettings(
            poller_max_dispatch=jira.poller_max_dispatch,
            state_in_progress=jira.state_in_progress,
            state_in_review=jira.state_in_review,
            state_needs_human=jira.state_needs_human,
            state_done=jira.state_done,
            state_ready=jira.state_ready,
            worker_author=jira.worker_author_id,
        )
    return _BackendTrackerSettings(
        poller_max_dispatch=0,
        state_in_progress="",
        state_in_review="",
        state_needs_human="",
        state_done="",
        state_ready="",
        worker_author=config.bots.worker_login,
    )


def _int_or_none(text: str) -> int | None:
    return int(text) if text else None


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="rf-ci",
        description="Zero-dependency declarative state-machine CLI for autonomous GitHub Actions PR loops.",
    )
    parser.add_argument(
        "--config",
        default=None,
        help=(
            f"Path to declarative TOML config (default: $RF_CI_CONFIG or {DEFAULT_CONFIG_FILENAME})"
        ),
    )
    parser.add_argument(
        "--github-output",
        default=None,
        help="Optional path to GitHub Actions $GITHUB_OUTPUT file for step outputs.",
    )

    sub = parser.add_subparsers(dest="command", required=True)

    # 1. validate-config
    sub.add_parser("validate-config", help="Validate .agentic-ci.toml and emit parsed JSON.")

    # init
    p_init = sub.add_parser(
        "init",
        help="Set up the loop in this repository.",
        description=(
            "In a terminal, asks what it needs to know, shows what it will do, and does it if you "
            "agree: creates the GitHub Apps, labels, variables and secrets, and writes "
            ".agentic-ci.toml, the workflow files, and agents that an .opencode folder lacks. "
            "Without a terminal, or with --json or --dry-run, it asks nothing and changes nothing "
            "on GitHub: it writes the files once every question is answered with an option. It "
            "never replaces anything, and never commits."
        ),
        epilog=(
            "Exit codes: 0 done, or the plan is complete, 1 error, or you did not agree, 2 wrong "
            "usage, 3 there are open questions and nothing was changed, 130 interrupted. After an "
            "error, run it again: it goes on where it stopped. Set LINEAR_API_KEY, or JIRA_EMAIL "
            "and JIRA_API_TOKEN, to look up the worker account and the states."
        ),
    )
    change = p_init.add_mutually_exclusive_group()
    change.add_argument("--dry-run", action="store_true", help="Show the plan. Write nothing.")
    change.add_argument(
        "--apply",
        action="store_true",
        help="Change GitHub without asking. Waits up to 30 minutes while a person creates each App "
        "in the browser, and stores its key. All other secrets are left as commands for a person.",
    )
    p_init.add_argument("--json", action="store_true", help="Print JSON. Progress goes to stderr.")
    p_init.add_argument(
        "--mode",
        choices=list(MODES),
        default="",
        help="What the loop does (default: as the files that are there, or else review-only).",
    )
    p_init.add_argument(
        "--tracker",
        choices=list(TRACKERS),
        default="",
        help="Where the issues are, for --mode full (default: as the config, or else github).",
    )
    p_init.add_argument(
        "--check",
        action="append",
        default=[],
        metavar="NAME",
        help="A check that must be green before a review. Repeat it for more.",
    )
    for option, metavar, text in (
        ("--reviewer-login", "LOGIN", "Login of the Reviewer App, such as 'acme-reviewer[bot]'."),
        ("--worker-login", "LOGIN", "Login of the Worker App."),
        ("--linear-team", "KEY", "Key of the Linear team, such as REC."),
        ("--jira-url", "URL", "Address of the Jira site."),
        ("--jira-project", "KEY", "Key of the Jira project, such as PROJ."),
        ("--worker-account", "ID", "ID of the worker's Linear or Jira account."),
        (
            "--state-ready",
            "NAME",
            "Linear or Jira state of an issue that goes back into the queue.",
        ),
        ("--repo", "OWNER/NAME", "Repository on GitHub (default: from the remote `origin`)."),
        ("--default-branch", "NAME", "Default branch (default: from GitHub, or `origin/HEAD`)."),
        ("--pin", "SHA", "Commit of this rf-ci release, if it cannot be looked up."),
    ):
        p_init.add_argument(option, default="", metavar=metavar, help=text)
    p_init.add_argument(
        "--ci-workflow",
        action="append",
        default=[],
        metavar="NAME",
        help="Name of a CI workflow after which ci-review-gate.yml starts (default: those with "
        "the required checks). Repeat it for more.",
    )
    p_init.add_argument(
        "--hitl",
        choices=sorted(VALID_HITL_BACKENDS),
        default="",
        help="Where the loop asks questions and sends notices.",
    )
    p_init.add_argument(
        "--variable",
        action="append",
        default=[],
        metavar="NAME=VALUE",
        help="Value of an Actions variable, such as LLM_BASE_URL or REVIEWER_MODEL. Never a "
        "secret. Repeat it for more.",
    )

    # 2. preflight-issue
    p_issue = sub.add_parser("preflight-issue", help="Run live-API W1 issue preflight guard.")
    p_issue.add_argument("--repo", default=None, help="Repository owner/name.")
    p_issue.add_argument(
        "--issue", type=str, required=True, help="Issue identifier ('42' or 'TEAM-123')."
    )

    # 3. preflight-pr
    p_pr = sub.add_parser("preflight-pr", help="Run live-API PR preflight guard.")
    p_pr.add_argument("--repo", default=None, help="Repository owner/name.")
    p_pr.add_argument("--pr", type=int, required=True, help="Pull request number.")

    # 4. scan-protected-paths
    p_scan = sub.add_parser(
        "scan-protected-paths",
        help="Scan a PR or base...head compare diff for protected-path violations.",
    )
    p_scan.add_argument("--repo", default=None, help="Repository owner/name.")
    p_scan.add_argument("--pr", type=int, default=None, help="Pull request number to scan.")
    p_scan.add_argument("--base", default=None, help="Base branch/SHA for compare scan.")
    p_scan.add_argument("--head", default=None, help="Head branch/SHA for compare scan.")
    p_scan.add_argument(
        "--after-ci-fix",
        action="store_true",
        help=(
            "With --pr: scan only if W5 has started a CI fix and no protected-path flag "
            "was posted since; otherwise exit 0."
        ),
    )

    # 5. evaluate-checks
    p_checks = sub.add_parser(
        "evaluate-checks",
        help="Evaluate (or poll) required check-runs on a commit ref.",
    )
    p_checks.add_argument("--repo", default=None, help="Repository owner/name.")
    p_checks.add_argument("--ref", required=True, help="Commit SHA or git ref.")
    p_checks.add_argument(
        "--wait",
        action="store_true",
        help="Poll until all required checks pass, any fails, or timeout expires.",
    )
    p_checks.add_argument(
        "--pr",
        type=int,
        default=None,
        help="With --wait: also stop once --ref is no longer the head of this pull request.",
    )

    # 6. review-state
    p_rev = sub.add_parser(
        "review-state",
        help="Inspect paginated bot reviews, verdict presence, freshness, and label staleness.",
    )
    p_rev.add_argument("--repo", default=None, help="Repository owner/name.")
    p_rev.add_argument("--pr", type=int, required=True, help="Pull request number.")
    p_rev.add_argument(
        "--head-sha", default=None, help="Expected head SHA (fetches live if omitted)."
    )
    p_rev.add_argument(
        "--review-commit-id",
        default=None,
        help="Optional approval review commit_id to validate against live head SHA (W4).",
    )
    p_rev.add_argument(
        "--check-stale-approved",
        action="store_true",
        help="Evaluate W5 ai-approved timestamp staleness against the head commit date.",
    )

    # 7. decide-pr-body
    p_body = sub.add_parser(
        "decide-pr-body",
        help="Decide W1 PR body (`Part of` vs `Closes`) from worker outcome & comments.",
    )
    p_body.add_argument("--repo", default=None, help="Repository owner/name.")
    p_body.add_argument(
        "--issue", type=str, required=True, help="Issue identifier ('42' or 'TEAM-123')."
    )
    p_body.add_argument(
        "--worker-outcome",
        default="success",
        help="Worker step outcome ('success', 'failure', 'cancelled', etc.).",
    )

    # 8. decide-no-verdict
    p_nv = sub.add_parser(
        "decide-no-verdict",
        help="Decide W2 two-tier recovery when R1 review produced no verdict.",
    )
    p_nv.add_argument("--repo", default=None, help="Repository owner/name.")
    p_nv.add_argument("--pr", type=int, required=True, help="Pull request number.")
    p_nv.add_argument("--head-sha", required=True, help="PR head SHA under review.")
    p_nv.add_argument(
        "--primary-exit-code",
        type=int,
        default=0,
        help="Primary reviewer process exit code (0 enables free Tier 1 in-job retry).",
    )
    p_nv.add_argument(
        "--after-review-id",
        default=None,
        help=(
            "Count only verdicts newer than this review id (`latest_verdict_id` from "
            "review-state, read before the reviewer started; 0 if there was none). "
            "Empty means that read failed, so no verdict counts."
        ),
    )
    p_nv.add_argument(
        "--in-job-retry-attempted",
        action="store_true",
        help="Set if the free Tier 1 in-job retry has already been attempted.",
    )
    p_nv.add_argument(
        "--retry-token-available",
        action="store_true",
        help="Set if an app installation token is available to re-add the trigger label.",
    )
    p_nv.add_argument(
        "--no-worker-app",
        action="store_true",
        help="Set in a review-only install: escalate instead of re-triggering the review.",
    )

    # 9. decide-noop-round
    p_noop = sub.add_parser(
        "decide-noop-round",
        help="Decide W3 recovery for a bot review round that pushed no commits.",
    )
    p_noop.add_argument("--repo", default=None, help="Repository owner/name.")
    p_noop.add_argument("--pr", type=int, required=True, help="Pull request number.")
    p_noop.add_argument("--before-sha", required=True, help="Head SHA captured before worker ran.")
    p_noop.add_argument(
        "--reviewer",
        required=True,
        help="GitHub login of the reviewer who triggered W3.",
    )

    # 9b. decide-ci-gate
    p_gate = sub.add_parser(
        "decide-ci-gate",
        help="Compute W5 CI gate eligibility, label flags, and stale-approval state.",
    )
    p_gate.add_argument("--repo", default=None, help="Repository owner/name.")
    p_gate.add_argument("--pr", type=int, required=True, help="Pull request number.")
    p_gate.add_argument(
        "--run-sha",
        default="",
        help="Head SHA of the completed CI workflow_run. Empty if no CI run started W5.",
    )
    p_gate.add_argument(
        "--workflow-id",
        type=_int_or_none,
        default=None,
        help=(
            "Workflow of the completed CI run. If --run-sha is an older commit, act on the "
            "PR's head anyway, unless this workflow is still running there."
        ),
    )
    p_gate.add_argument(
        "--run-attempt",
        type=_int_or_none,
        default=None,
        help="`run_attempt` of the completed CI run. Only a re-run may request a second review.",
    )
    p_gate.add_argument(
        "--preflight-proceed",
        required=True,
        help="Preflight proceed flag ('true' or 'false').",
    )
    p_gate.add_argument("--preflight-reason", default="", help="Preflight reason string.")
    p_gate.add_argument("--preflight-head-sha", required=True, help="Live head SHA from preflight.")
    p_gate.add_argument(
        "--preflight-labels",
        required=True,
        help="JSON array of live PR label names from preflight.",
    )
    p_gate.add_argument(
        "--preflight-fixes-allowed",
        default="true",
        help="Preflight fixes_allowed flag; 'false' enables the awaiting_fix check.",
    )

    # 9c. decide-ci-budget
    p_budget = sub.add_parser(
        "decide-ci-budget",
        help="Decide W5 pre-fix CI remediation budget (run_fix vs escalate).",
    )
    p_budget.add_argument("--repo", default=None, help="Repository owner/name.")
    p_budget.add_argument("--pr", type=int, required=True, help="Pull request number.")

    # 9d. decide-ci-post-run
    p_post = sub.add_parser(
        "decide-ci-post-run",
        help="Decide W5 post-fix escalation (worker failed or pushed no commits).",
    )
    p_post.add_argument("--repo", default=None, help="Repository owner/name.")
    p_post.add_argument("--pr", type=int, required=True, help="Pull request number.")
    p_post.add_argument("--before-sha", required=True, help="Head SHA captured before worker ran.")
    p_post.add_argument(
        "--worker-outcome",
        required=True,
        help="Worker step outcome ('success', 'failure', 'cancelled', etc.).",
    )
    p_post.add_argument(
        "--job-status",
        default="",
        help="`job.status` of the fix run; 'cancelled' if somebody or something cancelled it.",
    )

    # 9e. wait-for-push
    p_push = sub.add_parser(
        "wait-for-push",
        help="Wait until somebody other than the worker pushes to a pull request.",
    )
    p_push.add_argument("--repo", default=None, help="Repository owner/name.")
    p_push.add_argument("--pr", type=int, required=True, help="Pull request number.")
    p_push.add_argument("--head-sha", required=True, help="Head SHA the worker started from.")
    p_push.add_argument(
        "--or-green",
        action="store_true",
        help="Also stop waiting once the required checks of --head-sha are green.",
    )

    # 10. watchdog-scan
    p_wd = sub.add_parser(
        "watchdog-scan",
        help="Run W6 flag-only idempotent watchdog scan over open admitted PRs.",
    )
    p_wd.add_argument("--repo", default=None, help="Repository owner/name.")
    p_wd.add_argument(
        "--dry-run",
        action="store_true",
        help="Rehearse scan without posting labels, comments, or notifications.",
    )

    # 11. render-prompt
    p_prompt = sub.add_parser(
        "render-prompt",
        help="Render a prompt template using strict allowlisted `${VAR}` substitution.",
    )
    p_prompt.add_argument(
        "--template",
        required=True,
        help="Path to prompt template file, or bundled default name (e.g. w2-review.md).",
    )
    p_prompt.add_argument(
        "--control-plane-dir",
        default=None,
        help=(
            "Trusted control-plane directory to resolve prompt-file overrides "
            "against before falling back to the bundled default template "
            "(REC-89). Defaults to $RF_CI_CONTROL_PLANE_DIR when set."
        ),
    )
    p_prompt.add_argument(
        "--allow",
        action="append",
        default=[],
        help="Allowed variable name (repeatable, or comma-separated).",
    )
    p_prompt.add_argument(
        "--require",
        action="append",
        default=[],
        help="Required non-empty variable name (repeatable, or comma-separated).",
    )
    p_prompt.add_argument(
        "--var",
        action="append",
        default=[],
        help="Variable assignment KEY=VALUE (repeatable; falls back to process env).",
    )
    p_prompt.add_argument(
        "--output",
        default=None,
        help="Write rendered prompt to file instead of stdout.",
    )

    # 12. hitl-notify
    p_notify = sub.add_parser("hitl-notify", help="Send a one-way HITL notification.")
    p_notify.add_argument("message", help="Notification text.")
    p_notify.add_argument("--backend", default=None, help="Override configured HITL backend.")
    p_notify.add_argument(
        "--repo", default=None, help="Repository owner/name (for github_comment)."
    )
    p_notify.add_argument(
        "--issue",
        type=str,
        default=None,
        help="Issue or PR identifier ('42' or 'TEAM-123').",
    )
    p_notify.add_argument("--target-url", default=None, help="Optional PR/Issue URL for context.")

    # 13. hitl-ask
    p_ask = sub.add_parser(
        "hitl-ask",
        help="Ask a human a blocking question via the configured HITL backend and print reply.",
    )
    p_ask.add_argument("question", help="Question text.")
    p_ask.add_argument("--timeout", type=int, default=None, help="Timeout in seconds.")
    p_ask.add_argument("--backend", default=None, help="Override configured HITL backend.")
    p_ask.add_argument("--repo", default=None, help="Repository owner/name (for github_comment).")
    p_ask.add_argument(
        "--issue",
        type=str,
        default=None,
        help="Issue or PR identifier ('42' or 'TEAM-123').",
    )
    p_ask.add_argument("--target-url", default=None, help="Optional PR/Issue URL for context.")

    # 14. tracker-get-issue
    p_t_get = sub.add_parser(
        "tracker-get-issue",
        help="Fetch normalized issue metadata from the configured issue tracker.",
    )
    p_t_get.add_argument("--repo", default=None, help="Repository owner/name (GitHub backend).")
    p_t_get.add_argument(
        "--issue", type=str, required=True, help="Issue identifier ('42' or 'TEAM-123')."
    )

    # 15. tracker-comment
    p_t_comment = sub.add_parser(
        "tracker-comment",
        help="Post a comment on an issue in the configured issue tracker.",
    )
    p_t_comment.add_argument("--repo", default=None, help="Repository owner/name (GitHub backend).")
    p_t_comment.add_argument(
        "--issue", type=str, required=True, help="Issue identifier ('42' or 'TEAM-123')."
    )
    p_t_comment_body = p_t_comment.add_mutually_exclusive_group(required=True)
    p_t_comment_body.add_argument(
        "--body",
        default=None,
        help="Comment body Markdown text, or '-' to read from stdin.",
    )
    p_t_comment_body.add_argument(
        "--body-file",
        default=None,
        help="Path to comment body Markdown file, or '-' to read from stdin.",
    )

    # 16. tracker-label
    p_t_label = sub.add_parser(
        "tracker-label",
        help="Add and/or remove labels on an issue in the configured issue tracker.",
    )
    p_t_label.add_argument("--repo", default=None, help="Repository owner/name (GitHub backend).")
    p_t_label.add_argument(
        "--issue", type=str, required=True, help="Issue identifier ('42' or 'TEAM-123')."
    )
    p_t_label.add_argument(
        "--add",
        action="append",
        nargs="+",
        default=[],
        help=(
            "Label name(s) to add (repeatable). Add/remove are separate idempotent"
            " mutations: re-running the same command converges after transient failures,"
            " while a deterministic failure (e.g. an unknown label name) fails identically"
            " on every retry."
        ),
    )
    p_t_label.add_argument(
        "--remove",
        action="append",
        nargs="+",
        default=[],
        help="Label name(s) to remove (repeatable).",
    )

    # 17. tracker-set-state
    p_t_state = sub.add_parser(
        "tracker-set-state",
        help="Transition an issue to a workflow state in the configured issue tracker.",
    )
    p_t_state.add_argument("--repo", default=None, help="Repository owner/name (GitHub backend).")
    p_t_state.add_argument(
        "--issue", type=str, required=True, help="Issue identifier ('42' or 'TEAM-123')."
    )
    p_t_state.add_argument(
        "--state",
        type=str,
        required=True,
        help="Target workflow state name (empty string is a no-op when unconfigured).",
    )

    # 18. tracker-list-ready
    p_t_ready = sub.add_parser(
        "tracker-list-ready",
        help="List open issues carrying the configured ready_for_work label.",
    )
    p_t_ready.add_argument("--repo", default=None, help="Repository owner/name (GitHub backend).")
    p_t_ready.add_argument(
        "--limit",
        type=int,
        default=READY_ISSUES_DEFAULT_LIMIT,
        help=f"Maximum ready issues to return (default: {READY_ISSUES_DEFAULT_LIMIT}).",
    )

    # 19. tracker-mirror-outcome (REC-41)
    p_mirror = sub.add_parser(
        "tracker-mirror-outcome",
        help=(
            "Mirror a PR outcome (needs-human / approved) to the linked tracker "
            "issue. Documented no-op unless the backend is 'linear' or 'jira'."
        ),
    )
    p_mirror.add_argument(
        "--repo",
        default=None,
        help=(
            "Repository owner/name (accepted for parity; unused by the Linear and Jira backends)."
        ),
    )
    p_mirror.add_argument(
        "--issue",
        type=str,
        default="",
        help=(
            "Linked tracker issue identifier (e.g. 'REC-42'). Empty disables "
            "mirroring (documented no-op): the GitHub-side escalation already "
            "happened in the calling workflow."
        ),
    )
    p_mirror.add_argument(
        "--outcome",
        required=True,
        choices=list(MIRROR_OUTCOMES),
        help=(
            "Outcome to mirror: 'needs-human' (needs_human label + optional "
            "state_needs_human) or 'approved' (approved label + optional "
            "state_in_review)."
        ),
    )
    p_mirror.add_argument(
        "--pr",
        type=int,
        required=True,
        help="Pull request number the outcome belongs to.",
    )
    p_mirror.add_argument(
        "--pr-url",
        default="",
        help="Optional PR URL rendered into the mirrored comment.",
    )
    p_mirror.add_argument(
        "--reason",
        default="",
        help="Optional short reason rendered into the mirrored comment.",
    )

    return parser


def _split_csv_list(items: list[str]) -> list[str]:
    result: list[str] = []
    for item in items:
        for part in item.split(","):
            stripped = part.strip()
            if stripped:
                result.append(stripped)
    return result


def _parse_var_assignments(
    items: list[str], allowed_vars: list[str] | None = None
) -> dict[str, str]:
    """Build render values from explicit `--var KEY=VALUE` assignments.

    When `allowed_vars` is provided, only allowlisted variable names may be seeded
    from `os.environ` — the process environment can carry secrets (`GH_TOKEN`,
    `LLM_API_KEY`, HITL tokens), and seeding the full environment means one
    mis-allowlisted `${NAME}` in a template would leak that secret into a prompt.
    """
    values: dict[str, str] = {}
    if allowed_vars is not None:
        for name in allowed_vars:
            env_val = os.environ.get(name)
            if env_val is not None:
                values[name] = env_val
    for item in items:
        if "=" not in item:
            raise ValueError(f"--var expects KEY=VALUE, got {item!r}")
        key, val = item.split("=", 1)
        values[key] = val
    return values


def _flatten_label_args(raw_groups: list[list[str]]) -> list[str]:
    labels: list[str] = []
    for group in raw_groups:
        for item in group:
            stripped = item.strip()
            if not stripped:
                raise ValueError("Label name must be a non-empty string")
            labels.append(stripped)
    return labels


def _resolve_comment_body(
    body_arg: str | None,
    body_file_arg: str | None,
    *,
    stdin: TextIO,
) -> str:
    if body_arg is not None:
        if body_arg == "-":
            try:
                raw = stdin.read()
            except OSError as exc:
                raise ValueError(f"Could not read comment body from stdin: {exc}") from exc
        else:
            raw = body_arg
    elif body_file_arg is not None:
        if body_file_arg == "-":
            try:
                raw = stdin.read()
            except OSError as exc:
                raise ValueError(f"Could not read comment body from stdin: {exc}") from exc
        else:
            path = Path(body_file_arg)
            try:
                raw = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                raise ValueError(f"Could not read --body-file {path}: {exc}") from exc
    else:
        raise ValueError("Provide either --body <TEXT|-> or --body-file <PATH|->")

    if not raw.strip():
        raise ValueError("Comment body must be non-empty")
    return raw


class _LazyIssueTrackerClient:
    """Defer tracker client construction until `check_pr_preflight` actually needs it.

    On a PR whose branch does not match `<branch_prefix><TEAM-N>` (Linear) or
    `<branch_prefix><PROJ-N>` (Jira) — e.g. a Dependabot or manual maintenance
    PR — `check_pr_preflight` never inspects a linked issue, so jobs running
    without `LINEAR_API_KEY` / `JIRA_EMAIL`+`JIRA_API_TOKEN` do not fail
    prematurely; if a tracker-linked branch IS present, `get_issue` runs and
    fails closed when credentials are missing.
    """

    def __init__(self, factory: Any) -> None:
        self._factory = factory
        self._instance: IssueTrackerClient | None = None

    def _get(self) -> IssueTrackerClient:
        if self._instance is None:
            self._instance = self._factory()
        return self._instance

    def get_issue(self, issue_id: str) -> Any:
        return self._get().get_issue(issue_id)

    def list_ready_issues(
        self, label: str, *, limit: int = READY_ISSUES_DEFAULT_LIMIT
    ) -> list[Any]:
        return self._get().list_ready_issues(label, limit=limit)

    def list_issue_comments(self, issue_id: str) -> list[dict[str, Any]]:
        return self._get().list_issue_comments(issue_id)

    def post_issue_comment(self, issue_id: str, body: str) -> dict[str, Any]:
        return self._get().post_issue_comment(issue_id, body)

    def add_labels(self, issue_id: str, labels: list[str]) -> None:
        self._get().add_labels(issue_id, labels)

    def remove_label(self, issue_id: str, label: str) -> None:
        self._get().remove_label(issue_id, label)

    def set_workflow_state(self, issue_id: str, state_name: str) -> None:
        self._get().set_workflow_state(issue_id, state_name)


def run_cli(
    argv: list[str] | None = None,
    *,
    client: GitHubClient | None = None,
    tracker_client: IssueTrackerClient | None = None,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    """Execute the `rf-ci` CLI and return a process exit code."""
    inp = stdin if stdin is not None else sys.stdin
    out = stdout if stdout is not None else sys.stdout
    err = stderr if stderr is not None else sys.stderr
    parser = _build_parser()

    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 1

    def get_client() -> GitHubClient:
        return client if client is not None else UrllibGitHubClient.from_env()

    def get_tracker(cfg: Config, repo_arg: str | None) -> IssueTrackerClient:
        if tracker_client is not None:
            return tracker_client
        if cfg.tracker.backend == "github":
            repo_slug = _resolve_repo(repo_arg)
            return create_issue_tracker(cfg, github_client=get_client(), repo=repo_slug)
        return create_issue_tracker(cfg)

    try:
        if args.command == "render-prompt":
            if args.control_plane_dir is not None:
                control_plane_dir: str | None = args.control_plane_dir
            else:
                control_plane_dir = os.environ.get("RF_CI_CONTROL_PLANE_DIR", "").strip() or None
            try:
                template_path = resolve_prompt_template(args.template, control_plane_dir)
            except PromptResolutionError as exc:
                raise PromptRenderError(str(exc)) from exc
            template_text = template_path.read_text(encoding="utf-8")
            allowed = _split_csv_list(args.allow)
            required = _split_csv_list(args.require)
            values = _parse_var_assignments(args.var, allowed_vars=allowed)
            rendered = render_prompt(
                template_text,
                values=values,
                allowed_vars=allowed,
                required_vars=required,
            )
            if args.output:
                Path(args.output).write_text(rendered, encoding="utf-8")
                _emit_json(
                    {"ok": True, "output_path": args.output, "length": len(rendered)},
                    stdout=out,
                    github_output=args.github_output,
                )
            else:
                out.write(rendered)
            return 0

        if args.command == "init":
            if isinstance(out, io.TextIOWrapper):
                # On Windows, a pipe or file may not take every character of a check's name.
                out.reconfigure(errors="backslashreplace")
            return run_init(args, inp, out, err)

        config = _load_or_default_config(args.config)

        if args.command == "validate-config":
            _check_pitfalls(config, err)
            payload = {"valid": True, "config": config.to_dict()}
            # Backend-dispatched settings for the tracker_* emission below.
            settings = _resolve_backend_tracker_settings(config)
            _emit_json(
                payload,
                stdout=out,
                github_output=args.github_output,
                output_fields={
                    "valid": True,
                    "default_branch": config.repo.default_branch,
                    "branch_prefix": config.repo.branch_prefix,
                    "worker_login": config.bots.worker_login,
                    "reviewer_login": config.bots.reviewer_login,
                    # Step-level label wiring: job-level `if:` expressions run
                    # before checkout and cannot read this file, but every STEP
                    # can consume the configured label names from these outputs
                    # instead of hardcoding literals (config drift guard).
                    "label_ai_pr": config.labels.ai_pr,
                    "label_review_requested": config.labels.review_requested,
                    "label_review_pending": config.labels.review_pending,
                    "label_approved": config.labels.approved,
                    "label_needs_human": config.labels.needs_human,
                    "label_workflow_changes": config.labels.workflow_changes,
                    "pr_admission_mode": config.pr_admission.mode,
                    # Tracker wiring consumed by the Phase-3 Linear intake and
                    # mirroring workflows (no-op gates when backend is the
                    # default "github").
                    "label_ready_for_work": config.labels.ready_for_work,
                    "tracker_backend": config.tracker.backend,
                    # REC-79: `false` delegates routine PR-lifecycle mirroring
                    # (started/review states, "W1 opened PR" comment) to the
                    # native Linear/Jira GitHub integrations; needs-human
                    # escalations and intake stay active either way.
                    "tracker_mirror_pr_lifecycle": config.tracker.mirror_pr_lifecycle,
                    "linear_team_key": config.linear.team_key,
                    "linear_worker_author_name": config.linear.worker_author_name,
                    "linear_state_in_progress": config.linear.state_in_progress,
                    "linear_state_in_review": config.linear.state_in_review,
                    "linear_state_needs_human": config.linear.state_needs_human,
                    "linear_state_done": config.linear.state_done,
                    # Dispatchable state the W6 orphan sweep restores on
                    # re-qualification (REC-41; empty = escalate instead).
                    "linear_state_ready": config.linear.state_ready,
                    # Scheduled poller per-tick W1 dispatch cap (PR 3b).
                    "linear_poller_max_dispatch": config.linear.poller_max_dispatch,
                    # Jira wiring emitted unconditionally (empty strings when
                    # [jira] is unconfigured) so REC-58's generalized intake
                    # workflows can read every key regardless of backend.
                    "jira_base_url": config.jira.base_url,
                    "jira_project_key": config.jira.project_key,
                    "jira_worker_author_id": config.jira.worker_author_id,
                    "jira_state_in_progress": config.jira.state_in_progress,
                    "jira_state_in_review": config.jira.state_in_review,
                    "jira_state_needs_human": config.jira.state_needs_human,
                    "jira_state_done": config.jira.state_done,
                    "jira_state_ready": config.jira.state_ready,
                    "jira_poller_max_dispatch": config.jira.poller_max_dispatch,
                    # Backend-agnostic tracker wiring (REC-57): consumed by M3
                    # (REC-58) so intake/mirroring steps never branch on the
                    # backend in shell. `0` on `github` means no poller
                    # dispatch for that backend; `linear`/`jira` are >= 1.
                    "tracker_poller_max_dispatch": settings.poller_max_dispatch,
                    "tracker_state_in_progress": settings.state_in_progress,
                    "tracker_state_in_review": settings.state_in_review,
                    "tracker_state_needs_human": settings.state_needs_human,
                    "tracker_state_done": settings.state_done,
                    "tracker_state_ready": settings.state_ready,
                    "tracker_worker_author": settings.worker_author,
                },
            )
            return 0

        if args.command == "preflight-issue":
            issue_id = _validate_issue_id(args.issue, config)
            if tracker_client is not None or config.tracker.backend in ("linear", "jira"):
                tracker = get_tracker(config, args.repo)
                repo = (args.repo or "").strip()
                result = check_issue_preflight(tracker, repo, issue_id, config)
            else:
                # Legacy raw-GitHubClient path (byte-for-byte per REC-37's
                # grooming): it runs the issue label guards against whatever
                # the Issues API returns, including a PR-shaped payload — so
                # `--issue <PR#>` behaves differently here than via a tracker
                # client, which fails closed (`_ensure_issue`). This asymmetry
                # is intentional backwards compatibility, not a guard bypass:
                # all shipped workflows pass issue numbers on this path.
                repo = _resolve_repo(args.repo)
                result = check_issue_preflight(get_client(), repo, issue_id, config)
            _emit_json(result.to_dict(), stdout=out, github_output=args.github_output)
            return 0

        if args.command == "preflight-pr":
            repo = _resolve_repo(args.repo)
            pr_tracker: IssueTrackerClient | None = tracker_client
            if pr_tracker is None and config.tracker.backend in ("linear", "jira"):
                pr_tracker = _LazyIssueTrackerClient(lambda: create_issue_tracker(config))
            result = check_pr_preflight(
                get_client(),
                repo,
                args.pr,
                config,
                tracker_client=pr_tracker,
            )
            _emit_json(result.to_dict(), stdout=out, github_output=args.github_output)
            return 0

        if args.command == "scan-protected-paths":
            repo = _resolve_repo(args.repo)
            gh = get_client()
            if args.after_ci_fix:
                if args.pr is None:
                    raise ValueError("--after-ci-fix requires --pr <N>")
                if not ci_fix_needs_scan(gh.list_issue_comments(repo, args.pr)):
                    _emit_json(
                        {"skipped": True, "reason": "no_unscanned_ci_fix"},
                        stdout=out,
                        github_output=args.github_output,
                    )
                    return 0
            if args.pr is not None:
                scan_res = scan_pr_protected_paths(
                    gh, repo, args.pr, config.security.protected_paths
                )
            elif args.head:
                base = args.base or config.repo.default_branch
                scan_res = scan_compare_protected_paths(
                    gh, repo, base, args.head, config.security.protected_paths
                )
            else:
                raise ValueError("Provide either --pr <N> or --head <branch/sha>")
            scan_payload = scan_res.to_dict()
            if args.pr is not None:
                # For W5's comment about the violations (see `ci_fix_needs_scan`).
                scan_payload["marker"] = MARKER_PROTECTED_PATHS_FLAGGED
            _emit_json(scan_payload, stdout=out, github_output=args.github_output)
            return 0 if scan_res.clean else 2

        if args.command == "evaluate-checks":
            repo = _resolve_repo(args.repo)
            gh = get_client()
            try:
                if args.wait:
                    eval_res = wait_for_checks(
                        gh,
                        repo,
                        args.ref,
                        config.checks,
                        is_outdated=(
                            None
                            if args.pr is None
                            else lambda: pr_head_sha(gh.get_pull_request(repo, args.pr)) != args.ref
                        ),
                    )
                else:
                    eval_res = evaluate_checks_live(gh, repo, args.ref, config.checks)
            except GitHubAPIError as exc:
                # Exit 2 distinguishes an API/network outage from red CI (exit 1) so
                # callers never mistake an outage for failing checks (or vice versa).
                err.write(f"ERROR: {exc}\n")
                return 2
            _emit_json(eval_res.to_dict(), stdout=out, github_output=args.github_output)
            return 0 if eval_res.all_green else 1
        if args.command == "review-state":
            repo = _resolve_repo(args.repo)
            gh = get_client()
            pr_obj = gh.get_pull_request(repo, args.pr)
            live_head_sha = args.head_sha or str(
                pr_obj.get("headRefOid") or (pr_obj.get("head") or {}).get("sha") or ""
            )
            reviews = gh.list_pr_reviews(repo, args.pr)
            verdict = latest_substantive_verdict(reviews, config.bots.reviewer_login)
            bot_rounds = count_changes_requested(reviews, config.bots.reviewer_login)
            verdict_for_head = has_verdict_for_sha(
                reviews, config.bots.reviewer_login, live_head_sha
            )

            approval_fresh: bool | None = None
            if args.review_commit_id is not None:
                approval_fresh = validate_approval_freshness(live_head_sha, args.review_commit_id)

            approved_label_stale: bool | None = None
            head_committed_at: str | None = None
            if args.check_stale_approved:
                commit_obj = gh.get_commit(repo, live_head_sha)
                head_committed_at = extract_commit_timestamp(commit_obj)
                approved_label_stale = is_approved_label_stale(
                    reviews, config.bots.reviewer_login, head_committed_at, live_head_sha
                )

            payload: dict[str, Any] = {
                "pr_number": args.pr,
                "head_sha": live_head_sha,
                "has_verdict_for_head": verdict_for_head,
                "bot_changes_requested_rounds": bot_rounds,
                "round_limit_reached": bot_rounds >= config.limits.review_round_limit,
                "latest_substantive_verdict": verdict.to_dict() if verdict else None,
                # Dismissed ones too: W2 must not take an earlier run's for its own.
                "latest_verdict_id": max(
                    (
                        int(review.get("id") or 0)
                        for review in finished_reviews(reviews, config.bots.reviewer_login)
                    ),
                    default=0,
                ),
                "approval_fresh": approval_fresh,
                "approved_label_stale": approved_label_stale,
                "head_committed_at": head_committed_at,
            }
            _emit_json(payload, stdout=out, github_output=args.github_output)
            return 0

        if args.command == "decide-pr-body":
            issue_id = _validate_issue_id(args.issue, config)
            if config.tracker.backend in ("linear", "jira"):
                # Marker-author identity comes from the config section matching
                # the backend (`linear.worker_author_name` / `jira.worker_author_id`
                # — the Atlassian accountId). The value's non-empty/trimmed/
                # control-free invariant is already enforced by parse_config
                # (run_cli's only Config source); do not duplicate it here.
                worker_author = _resolve_backend_tracker_settings(config).worker_author
                tracker = get_tracker(config, args.repo)
                comments = tracker.list_issue_comments(str(issue_id))
                decision = decide_pr_body(
                    issue_number=issue_id,
                    worker_outcome=args.worker_outcome,
                    comments=comments,
                    worker_login=worker_author,
                    tracker_backend=config.tracker.backend,
                )
            else:
                if tracker_client is not None:
                    comments = tracker_client.list_issue_comments(str(issue_id))
                else:
                    repo = _resolve_repo(args.repo)
                    assert isinstance(issue_id, int)
                    comments = get_client().list_issue_comments(repo, issue_id)
                decision = decide_pr_body(
                    issue_number=issue_id,
                    worker_outcome=args.worker_outcome,
                    comments=comments,
                    worker_login=config.bots.worker_login,
                    tracker_backend="github",
                )
            _emit_json(decision.to_dict(), stdout=out, github_output=args.github_output)
            return 0

        if args.command == "decide-no-verdict":
            baseline: str | None = args.after_review_id
            if baseline and not (baseline.isascii() and baseline.isdigit()):
                raise ValueError(f"--after-review-id must be a review id, got {baseline!r}")
            repo = _resolve_repo(args.repo)
            gh = get_client()
            reviews = gh.list_pr_reviews(repo, args.pr)
            comments = gh.list_issue_comments(repo, args.pr)
            # An empty baseline means the reviewer never started (fail-closed).
            verdict_present = baseline != "" and has_verdict_for_sha(
                reviews,
                config.bots.reviewer_login,
                args.head_sha,
                after_review_id=int(baseline) if baseline else None,
            )
            blocked_by = ""
            head_moved = False
            if not verdict_present:
                pr_obj = gh.get_pull_request(repo, args.pr)
                live_head_sha = str(
                    pr_obj.get("headRefOid") or (pr_obj.get("head") or {}).get("sha") or ""
                )
                head_moved = live_head_sha not in ("", args.head_sha)
                live_labels = extract_label_names(pr_obj, config.labels)
                admission = is_pr_admitted(pr_obj, config, repo)
                if str(pr_obj.get("state") or "").lower() != "open":
                    blocked_by = "not_open"
                elif config.labels.needs_human in live_labels:
                    blocked_by = f"labeled:{config.labels.needs_human}"
                elif config.labels.approved in live_labels:
                    blocked_by = f"labeled:{config.labels.approved}"
                elif not admission.admitted:
                    blocked_by = f"not_admitted:{admission.reason}"
                elif (
                    args.no_worker_app
                    and baseline
                    and any(
                        review.get("commit_id") == args.head_sha
                        and int(review.get("id") or 0) > int(baseline)
                        for review in finished_reviews(reviews, config.bots.reviewer_login)
                    )
                ):
                    # Not a dead review, and W4 explains its dismissals on the PR.
                    blocked_by = "verdict_dismissed"
            decision = decide_no_verdict_recovery(
                blocked_by=blocked_by,
                head_moved=head_moved,
                has_worker_app=not args.no_worker_app,
                has_verdict=verdict_present,
                primary_exit_code=args.primary_exit_code,
                in_job_retry_attempted=args.in_job_retry_attempted,
                comments=comments,
                max_retries=config.limits.review_no_verdict_retries,
                retry_token_available=args.retry_token_available,
            )
            _emit_json(decision.to_dict(), stdout=out, github_output=args.github_output)
            return 0

        if args.command == "decide-noop-round":
            repo = _resolve_repo(args.repo)
            gh = get_client()
            pr_obj = gh.get_pull_request(repo, args.pr)
            live_head_sha = str(
                pr_obj.get("headRefOid") or (pr_obj.get("head") or {}).get("sha") or ""
            )
            live_labels = extract_label_names(pr_obj, config.labels)
            checks_eval = None
            if (
                args.reviewer == config.bots.reviewer_login
                and live_head_sha == args.before_sha
                and config.labels.needs_human not in live_labels
                and config.labels.review_requested not in live_labels
                and config.labels.review_pending not in live_labels
            ):
                checks_eval = evaluate_checks_live(gh, repo, live_head_sha, config.checks)

            decision = decide_noop_round_recovery(
                reviewer_login=args.reviewer,
                expected_bot_reviewer=config.bots.reviewer_login,
                before_sha=args.before_sha,
                live_head_sha=live_head_sha,
                live_labels=live_labels,
                checks_evaluation=checks_eval,
                config=config,
            )
            _emit_json(decision.to_dict(), stdout=out, github_output=args.github_output)
            return 0

        if args.command == "decide-ci-gate":
            repo = _resolve_repo(args.repo)
            raw_labels = json.loads(args.preflight_labels)
            if not isinstance(raw_labels, list):
                raise ValueError("--preflight-labels must be a JSON list of label names")
            label_set = {str(lbl) for lbl in raw_labels}
            run_sha = args.run_sha.strip()
            preflight_head_sha = args.preflight_head_sha.strip()
            is_outdated = bool(run_sha) and run_sha != preflight_head_sha
            # Whoever re-runs CI of the head may want another review of it. Nothing else is a
            # reason: a draft that is marked ready, another workflow, or an older commit.
            # Without `--run-attempt`, it may be a re-run.
            is_rerun = run_sha == preflight_head_sha and args.run_attempt != 1
            # The run for an older commit may have cancelled or replaced the one for the
            # head, so it does that one's work. If the same workflow has yet to end for the
            # head, that starts W5 again, and there is nothing to do before.
            stale_run = is_outdated and (
                args.workflow_id is None
                or any(
                    run.get("workflow_id") == args.workflow_id
                    and run.get("event") == "pull_request"
                    and run.get("status") != "completed"
                    for run in get_client().list_workflow_runs(
                        repo, head_sha=preflight_head_sha, per_page=100
                    )
                )
            )

            has_approved = config.labels.approved in label_set
            has_pending = config.labels.review_pending in label_set
            has_requested = config.labels.review_requested in label_set

            approved_stale = False
            if has_approved:
                gh = get_client()
                pr_obj = gh.get_pull_request(repo, args.pr)
                live_head_sha = str(
                    pr_obj.get("headRefOid") or (pr_obj.get("head") or {}).get("sha") or ""
                )
                reviews = gh.list_pr_reviews(repo, args.pr)
                commit_obj = gh.get_commit(repo, live_head_sha)
                head_committed_at = extract_commit_timestamp(commit_obj)
                approved_stale = is_approved_label_stale(
                    reviews, config.bots.reviewer_login, head_committed_at, live_head_sha
                )
                # The commit's date can be later than its approval if a clock is wrong. Without
                # a re-run, there is no reason to doubt an approval of exactly the head.
                if not is_rerun and approves_commit(
                    reviews, config.bots.reviewer_login, live_head_sha
                ):
                    approved_stale = False

            preflight_proceed = args.preflight_proceed.strip().lower() == "true"
            process_ci = not stale_run and (
                preflight_proceed
                or (
                    args.preflight_reason == f"blocked_label:{config.labels.approved}"
                    and approved_stale
                )
            )

            # W3 and W5 push nothing to a review-only PR, so the same commit would
            # get the same review again whenever someone re-runs CI.
            awaiting_fix = already_approved = False
            if process_ci and (
                not is_rerun or args.preflight_fixes_allowed.strip().lower() == "false"
            ):
                gh = get_client()
                reviews = gh.list_pr_reviews(repo, args.pr)
                awaiting_fix = awaits_fix_for_head(
                    reviews,
                    preflight_head_sha,
                    config,
                    lambda: gh.list_issue_events(repo, args.pr),
                )
                already_approved = not is_rerun and approval_holds_for_head(
                    reviews,
                    preflight_head_sha,
                    config,
                    lambda: gh.list_issue_events(repo, args.pr),
                )

            payload = {
                "stale_run": stale_run,
                "has_approved": has_approved,
                "approved_stale": approved_stale,
                "has_pending": has_pending,
                "has_requested": has_requested,
                "process_ci": process_ci,
                "awaiting_fix": awaiting_fix,
                "already_approved": already_approved,
            }
            _emit_json(payload, stdout=out, github_output=args.github_output)
            return 0

        if args.command == "decide-ci-budget":
            repo = _resolve_repo(args.repo)
            comments = get_client().list_issue_comments(repo, args.pr)
            decision = decide_ci_remediation_budget(comments, config.limits.ci_fix_retries)
            _emit_json(decision.to_dict(), stdout=out, github_output=args.github_output)
            return 0

        if args.command == "decide-ci-post-run":
            repo = _resolve_repo(args.repo)
            gh = get_client()
            pr_obj = gh.get_pull_request(repo, args.pr)
            after_sha = pr_head_sha(pr_obj)
            comments = gh.list_issue_comments(repo, args.pr)
            decision = decide_ci_remediation_post_run(
                worker_outcome=args.worker_outcome,
                before_sha=args.before_sha,
                after_sha=after_sha,
                live_labels=extract_label_names(pr_obj, config.labels),
                comments=comments,
                config=config,
                evaluate_head=lambda: evaluate_checks_live(gh, repo, after_sha, config.checks),
                pushes=read_pushes(gh, repo, args.before_sha, after_sha, config),
                job_cancelled=args.job_status.strip().lower() == "cancelled",
            )
            _emit_json(decision.to_dict(), stdout=out, github_output=args.github_output)
            return 0

        if args.command == "wait-for-push":
            repo = _resolve_repo(args.repo)
            new_head = wait_for_push(
                get_client(), repo, args.pr, args.head_sha, config, or_green=args.or_green
            )
            _emit_json({"head_sha": new_head}, stdout=out, github_output=args.github_output)
            return 0

        if args.command == "watchdog-scan":
            repo = _resolve_repo(args.repo)
            gh = get_client()

            def _notify(pr_num: int, message: str) -> None:
                backend = create_hitl_backend(
                    config,
                    backend_override=_resolve_hitl_backend_override(None),
                    github_client=gh,
                    repo=repo,
                    issue_number=pr_num,
                )
                ctx = HitlContext.from_env(repo=repo, issue_number=pr_num)
                backend.notify(message, context=ctx)

            # The watchdog already posts its evidence-rich flag comment on the PR
            # itself; a github_comment HITL backend would duplicate that comment,
            # so only non-comment backends (slack/telegram/webhook) get the extra
            # notify.
            backend_name = _resolve_hitl_backend_override(None) or config.hitl.backend
            # REC-41 tracker sync (REC-57 widened to Jira): on a Linear- or
            # Jira-backed repo the stuck-PR needs-human outcome mirrors to the
            # linked tracker issue and the orphan sweep recovers stranded
            # claims. The tracker client is constructed lazily (via the proxy)
            # so dry runs and scans with no stuck candidates never touch the
            # tracker; github-backed repos pass None and keep the legacy
            # behavior byte-for-byte.
            scan_tracker: IssueTrackerClient | None = None
            if config.tracker.backend in ("linear", "jira"):
                scan_tracker = (
                    tracker_client
                    if tracker_client is not None
                    else _LazyIssueTrackerClient(lambda: create_issue_tracker(config))
                )
            try:
                report = run_watchdog_scan(
                    gh,
                    repo,
                    config,
                    dry_run=args.dry_run,
                    notify_callback=(
                        None if (args.dry_run or backend_name == "github_comment") else _notify
                    ),
                    tracker_client=scan_tracker,
                )
            except WatchdogAllFetchesFailedError:
                # Fail-loud stays (a lost escalation must page), but a failing
                # PR scan must not disable orphan recovery: run the
                # independent sweep best-effort before re-raising. Its
                # mutations are marker-gated/idempotent, and the next healthy
                # tick reports them.
                if scan_tracker is not None:
                    try:
                        sweep = run_orphan_sweep(
                            gh, scan_tracker, repo, config, dry_run=args.dry_run
                        )
                        err.write(
                            "WARNING: the orphan sweep ran during a failed watchdog scan "
                            f"(actions this tick: {sum(1 for c in sweep.candidates if c.action in ('requeue', 'escalate', 'escalate_no_dispatchable_state', 'escalate_state_reset_ineffective'))}; "
                            "full report discarded — the next healthy tick reports it)\n"
                        )
                    except Exception:
                        err.write(
                            "WARNING: the orphan sweep could not run during the failed "
                            "watchdog scan; it will retry on the next tick\n"
                        )
                raise
            if scan_tracker is not None:
                try:
                    sweep = run_orphan_sweep(
                        gh,
                        scan_tracker,
                        repo,
                        config,
                        dry_run=args.dry_run,
                    )
                except TrackerAPIError as exc:
                    # The sweep is a recovery backstop: tracker unavailability
                    # must not mask the PR scan above, but it must be visible
                    # in the report (and step summary) rather than silent.
                    sweep = OrphanSweepReport(
                        dry_run=args.dry_run,
                        scanned=0,
                        candidates=(),
                        skipped_reason=f"tracker_unavailable: {exc}",
                    )
                report = replace(report, orphan_sweep=sweep)
            _emit_json(report.to_dict(), stdout=out, github_output=args.github_output)
            return 0

        if args.command == "hitl-notify":
            validated_issue = (
                _validate_issue_id(args.issue, config, allow_numeric_pr=True)
                if args.issue is not None
                else None
            )
            backend = create_hitl_backend(
                config,
                backend_override=_resolve_hitl_backend_override(args.backend),
                github_client=client,
                repo=args.repo,
                issue_number=validated_issue,
            )
            ctx = HitlContext.from_env(
                repo=args.repo,
                issue_number=validated_issue,
                target_url=args.target_url,
            )
            res = backend.notify(args.message, context=ctx)
            _emit_json(res, stdout=out, github_output=args.github_output)
            return 0

        if args.command == "hitl-ask":
            validated_issue = (
                _validate_issue_id(args.issue, config, allow_numeric_pr=True)
                if args.issue is not None
                else None
            )
            backend = create_hitl_backend(
                config,
                backend_override=_resolve_hitl_backend_override(args.backend),
                github_client=client,
                repo=args.repo,
                issue_number=validated_issue,
            )
            ctx = HitlContext.from_env(
                repo=args.repo,
                issue_number=validated_issue,
                target_url=args.target_url,
            )
            timeout_s = (
                args.timeout if args.timeout is not None else config.hitl.question_timeout_seconds
            )
            reply = backend.ask(args.question, timeout_s=timeout_s, context=ctx)
            if args.github_output:
                write_github_outputs(args.github_output, {"reply": reply})
            out.write(reply + "\n")
            return 0

        if args.command == "tracker-get-issue":
            issue_id = _validate_issue_id(args.issue, config)
            tracker = get_tracker(config, args.repo)
            issue = tracker.get_issue(str(issue_id))
            # Trusted W1 pre-step support (REC-39): the workflow renders the
            # issue body plus recent comments into the worker prompt so the
            # agent shell never needs tracker credentials (LINEAR_API_KEY /
            # JIRA_EMAIL + JIRA_API_TOKEN stay out of the untrusted agent
            # environment). Comments reuse the exact normalized contract
            # `markers.py` reads (`user.login`, `body`, `created_at`) — same
            # shape on GitHub, Linear, and Jira.
            comments = tracker.list_issue_comments(str(issue_id))
            payload = {
                **issue.to_dict(),
                "state": issue.state_name,
                "comments": comments,
            }
            _emit_json(payload, stdout=out, github_output=args.github_output)
            return 0

        if args.command == "tracker-comment":
            issue_id = _validate_issue_id(args.issue, config)
            body = _resolve_comment_body(args.body, args.body_file, stdin=inp)
            tracker = get_tracker(config, args.repo)
            comment = tracker.post_issue_comment(str(issue_id), body)
            comment_id = str(comment.get("id") or "") if isinstance(comment, dict) else ""
            payload = {
                "ok": True,
                "issue_id": str(issue_id),
                "comment_id": comment_id,
            }
            _emit_json(payload, stdout=out, github_output=args.github_output)
            return 0

        if args.command == "tracker-label":
            issue_id = _validate_issue_id(args.issue, config)
            to_add = list(dict.fromkeys(_flatten_label_args(args.add)))
            to_remove = list(dict.fromkeys(_flatten_label_args(args.remove)))
            if not to_add and not to_remove:
                raise ValueError("Provide at least one --add <LABEL> or --remove <LABEL>")
            overlap = set(to_add) & set(to_remove)
            if overlap:
                raise ValueError(
                    "Cannot --add and --remove the same label(s) in one call: "
                    f"{', '.join(sorted(overlap))}"
                )
            tracker = get_tracker(config, args.repo)
            # Atomicity & ordering note: the IssueTrackerClient protocol
            # exposes add and remove separately, so a combined invocation is
            # NOT a single transaction. Adds run FIRST, so a failure mid-loop
            # leaves the issue already claimed while still intake-eligible —
            # the dispatch-unsafe window (a concurrent poller dispatch could
            # double-claim). Phase 3 must therefore never build dispatch or
            # intake decisions on top of this two-step call; a single-mutation
            # add+remove belongs to the Phase-3 mirroring consolidation
            # (REC-39/REC-41). (Remove-first would invert the window to
            # "temporarily invisible to the poller", which is safer for
            # intake claims but drops add-needs-human escalations into silent
            # limbo — a generic subcommand cannot know label roles, so the
            # ordering stays add-first and the constraint is documented.)
            # Convergence: re-running the SAME invocation converges after
            # TRANSIENT failures. A deterministic failure (e.g. a label name
            # that does not exist — Linear refuses it fail-closed in
            # `_resolve_label_id`) fails identically on every retry, leaving
            # the mixed state in place until the configuration is fixed.
            if to_add:
                tracker.add_labels(str(issue_id), to_add)
            for label_name in to_remove:
                tracker.remove_label(str(issue_id), label_name)
            payload = {
                "ok": True,
                "issue_id": str(issue_id),
                "added": to_add,
                "removed": to_remove,
            }
            _emit_json(payload, stdout=out, github_output=args.github_output)
            return 0

        if args.command == "tracker-set-state":
            issue_id = _validate_issue_id(args.issue, config)
            state_name = args.state.strip()
            tracker = get_tracker(config, args.repo)
            tracker.set_workflow_state(str(issue_id), state_name)
            payload = {
                "ok": True,
                "issue_id": str(issue_id),
                "state": state_name,
                "noop": not bool(state_name),
            }
            _emit_json(payload, stdout=out, github_output=args.github_output)
            return 0

        if args.command == "tracker-list-ready":
            if args.limit < 0:
                raise ValueError(f"--limit must be non-negative, got {args.limit}")
            tracker = get_tracker(config, args.repo)
            if config.tracker.backend == "jira":
                # REC-77 fail-closed auth gate (the poller's tick probe):
                # Jira's JQL search answers a DEAD Basic credential with
                # HTTP 200 and an empty issues list, and issue-rooted
                # endpoints report no-permission as HTTP 404 — listing alone
                # cannot detect auth death, so a scheduled poller would
                # silently idle instead of alarming. `verify_credentials`
                # probes `GET /rest/api/3/myself` (the one endpoint that
                # answers 401 on bad auth) exactly once per invocation. When
                # [jira].worker_author_id is configured, the probe's
                # accountId must match it: comment-authorship checks
                # (markers.py) compare that identity, so a token belonging
                # to the WRONG account must fail this tick closed, never
                # list issues. The linear path is untouched (Linear answers
                # bad bearer keys with a real HTTP 401 on every endpoint).
                account_id = tracker.verify_credentials()
                expected_account_id = config.jira.worker_author_id
                if expected_account_id and account_id != expected_account_id:
                    raise JiraAPIError(
                        f"Jira credential accountId {account_id!r} does not match "
                        f"configured [jira].worker_author_id "
                        f"{expected_account_id!r}; failing closed "
                        "(comment-authorship checks depend on this identity)"
                    )
            ready_issues = tracker.list_ready_issues(
                config.labels.ready_for_work,
                limit=args.limit,
            )
            blocking_labels = {
                config.labels.needs_human,
                config.labels.workflow_changes,
                # `ai_pr` is stamped on the tracker issue at PR creation (W1
                # mirror) and intentionally never removed: a PR that was later
                # closed unmerged must not silently re-enter the intake pool
                # and re-loop every poller tick (work was already attempted).
                config.labels.ai_pr,
                *config.labels.container_labels,
            }
            # Intake-state allowlist per backend (REC-57): Linear narrows on
            # state *types*, Jira on state *categories* (`TrackerIssue.state_type`
            # carries the normalized value for both), and github has no
            # workflow states to gate on (always allowed).
            backend = config.tracker.backend
            if backend == "linear":
                allowed_tracker_states: set[str] | None = set(
                    config.linear.intake_allowed_state_types
                )
            elif backend == "jira":
                allowed_tracker_states = set(config.jira.intake_allowed_state_categories)
            else:
                allowed_tracker_states = None
            items: list[dict[str, Any]] = []
            for issue in ready_issues:
                issue_label_set = set(issue.labels)
                has_ready = config.labels.ready_for_work in issue_label_set
                has_blocking = bool(blocking_labels & issue_label_set)
                state_allowed = (
                    issue.state_type in allowed_tracker_states
                    if allowed_tracker_states is not None
                    else True
                )
                items.append(
                    {
                        **issue.to_dict(),
                        "state": issue.state_name,
                        "branch": f"{config.repo.branch_prefix}{issue.identifier}",
                        "eligible": (
                            issue.is_open and has_ready and state_allowed and not has_blocking
                        ),
                    }
                )
            payload = {
                "tracker_backend": config.tracker.backend,
                "ready_label": config.labels.ready_for_work,
                "branch_prefix": config.repo.branch_prefix,
                "default_branch": config.repo.default_branch,
                "count": len(items),
                "issues": items,
            }
            # $GITHUB_OUTPUT carries the poller-relevant fields only. Issue
            # descriptions are attacker-writable free text; listing up to
            # `MAX_PAGES * 50 = 2500` of them unbounded could blow past
            # GitHub's ~1 MB step-output budget and truncate the JSON the
            # Phase-3 poller parses. The stdout JSON keeps full descriptions
            # for human inspection and single-issue prompt building.
            output_items = [
                {key: value for key, value in item.items() if key != "description"}
                for item in items
            ]
            _emit_json(
                payload,
                stdout=out,
                github_output=args.github_output,
                output_fields={
                    "tracker_backend": config.tracker.backend,
                    "count": len(items),
                    "issues": output_items,
                },
            )
            return 0

        if args.command == "tracker-mirror-outcome":
            # Documented no-op contract (REC-41): the calling workflow's
            # GitHub-side escalation already happened unconditionally, so the
            # mirror is invoked at every escalation point without backend
            # branching in shell. An empty linked issue (unmatched branch
            # prefix, fork PR, GitHub-numeric link) is a SUCCESSFUL no-op,
            # never an error; so is a tracker backend that cannot mirror
            # (github — kept as the documented `backend_not_linear` string,
            # matching mirroring.py's contract and REC-62's decision to not
            # rename it). Linear and Jira mirror for real.
            linked_issue = (args.issue or "").strip()
            if not linked_issue:
                payload = MirrorOutcomeResult(
                    ok=True,
                    issue_id="",
                    outcome=args.outcome,
                    noop="no_linked_issue",
                ).to_dict()
                _emit_json(payload, stdout=out, github_output=args.github_output)
                return 0
            if config.tracker.backend not in ("linear", "jira"):
                payload = MirrorOutcomeResult(
                    ok=True,
                    issue_id=linked_issue,
                    outcome=args.outcome,
                    noop="backend_not_linear",
                ).to_dict()
                _emit_json(payload, stdout=out, github_output=args.github_output)
                return 0
            # REC-79: with `[tracker].mirror_pr_lifecycle = false`, approved
            # mirroring is a documented no-op (`noop="mirror_disabled"`,
            # matching mirroring.py): routine PR-lifecycle transitions are
            # delegated to the native Linear/Jira GitHub integrations, so W4
            # can keep invoking unconditionally without tracker credentials
            # or network calls. Needs-human escalations always run.
            if args.outcome == "approved" and not config.tracker.mirror_pr_lifecycle:
                payload = MirrorOutcomeResult(
                    ok=True,
                    issue_id=linked_issue,
                    outcome="approved",
                    noop="mirror_disabled",
                ).to_dict()
                _emit_json(payload, stdout=out, github_output=args.github_output)
                return 0
            issue_id = _validate_issue_id(linked_issue, config)
            tracker = get_tracker(config, args.repo)
            result = mirror_tracker_outcome(
                tracker,
                config,
                issue_id=str(issue_id),
                outcome=args.outcome,
                pr_number=args.pr,
                pr_url=args.pr_url,
                reason=args.reason,
            )
            _emit_json(result.to_dict(), stdout=out, github_output=args.github_output)
            return 0

        raise ValueError(f"Unknown command: {args.command}")

    except (
        ConfigError,
        GitHubAPIError,
        TrackerAPIError,
        LinearAPIError,
        # Belt-and-braces only: JiraAPIError subclasses TrackerAPIError
        # (already caught above and in the watchdog sweep's handler), listed
        # next to LinearAPIError so both tracker backends read symmetrically.
        JiraAPIError,
        PromptRenderError,
        HitlError,
        InitError,
        WatchdogAllFetchesFailedError,
        ValueError,
        OSError,
    ) as exc:
        err.write(f"ERROR: {exc}\n")
        return 1


def main() -> None:
    raise SystemExit(run_cli())


if __name__ == "__main__":
    main()
