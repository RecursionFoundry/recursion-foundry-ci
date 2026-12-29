"""End-to-end offline tests for the `rf-ci` CLI subcommands and `$GITHUB_OUTPUT` writer."""

from __future__ import annotations

import functools
import io
import json
import re
from pathlib import Path
from typing import Any

import pytest

from recursion_foundry_ci.checks import wait_for_checks
from recursion_foundry_ci.cli import run_cli, write_github_outputs
from recursion_foundry_ci.config import load_config
from recursion_foundry_ci.github import GitHubAPIError
from recursion_foundry_ci.jira import JiraAPIError, JiraAuthError, JiraNotFoundError
from recursion_foundry_ci.linear import LinearAPIError, LinearNotFoundError, UrllibLinearClient
from recursion_foundry_ci.markers import MARKER_DEFERRED_WORKFLOWS
from recursion_foundry_ci.tracker import (
    IssueTrackerClient,
    TrackerAPIError,
)
from tests.conftest import FakeGitHubClient, FakeIssueTrackerClient, make_tracker_issue

REPO_ROOT = Path(__file__).resolve().parent.parent
DOGFOOD_CFG = str(REPO_ROOT / ".agentic-ci.toml")


def _invoke(
    argv: list[str],
    *,
    client: FakeGitHubClient | None = None,
    tracker_client: IssueTrackerClient | None = None,
    stdin_text: str = "",
) -> tuple[int, str, str]:
    inp = io.StringIO(stdin_text)
    out = io.StringIO()
    err = io.StringIO()
    code = run_cli(
        argv,
        client=client,
        tracker_client=tracker_client,
        stdin=inp,
        stdout=out,
        stderr=err,
    )
    return code, out.getvalue(), err.getvalue()


def test_write_github_outputs_handles_booleans_and_multiline_heredoc(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    out_file = tmp_path / "github_output.txt"
    write_github_outputs(
        out_file,
        {
            "ok": True,
            "skip": False,
            "nul_stripped": "a\x00b",
            "details": "Unit Tests=success\nLint=failure",
        },
    )
    content = out_file.read_text(encoding="utf-8")
    assert "ok=true\n" in content
    assert "skip=false\n" in content
    assert "nul_stripped=ab\n" in content
    assert "\x00" not in content
    assert "details<<RF_CI_EOF_" in content
    assert "Unit Tests=success\nLint=failure\n" in content

    # Delimiter collision retry: if secrets.token_hex produces a token already
    # embedded in the payload, write_github_outputs retries until unique.
    seq = iter(["deadbeef00000000", "cafebabe11111111"])
    monkeypatch.setattr("recursion_foundry_ci.cli.secrets.token_hex", lambda _n: next(seq))
    collision_file = tmp_path / "collision.txt"
    write_github_outputs(collision_file, {"body": "line1\nRF_CI_EOF_deadbeef00000000\nline2"})
    collision_text = collision_file.read_text(encoding="utf-8")
    assert "body<<RF_CI_EOF_cafebabe11111111\n" in collision_text


def test_cli_validate_config_and_github_output(tmp_path: Path) -> None:
    gh_out = tmp_path / "out.txt"
    code, stdout, stderr = _invoke(
        ["--config", DOGFOOD_CFG, "--github-output", str(gh_out), "validate-config"]
    )
    assert code == 0, stderr
    data = json.loads(stdout)
    assert data["valid"] is True
    assert data["config"]["repo"]["default_branch"] == "main"
    gh_content = gh_out.read_text(encoding="utf-8")
    assert "valid=true" in gh_content
    # Dogfood config (REC-53) ships the Linear intake backend explicitly.
    assert "tracker_backend=linear" in gh_content
    assert "linear_team_key=REC" in gh_content


def test_cli_validate_config_emits_tracker_backend_and_linear_team_key(tmp_path: Path) -> None:
    cfg = tmp_path / "tracker.toml"
    cfg.write_text(
        '[checks]\nrequired = ["Guardrails"]\n'
        '[hitl]\nbackend = "slack"\n'
        '[tracker]\nbackend = "linear"\n'
        '[linear]\nteam_key = "REC"\nworker_author_name = "rf-ci-worker"\n',
        encoding="utf-8",
    )
    gh_out = tmp_path / "out.txt"
    code, stdout, stderr = _invoke(
        ["--config", str(cfg), "--github-output", str(gh_out), "validate-config"]
    )
    assert code == 0, stderr
    data = json.loads(stdout)
    assert data["config"]["tracker"]["backend"] == "linear"
    assert data["config"]["tracker"]["mirror_pr_lifecycle"] is False
    assert data["config"]["linear"]["team_key"] == "REC"
    content = gh_out.read_text(encoding="utf-8")
    assert "tracker_backend=linear" in content
    assert "tracker_mirror_pr_lifecycle=false" in content
    assert "linear_team_key=REC" in content
    assert "linear_worker_author_name=rf-ci-worker" in content
    assert "label_ready_for_work=Ready for work" in content


def test_cli_validate_config_emits_mirror_pr_lifecycle_true(tmp_path: Path) -> None:
    """REC-79: the toggle round-trips as `tracker_mirror_pr_lifecycle=true`."""
    cfg = tmp_path / "tracker.toml"
    cfg.write_text(
        '[checks]\nrequired = ["Guardrails"]\n'
        '[hitl]\nbackend = "slack"\n'
        '[tracker]\nbackend = "linear"\nmirror_pr_lifecycle = true\n'
        '[linear]\nteam_key = "REC"\nworker_author_name = "rf-ci-worker"\n',
        encoding="utf-8",
    )
    gh_out = tmp_path / "out.txt"
    code, stdout, stderr = _invoke(
        ["--config", str(cfg), "--github-output", str(gh_out), "validate-config"]
    )
    assert code == 0, stderr
    data = json.loads(stdout)
    assert data["config"]["tracker"]["mirror_pr_lifecycle"] is True
    assert "tracker_mirror_pr_lifecycle=true" in gh_out.read_text(encoding="utf-8")


def test_cli_preflight_scan_checks_reviews_recovery_watchdog_prompt_and_hitl(
    fake_client: FakeGitHubClient,
    tmp_path: Path,
) -> None:
    # Numeric GitHub-issue CLI behavior is pinned against the github-backend
    # control config (the live dogfood config now ships Linear intake).
    github_cfg = str(_write_github_cfg(tmp_path))
    # Setup fake repository state
    fake_client.issues[7] = {"number": 7, "state": "open", "labels": [{"name": "Ready for work"}]}
    fake_client.prs[7] = {
        "number": 7,
        "state": "OPEN",
        "labels": [{"name": "ai-pr"}],
        "head": {"ref": "agent/issue-7", "sha": "sha-7", "repo": {"full_name": "org/repo"}},
        "base": {"ref": "main", "repo": {"full_name": "org/repo"}},
    }
    fake_client.pr_files[7] = [{"filename": "src/ok.py"}]
    fake_client.check_runs["sha-7"] = [
        {
            "name": "Guardrails",
            "status": "completed",
            "conclusion": "success",
            "started_at": "2026-10-01T00:00:00Z",
        },
        {
            "name": "Secret Scan",
            "status": "completed",
            "conclusion": "success",
            "started_at": "2026-10-01T00:00:00Z",
        },
    ]
    fake_client.reviews[7] = [
        {
            "id": 1,
            "user": {"login": "storytime-reviewer[bot]"},
            "state": "APPROVED",
            "commit_id": "sha-7",
            "submitted_at": "2026-10-01T01:00:00Z",
        }
    ]
    fake_client.commits["sha-7"] = {"commit": {"committer": {"date": "2026-10-01T00:30:00Z"}}}
    fake_client.comments[7] = []

    # preflight-issue
    code, out, err = _invoke(
        ["--config", github_cfg, "preflight-issue", "--repo", "org/repo", "--issue", "7"],
        client=fake_client,
    )
    assert code == 0, err
    assert json.loads(out)["proceed"] is True

    # preflight-pr
    code, out, err = _invoke(
        [
            "--config",
            github_cfg,
            "preflight-pr",
            "--repo",
            "org/repo",
            "--pr",
            "7",
        ],
        client=fake_client,
    )
    assert code == 0, err
    assert json.loads(out)["proceed"] is True

    # scan-protected-paths (clean -> 0, violation -> 2)
    code, out, err = _invoke(
        ["--config", github_cfg, "scan-protected-paths", "--repo", "org/repo", "--pr", "7"],
        client=fake_client,
    )
    assert code == 0, err
    assert json.loads(out)["clean"] is True

    fake_client.pr_files[7] = [{"filename": ".github/workflows/ci.yml"}]
    code, out, _ = _invoke(
        ["--config", github_cfg, "scan-protected-paths", "--repo", "org/repo", "--pr", "7"],
        client=fake_client,
    )
    assert code == 2
    assert json.loads(out)["clean"] is False

    # --after-ci-fix: scan only after a W5 fix, and only a PR
    scan = ["--config", github_cfg, "scan-protected-paths", "--repo", "org/repo"]
    code, out, _ = _invoke([*scan, "--pr", "7", "--after-ci-fix"], client=fake_client)
    assert (code, json.loads(out)["skipped"]) == (0, True)
    fake_client.errors["list_issue_comments"] = GitHubAPIError("boom")
    code, _, _ = _invoke([*scan, "--pr", "7", "--after-ci-fix"], client=fake_client)
    assert code == 1
    del fake_client.errors["list_issue_comments"]
    code, _, err = _invoke([*scan, "--head", "x", "--after-ci-fix"], client=fake_client)
    assert code == 1 and "requires --pr" in err

    # evaluate-checks
    code, out, err = _invoke(
        ["--config", github_cfg, "evaluate-checks", "--repo", "org/repo", "--ref", "sha-7"],
        client=fake_client,
    )
    assert code == 0, err
    assert json.loads(out)["all_green"] is True

    # review-state
    code, out, err = _invoke(
        [
            "--config",
            github_cfg,
            "review-state",
            "--repo",
            "org/repo",
            "--pr",
            "7",
            "--review-commit-id",
            "sha-7",
            "--check-stale-approved",
        ],
        client=fake_client,
    )
    assert code == 0, err
    rev_data = json.loads(out)
    assert rev_data["has_verdict_for_head"] is True
    assert rev_data["approval_fresh"] is True
    assert rev_data["approved_label_stale"] is False

    # decide-pr-body
    code, out, err = _invoke(
        ["--config", github_cfg, "decide-pr-body", "--repo", "org/repo", "--issue", "7"],
        client=fake_client,
    )
    assert code == 0, err
    assert json.loads(out)["closes_issue"] is True

    # decide-no-verdict
    code, out, err = _invoke(
        [
            "--config",
            github_cfg,
            "decide-no-verdict",
            "--repo",
            "org/repo",
            "--pr",
            "7",
            "--head-sha",
            "sha-7",
        ],
        client=fake_client,
    )
    assert code == 0, err
    assert json.loads(out)["action"] == "none"

    # decide-noop-round
    code, out, err = _invoke(
        [
            "--config",
            github_cfg,
            "decide-noop-round",
            "--repo",
            "org/repo",
            "--pr",
            "7",
            "--before-sha",
            "sha-7",
            "--reviewer",
            "storytime-reviewer[bot]",
        ],
        client=fake_client,
    )
    assert code == 0, err
    assert json.loads(out)["action"] == "reclaim"

    # watchdog-scan (dry-run): W4 has labelled the current-head approval, so it is healthy
    fake_client.prs[7]["labels"].append({"name": "ai-approved"})
    code, out, err = _invoke(
        ["--config", github_cfg, "watchdog-scan", "--repo", "org/repo", "--dry-run"],
        client=fake_client,
    )
    assert code == 0, err
    assert json.loads(out)["flagged_prs"] == []

    # render-prompt
    tpl = tmp_path / "prompt.md"
    tpl.write_text("Fix #${ISSUE} ($SHELL_VAR)", encoding="utf-8")
    code, out, err = _invoke(
        [
            "render-prompt",
            "--template",
            str(tpl),
            "--allow",
            "ISSUE",
            "--require",
            "ISSUE",
            "--var",
            "ISSUE=7",
        ]
    )
    assert code == 0, err
    assert out == "Fix #7 ($SHELL_VAR)"

    # hitl-notify (noop)
    code, out, err = _invoke(
        ["--config", github_cfg, "hitl-notify", "--backend", "noop", "Hello operator"]
    )
    assert code == 0, err
    assert json.loads(out)["delivered"] is True


def test_cli_rf_ci_config_env_override_and_flag_precedence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env_cfg = tmp_path / "control-plane.toml"
    env_cfg.write_text(
        '[repo]\ndefault_branch = "from-env"\n\n[checks]\nrequired = ["Guardrails"]\n',
        encoding="utf-8",
    )
    flag_cfg = tmp_path / "explicit.toml"
    flag_cfg.write_text(
        '[repo]\ndefault_branch = "from-flag"\n\n[checks]\nrequired = ["Guardrails"]\n',
        encoding="utf-8",
    )

    monkeypatch.setenv("RF_CI_CONFIG", str(env_cfg))

    # Without --config, RF_CI_CONFIG is honored even if cwd has no .agentic-ci.toml.
    monkeypatch.chdir(tmp_path)
    code, out, err = _invoke(["validate-config"])
    assert code == 0, err
    assert json.loads(out)["config"]["repo"]["default_branch"] == "from-env"

    # Explicit --config flag takes precedence over RF_CI_CONFIG.
    code, out, err = _invoke(["--config", str(flag_cfg), "validate-config"])
    assert code == 0, err
    assert json.loads(out)["config"]["repo"]["default_branch"] == "from-flag"


def test_cli_hitl_backend_env_override_empty_fallback_and_flag_precedence(
    fake_client: FakeGitHubClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg_path = tmp_path / "agentic.toml"
    cfg_path.write_text(
        '[checks]\nrequired = ["Guardrails"]\n\n[hitl]\nbackend = "github_comment"\n',
        encoding="utf-8",
    )

    # 1. RF_CI_HITL_BACKEND overrides config backend for hitl-notify.
    monkeypatch.setenv("RF_CI_HITL_BACKEND", "noop")
    code, out, err = _invoke(
        ["--config", str(cfg_path), "hitl-notify", "Via env noop"],
        client=fake_client,
    )
    assert code == 0, err
    assert json.loads(out)["backend"] == "noop"
    assert fake_client.posted_comments == []

    # 2. RF_CI_HITL_BACKEND overrides config backend for hitl-ask too (noop fails with NoopBackend error, not github_comment).
    code, _out, err = _invoke(
        ["--config", str(cfg_path), "hitl-ask", "Question?"],
        client=fake_client,
    )
    assert code == 1
    assert "NoopBackend" in err
    assert fake_client.posted_comments == []

    # 3. Empty string RF_CI_HITL_BACKEND="" falls back to config.hitl.backend ("github_comment").
    monkeypatch.setenv("RF_CI_HITL_BACKEND", "")
    code, out, err = _invoke(
        [
            "--config",
            str(cfg_path),
            "hitl-notify",
            "--repo",
            "org/repo",
            "--issue",
            "12",
            "Fallback to config",
        ],
        client=fake_client,
    )
    assert code == 0, err
    assert json.loads(out)["backend"] == "github_comment"
    assert len(fake_client.posted_comments) == 1

    # 4. Explicit --backend flag takes precedence over non-empty RF_CI_HITL_BACKEND.
    monkeypatch.setenv("RF_CI_HITL_BACKEND", "telegram")
    code, out, err = _invoke(
        ["--config", str(cfg_path), "hitl-notify", "--backend", "noop", "Explicit flag wins"],
        client=fake_client,
    )
    assert code == 0, err
    assert json.loads(out)["backend"] == "noop"


def test_watchdog_scan_does_not_double_post_with_github_comment_backend(
    fake_client: FakeGitHubClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The watchdog's flag comment and the github_comment HITL notification land
    on the same PR — the HITL notify must be skipped to avoid double-posting."""
    import recursion_foundry_ci.cli as cli_mod
    from tests.test_watchdog import _cr_reviews, _stuck_pr

    # Agents running pytest from inside the run-agent runtime inherit
    # RF_CI_HITL_BACKEND (the orchestrator's HITL wiring); that env override
    # must not leak in and change this test's github_comment backend contract.
    monkeypatch.delenv("RF_CI_HITL_BACKEND", raising=False)

    calls: list[tuple[object, ...]] = []

    fake_client.prs[77] = _stuck_pr(77)
    fake_client.reviews[77] = _cr_reviews("2026-10-10T06:00:00Z")
    fake_client.workflow_runs_by_sha["sha-77"] = []
    fake_client.workflow_runs_by_branch["agent/issue-77"] = []
    fake_client.check_runs["sha-77"] = []
    fake_client.issue_events[77] = []
    fake_client.comments[77] = []

    def spy(*args: object, **kwargs: object) -> None:
        calls.append(args)

    monkeypatch.setattr(cli_mod, "create_hitl_backend", spy)

    code, out, err = _invoke(
        ["--config", str(_write_github_cfg(tmp_path)), "watchdog-scan", "--repo", "org/repo"],
        client=fake_client,
    )
    assert code == 0, err
    report = json.loads(out)
    assert report["flagged_prs"] == [77]
    # Exactly ONE comment posted on the PR (the watchdog flag), and the HITL
    # notify callback was never invoked (a raising spy would be swallowed by
    # the scan's contextlib.suppress, so assert on the call record, not the raise).
    assert len(fake_client.posted_comments) == 1
    assert calls == []


def test_cli_w5_ci_gate_budget_and_post_run_subcommands(
    fake_client: FakeGitHubClient,
    tmp_path: Path,
) -> None:
    fake_client.prs[12] = {
        "number": 12,
        "state": "OPEN",
        "labels": [{"name": "ai-pr"}, {"name": "ai-approved"}],
        "head": {"ref": "agent/issue-12", "sha": "sha-new", "repo": {"full_name": "org/repo"}},
        "base": {"ref": "main", "repo": {"full_name": "org/repo"}},
    }
    fake_client.reviews[12] = [
        {
            "id": 1,
            "user": {"login": "storytime-reviewer[bot]"},
            "state": "APPROVED",
            "commit_id": "sha-old",
            "submitted_at": "2026-10-01T01:00:00Z",
        }
    ]
    fake_client.commits["sha-new"] = {"commit": {"committer": {"date": "2026-10-01T02:00:00Z"}}}
    fake_client.comments[12] = []

    # decide-ci-gate: stale ai-approved overrides blocked_label:ai-approved -> process_ci=True
    gate_out = tmp_path / "gate_out.txt"
    code, out, err = _invoke(
        [
            "--config",
            DOGFOOD_CFG,
            "--github-output",
            str(gate_out),
            "decide-ci-gate",
            "--repo",
            "org/repo",
            "--pr",
            "12",
            "--run-sha",
            "sha-new",
            "--preflight-proceed",
            "false",
            "--preflight-reason",
            "blocked_label:ai-approved",
            "--preflight-head-sha",
            "sha-new",
            "--preflight-labels",
            '["ai-pr", "ai-approved"]',
        ],
        client=fake_client,
    )
    assert code == 0, err
    gate_data = json.loads(out)
    assert gate_data["stale_run"] is False
    assert gate_data["has_approved"] is True
    assert gate_data["approved_stale"] is True
    assert gate_data["process_ci"] is True
    assert "process_ci=true" in gate_out.read_text(encoding="utf-8")

    # decide-ci-gate: mismatched run_sha marks stale_run and blocks processing
    code, out, err = _invoke(
        [
            "--config",
            DOGFOOD_CFG,
            "decide-ci-gate",
            "--repo",
            "org/repo",
            "--pr",
            "12",
            "--run-sha",
            "sha-old",
            "--preflight-proceed",
            "true",
            "--preflight-reason",
            "ok",
            "--preflight-head-sha",
            "sha-new",
            "--preflight-labels",
            '["ai-pr"]',
        ],
        client=fake_client,
    )
    assert code == 0, err
    assert json.loads(out)["stale_run"] is True
    assert json.loads(out)["process_ci"] is False

    # decide-ci-budget: within budget -> run_fix
    budget_out = tmp_path / "budget_out.txt"
    code, out, err = _invoke(
        [
            "--config",
            DOGFOOD_CFG,
            "--github-output",
            str(budget_out),
            "decide-ci-budget",
            "--repo",
            "org/repo",
            "--pr",
            "12",
        ],
        client=fake_client,
    )
    assert code == 0, err
    budget_data = json.loads(out)
    assert budget_data["run_fix"] is True
    assert budget_data["next_attempt"] == 1
    assert "run_fix=true" in budget_out.read_text(encoding="utf-8")

    # decide-ci-post-run: unchanged SHA with worker success and a red check -> escalate
    required = load_config(Path(DOGFOOD_CFG)).checks.required
    fake_client.check_runs["sha-new"] = [
        {"name": name, "status": "completed", "conclusion": "failure"} for name in required
    ]
    code, out, err = _invoke(
        [
            "--config",
            DOGFOOD_CFG,
            "decide-ci-post-run",
            "--repo",
            "org/repo",
            "--pr",
            "12",
            "--before-sha",
            "sha-new",
            "--worker-outcome",
            "success",
        ],
        client=fake_client,
    )
    assert code == 0, err
    post_data = json.loads(out)
    assert post_data["escalate"] is True
    assert post_data["reason"] == "unchanged_head_sha"

    # decide-ci-post-run: the worker pushed -> no escalation
    worker = load_config(Path(DOGFOOD_CFG)).bots.commit_author_email
    commit = {"sha": "sha-new", "commit": {"committer": {"email": worker}}}
    fake_client.compares["sha-old", "sha-new"] = {"commits": [commit]}
    code, out, err = _invoke(
        [
            "--config",
            DOGFOOD_CFG,
            "decide-ci-post-run",
            "--repo",
            "org/repo",
            "--pr",
            "12",
            "--before-sha",
            "sha-old",
            "--worker-outcome",
            "success",
        ],
        client=fake_client,
    )
    assert code == 0, err
    assert json.loads(out)["escalate"] is False


def _write_github_cfg(tmp_path: Path) -> Path:
    """GitHub-backend control config capturing the pre-REC-53 dogfood defaults
    that github-behavioral tests exercise (branch prefix, bots logins, labels,
    checks, limits, protected paths, github_comment HITL). Faithful subset for
    those tests, not a byte-for-byte copy of the old config: the `[agent]`
    section is omitted (identical defaults, nothing reads it here)."""
    cfg = tmp_path / "github.toml"
    cfg.write_text(
        '[repo]\ndefault_branch = "main"\nbranch_prefix = "agent/issue-"\n'
        '[bots]\nworker_login = "storytime-opencode-worker[bot]"\n'
        'reviewer_login = "storytime-reviewer[bot]"\n'
        'commit_author_name = "storytime-opencode-worker[bot]"\n'
        'commit_author_email = "storytime-opencode-worker[bot]@users.noreply.github.com"\n'
        '[labels]\nready_for_work = "Ready for work"\nai_pr = "ai-pr"\n'
        'review_requested = "ai-review-requested"\nreview_pending = "ai-review-pending"\n'
        'approved = "ai-approved"\nneeds_human = "needs-human"\n'
        'workflow_changes = "workflow-changes"\ncontainer_labels = ["epic", "initiative"]\n'
        '[checks]\nrequired = ["Guardrails", "Secret Scan"]\n'
        'green_conclusions = ["success", "neutral", "skipped"]\n'
        "poll_interval_seconds = 15\npoll_timeout_seconds = 1800\n"
        "[limits]\nreview_no_verdict_retries = 2\nci_fix_retries = 2\n"
        "review_round_limit = 7\nwatchdog_grace_minutes = 180\nwatchdog_max_prs = 25\n"
        '[security]\nprotected_paths = ["^\\\\.github/", "^\\\\.opencode/", '
        '"^\\\\.gitleaks\\\\.toml$", "^\\\\.agentic-ci\\\\.toml$"]\n'
        '[hitl]\nbackend = "github_comment"\nquestion_timeout_seconds = 5400\n',
        encoding="utf-8",
    )
    return cfg


def _write_linear_cfg(
    tmp_path: Path,
    *,
    team_key: str = "REC",
    mirror_pr_lifecycle: bool = False,
    worker_author_name: str = "rf-ci-worker",
) -> Path:
    cfg = tmp_path / "linear.toml"
    cfg.write_text(
        '[repo]\nbranch_prefix = "agent/"\n'
        '[checks]\nrequired = ["Guardrails"]\n'
        '[hitl]\nbackend = "noop"\n'
        '[tracker]\nbackend = "linear"\n'
        f"mirror_pr_lifecycle = {str(mirror_pr_lifecycle).lower()}\n"
        f'[linear]\nteam_key = "{team_key}"\nworker_author_name = "{worker_author_name}"\n'
        'state_needs_human = "Needs Human"\nstate_in_review = "In Review"\n'
        'state_ready = "Backlog"\n',
        encoding="utf-8",
    )
    return cfg


def _write_jira_cfg(
    tmp_path: Path,
    *,
    project_key: str = "PROJ",
    state_in_progress: str = "In Progress",
    state_in_review: str = "In Review",
    state_needs_human: str = "Needs Human",
    state_done: str = "Done",
    state_ready: str = "To Do",
    mirror_pr_lifecycle: bool = False,
) -> Path:
    """Jira-backend config mirroring `_write_linear_cfg`'s shape (REC-57).

    The five `[jira]` state names are parameters; `ready_for_work` is
    space-free ("ready-for-work") because Jira labels forbid spaces.
    """
    cfg = tmp_path / "jira.toml"
    cfg.write_text(
        '[repo]\nbranch_prefix = "agent/"\n'
        '[checks]\nrequired = ["Guardrails"]\n'
        '[hitl]\nbackend = "noop"\n'
        '[tracker]\nbackend = "jira"\n'
        f"mirror_pr_lifecycle = {str(mirror_pr_lifecycle).lower()}\n"
        '[labels]\nready_for_work = "ready-for-work"\n'
        f'[jira]\nbase_url = "https://jira.example.com"\nproject_key = "{project_key}"\n'
        'worker_author_id = "jira-worker-account-id"\n'
        f'state_in_progress = "{state_in_progress}"\n'
        f'state_in_review = "{state_in_review}"\n'
        f'state_needs_human = "{state_needs_human}"\n'
        f'state_done = "{state_done}"\n'
        f'state_ready = "{state_ready}"\n',
        encoding="utf-8",
    )
    return cfg


def test_cli_issue_id_validation_per_backend(
    fake_client: FakeGitHubClient,
    fake_tracker: FakeIssueTrackerClient,
    tmp_path: Path,
) -> None:
    linear_cfg = str(_write_linear_cfg(tmp_path))

    # GitHub backend rejects Linear/non-canonical identifiers across all --issue commands.
    github_cfg = str(_write_github_cfg(tmp_path))
    for cmd_args in (
        ["preflight-issue", "--repo", "org/repo", "--issue", "REC-42"],
        ["preflight-issue", "--repo", "org/repo", "--issue", "007"],
        ["preflight-issue", "--repo", "org/repo", "--issue", " 42"],
        ["preflight-issue", "--repo", "org/repo", "--issue", "0"],
        ["decide-pr-body", "--repo", "org/repo", "--issue", "REC-42"],
        ["hitl-notify", "--backend", "noop", "--issue", "REC-42", "msg"],
        ["hitl-ask", "--backend", "noop", "--issue", "REC-42", "q?"],
        ["tracker-get-issue", "--repo", "org/repo", "--issue", "REC-42"],
    ):
        code, _out, err = _invoke(["--config", github_cfg, *cmd_args], client=fake_client)
        assert code == 1
        assert "numeric GitHub issue number" in err

    # Linear backend rejects bare numeric on issue-only commands, lowercase keys,
    # leading zeros, surrounding whitespace, and foreign team prefixes.
    for bad_id in ("42", "rec-42", "REC-0", "REC-007", " REC-42", "OTHER-42"):
        for subcmd in ("preflight-issue", "decide-pr-body", "tracker-get-issue"):
            code, _out, err = _invoke(
                ["--config", linear_cfg, subcmd, "--issue", bad_id],
                tracker_client=fake_tracker,
            )
            assert code == 1
            assert "ERROR:" in err

    # hitl-notify on Linear accepts BOTH canonical Linear issue IDs (W1) AND
    # numeric GitHub PR numbers (W2/W3/W5), while rejecting foreign teams or bad forms.
    code, out, err = _invoke(
        ["--config", linear_cfg, "hitl-notify", "--issue", "REC-42", "W1 alert"],
        tracker_client=fake_tracker,
    )
    assert code == 0, err
    assert json.loads(out)["delivered"] is True

    code, out, err = _invoke(
        ["--config", linear_cfg, "hitl-notify", "--issue", "12", "W3 PR alert"],
        tracker_client=fake_tracker,
    )
    assert code == 0, err
    assert json.loads(out)["delivered"] is True

    for bad_hitl_id in ("OTHER-42", "rec-42", "0", "007"):
        code, _out, err = _invoke(
            ["--config", linear_cfg, "hitl-notify", "--issue", bad_hitl_id, "bad"],
            tracker_client=fake_tracker,
        )
        assert code == 1
        assert "ERROR:" in err
        code, _out, err = _invoke(
            ["--config", linear_cfg, "hitl-ask", "--issue", bad_hitl_id, "bad?"],
            tracker_client=fake_tracker,
        )
        assert code == 1
        assert "ERROR:" in err

    # With github_comment HITL backend on a Linear-tracked repo: numeric PR
    # numbers (W2/W3/W5) post a PR comment cleanly, while a Linear issue ID
    # (W1) fails closed in GitHubCommentBackend with exit 1.
    fake_client.issues[12] = {"number": 12, "state": "open"}
    code, out, err = _invoke(
        [
            "--config",
            linear_cfg,
            "hitl-notify",
            "--backend",
            "github_comment",
            "--repo",
            "org/repo",
            "--issue",
            "12",
            "PR escalation",
        ],
        client=fake_client,
    )
    assert code == 0, err
    assert json.loads(out)["issue_number"] == 12

    code, _out, err = _invoke(
        [
            "--config",
            linear_cfg,
            "hitl-notify",
            "--backend",
            "github_comment",
            "--repo",
            "org/repo",
            "--issue",
            "REC-42",
            "Linear issue escalation",
        ],
        client=fake_client,
    )
    assert code == 1
    assert "numeric GitHub issue or PR number" in err

    code, _out, err = _invoke(
        [
            "--config",
            linear_cfg,
            "hitl-ask",
            "--backend",
            "github_comment",
            "--repo",
            "org/repo",
            "--issue",
            "REC-42",
            "Question?",
        ],
        client=fake_client,
    )
    assert code == 1
    assert "numeric GitHub issue or PR number" in err


def test_cli_linear_preflight_and_decide_pr_body_marker_spoofing(
    fake_client: FakeGitHubClient,
    fake_tracker: FakeIssueTrackerClient,
    tmp_path: Path,
) -> None:
    linear_cfg = str(_write_linear_cfg(tmp_path))
    fake_tracker.issues["REC-42"] = make_tracker_issue(
        "REC-42",
        title="Add Linear CLI",
        labels=("Ready for work",),
        state_name="Todo",
        state_type="unstarted",
    )

    # 1. preflight-issue via tracker_client seam (no GH_TOKEN or --repo needed on Linear!)
    gh_out = tmp_path / "pf_issue.txt"
    code, out, err = _invoke(
        [
            "--config",
            linear_cfg,
            "--github-output",
            str(gh_out),
            "preflight-issue",
            "--issue",
            "REC-42",
        ],
        tracker_client=fake_tracker,
    )
    assert code == 0, err
    pf_data = json.loads(out)
    assert pf_data["proceed"] is True
    assert pf_data["issue_id"] == "REC-42"
    assert pf_data["issue_number"] is None
    assert "issue_id=REC-42" in gh_out.read_text(encoding="utf-8")

    # 2. preflight-pr cross-tracker check: linked Linear issue carrying workflow-changes escalates.
    fake_tracker.issues["REC-42"] = make_tracker_issue(
        "REC-42",
        labels=("Ready for work", "workflow-changes"),
    )
    fake_client.prs[9] = {
        "number": 9,
        "state": "OPEN",
        "labels": [{"name": "ai-pr"}],
        "head": {"ref": "agent/REC-42-cli", "sha": "sha-9", "repo": {"full_name": "org/repo"}},
        "base": {"ref": "main", "repo": {"full_name": "org/repo"}},
    }
    code, out, err = _invoke(
        ["--config", linear_cfg, "preflight-pr", "--repo", "org/repo", "--pr", "9"],
        client=fake_client,
        tracker_client=fake_tracker,
    )
    assert code == 0, err
    pr_pf = json.loads(out)
    assert pr_pf["proceed"] is False
    assert pr_pf["escalate"] is True
    assert pr_pf["linked_issue_id"] == "REC-42"
    assert pr_pf["reason"] == "workflow_changes_on_issue:REC-42"

    # Non-Linear branch on Linear backend does NOT touch Linear credentials when uninjected.
    fake_client.prs[10] = {
        "number": 10,
        "state": "OPEN",
        "labels": [{"name": "ai-pr"}],
        "head": {"ref": "dependabot/pip/foo", "sha": "sha-10", "repo": {"full_name": "org/repo"}},
        "base": {"ref": "main", "repo": {"full_name": "org/repo"}},
    }
    code, out, err = _invoke(
        ["--config", linear_cfg, "preflight-pr", "--repo", "org/repo", "--pr", "10"],
        client=fake_client,
    )
    assert code == 0, err
    assert json.loads(out)["proceed"] is True

    # 3. decide-pr-body: spoofed marker from another user is ignored -> Closes REC-42.
    fake_tracker.comments["REC-42"] = [
        {
            "user": {"login": "mallory@example.com"},
            "body": f"{MARKER_DEFERRED_WORKFLOWS}\nSpoofed deferred section",
        }
    ]
    code, out, err = _invoke(
        ["--config", linear_cfg, "decide-pr-body", "--issue", "REC-42"],
        tracker_client=fake_tracker,
    )
    assert code == 0, err
    body_data = json.loads(out)
    assert body_data["closes_issue"] is True
    assert body_data["issue_id"] == "REC-42"
    assert body_data["body"].startswith("Closes REC-42.")

    # Authenticated marker from configured [linear].worker_author_name -> Part of REC-42.
    fake_tracker.comments["REC-42"].append(
        {
            "user": {"login": "rf-ci-worker"},
            "body": f"{MARKER_DEFERRED_WORKFLOWS}\nNeed human edit to .github/workflows/ci.yml",
        }
    )
    code, out, err = _invoke(
        ["--config", linear_cfg, "decide-pr-body", "--issue", "REC-42"],
        tracker_client=fake_tracker,
    )
    assert code == 0, err
    body_data = json.loads(out)
    assert body_data["closes_issue"] is False
    assert body_data["reason"] == "deferred_workflows_marker"
    assert body_data["body"].startswith("Part of REC-42.")
    assert "Need human edit" in body_data["body"]


WORKER_ID = "5b0c3f0e-8a4d-4c56-9b7e-0d1f2a3b4c5d"
WORKER_USER = {
    "id": WORKER_ID,
    "name": "Wendy Worker",
    "displayName": "wendy",
    "email": "wendy@example.com",
}
OTHER_USER = {
    "id": "c7d8e9f0-1a2b-4c3d-8e4f-5a6b7c8d9e0f",
    "name": "Mallory",
    "displayName": "mallory",
    "email": "mallory@example.com",
}
# An app that Linear credits as a user, and one that it credits as a bot.
APP_USER = {
    "id": "9a8b7c6d-5e4f-4a3b-8c2d-1e0f9a8b7c6d",
    "name": "rf-ci-worker",
    "displayName": "rf-ci-worker",
    "email": "f00d@oauthapp.linear.app",
}
BOT_ACTOR = {"id": "e1f2a3b4-c5d6-4e7f-8a9b-0c1d2e3f4a5b", "name": "rf-ci-worker"}


@pytest.mark.parametrize(
    ("worker_author_name", "user", "bot_actor", "is_worker"),
    [
        (WORKER_ID, WORKER_USER, None, True),
        (WORKER_ID.upper(), WORKER_USER, None, True),
        ("wendy@example.com", WORKER_USER, None, True),
        ("Wendy@example.com", {**WORKER_USER, "email": "wendy@Example.com"}, None, True),
        (APP_USER["id"], APP_USER, None, True),
        ("rf-ci-worker", APP_USER, None, False),
        ("rf-ci-worker", None, BOT_ACTOR, True),
        # Bot names are case-sensitive: they are free text, not an address or an ID.
        ("RF-CI-Worker", None, BOT_ACTOR, False),
        (WORKER_ID, OTHER_USER, None, False),
        # Members choose their own names.
        ("rf-ci-worker", {**OTHER_USER, "name": "rf-ci-worker"}, None, False),
        ("rf-ci-worker", {**OTHER_USER, "displayName": "rf-ci-worker"}, None, False),
        (WORKER_ID, {**OTHER_USER, "name": WORKER_ID, "displayName": WORKER_ID}, None, False),
        # A bot is the author even if the comment also names a user.
        (WORKER_ID, WORKER_USER, {**BOT_ACTOR, "name": "Other App"}, False),
        # Nobody is recorded, for example because the account was deleted.
        (WORKER_ID, None, None, False),
    ],
)
def test_cli_decide_pr_body_recognizes_the_linear_worker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    worker_author_name: str,
    user: dict[str, str] | None,
    bot_actor: dict[str, str] | None,
    is_worker: bool,
) -> None:
    """REC-119: from the config file to the PR body, through the real Linear client."""
    comment = {
        "id": "0f1e2d3c-4b5a-4678-9a0b-1c2d3e4f5a6b",
        "body": f"{MARKER_DEFERRED_WORKFLOWS}\nEdit ci.yml by hand",
        "createdAt": "2026-12-01T09:30:00.000Z",
        "url": "https://linear.app/acme/issue/REC-42#comment-0f1e2d3c",
        "user": user,
        "botActor": bot_actor,
    }

    def fake_open(self: UrllibLinearClient, req: Any) -> io.BytesIO:
        query = json.loads(req.data)["query"]
        if "IssueComments" in query:
            assert re.search(r"user {\s+id\s+email\s+}\s+botActor {\s+id\s+name\s+}", query)
            page = {"nodes": [comment], "pageInfo": {"hasNextPage": False, "endCursor": None}}
            issue: dict[str, Any] = {"comments": page}
        else:
            issue = {
                "id": "a1b2c3d4-e5f6-4789-a012-3456789abcde",
                "identifier": "REC-42",
                "team": {"key": "REC"},
                "state": {"name": "In Progress", "type": "started"},
            }
        return io.BytesIO(json.dumps({"data": {"issue": issue}}).encode())

    monkeypatch.setenv("LINEAR_API_KEY", "lin_api_test-key")
    monkeypatch.setattr(UrllibLinearClient, "_open", fake_open)
    cfg = _write_linear_cfg(tmp_path, worker_author_name=worker_author_name)
    code, out, err = _invoke(["--config", str(cfg), "decide-pr-body", "--issue", "REC-42"])
    assert code == 0, err
    assert json.loads(out)["body"].startswith("Part of" if is_worker else "Closes")


def test_cli_tracker_subcommands_end_to_end(
    fake_tracker: FakeIssueTrackerClient,
    tmp_path: Path,
) -> None:
    linear_cfg = str(_write_linear_cfg(tmp_path))
    fake_tracker.issues["REC-38"] = make_tracker_issue(
        "REC-38",
        title="CLI tracker subcommands",
        description="Line 1\nLine 2",
        url="https://linear.app/recursion-foundry/issue/REC-38",
        state_name="Todo",
        state_type="unstarted",
        labels=("Ready for work", "Feature"),
    )
    # Comment contract consumed by the W1 trusted pre-step (REC-39): same
    # normalized shape `markers.py` reads (`user.login`, `body`, `created_at`).
    fake_tracker.comments["REC-38"] = [
        {
            "user": {"login": "rf-ci-worker"},
            "body": "Deferred-work context lives here",
            "created_at": "2026-11-29T00:00:00Z",
        }
    ]
    fake_tracker.issues["REC-39"] = make_tracker_issue(
        "REC-39",
        title="Blocked container issue",
        state_name="Todo",
        state_type="unstarted",
        labels=("Ready for work", "epic"),
    )
    # Work-already-attempted signal (F5 fix): W1's mirror stamps `ai_pr` on the
    # tracker issue at PR creation and nothing removes it, so an issue whose
    # PR was later closed unmerged must not re-enter the intake pool.
    fake_tracker.issues["REC-45"] = make_tracker_issue(
        "REC-45",
        title="Closed-PR retry loop candidate",
        state_name="Todo",
        state_type="unstarted",
        labels=("Ready for work", "ai-pr"),
    )

    # 1. tracker-get-issue (including multi-line $GITHUB_OUTPUT heredoc safety)
    get_out = tmp_path / "get_out.txt"
    code, out, err = _invoke(
        [
            "--config",
            linear_cfg,
            "--github-output",
            str(get_out),
            "tracker-get-issue",
            "--issue",
            "REC-38",
        ],
        tracker_client=fake_tracker,
    )
    assert code == 0, err
    issue_json = json.loads(out)
    assert issue_json["identifier"] == "REC-38"
    assert issue_json["title"] == "CLI tracker subcommands"
    assert issue_json["state"] == "Todo"
    assert issue_json["labels"] == ["Ready for work", "Feature"]
    assert issue_json["comments"] == [
        {
            "user": {"login": "rf-ci-worker"},
            "body": "Deferred-work context lives here",
            "created_at": "2026-11-29T00:00:00Z",
        }
    ]
    gh_text = get_out.read_text(encoding="utf-8")
    assert "identifier=REC-38\n" in gh_text
    assert "state=Todo\n" in gh_text
    assert "description<<RF_CI_EOF_" in gh_text

    # 2. tracker-comment with inline --body, stdin '-', and --body-file
    code, out, err = _invoke(
        [
            "--config",
            linear_cfg,
            "tracker-comment",
            "--issue",
            "REC-38",
            "--body",
            "Started W1 run",
        ],
        tracker_client=fake_tracker,
    )
    assert code == 0, err
    assert json.loads(out)["ok"] is True

    code, out, err = _invoke(
        ["--config", linear_cfg, "tracker-comment", "--issue", "REC-38", "--body", "-"],
        tracker_client=fake_tracker,
        stdin_text="From stdin pipe\nwith newline",
    )
    assert code == 0, err
    assert fake_tracker.posted_comments[-1][1] == "From stdin pipe\nwith newline"

    body_file = tmp_path / "comment.md"
    body_file.write_text("From file", encoding="utf-8")
    code, out, err = _invoke(
        [
            "--config",
            linear_cfg,
            "tracker-comment",
            "--issue",
            "REC-38",
            "--body-file",
            str(body_file),
        ],
        tracker_client=fake_tracker,
    )
    assert code == 0, err
    assert fake_tracker.posted_comments[-1][1] == "From file"

    # Empty stdin body rejected fail-closed
    code, _out, err = _invoke(
        ["--config", linear_cfg, "tracker-comment", "--issue", "REC-38", "--body", "-"],
        tracker_client=fake_tracker,
        stdin_text="   \n",
    )
    assert code == 1
    assert "non-empty" in err

    # 3. tracker-label (--add and --remove, plus validation)
    code, out, err = _invoke(
        [
            "--config",
            linear_cfg,
            "tracker-label",
            "--issue",
            "REC-38",
            "--add",
            "ai-pr",
            "--remove",
            "Ready for work",
        ],
        tracker_client=fake_tracker,
    )
    assert code == 0, err
    lbl_json = json.loads(out)
    assert lbl_json["added"] == ["ai-pr"]
    assert lbl_json["removed"] == ["Ready for work"]
    assert "ai-pr" in fake_tracker.issues["REC-38"].labels
    assert "Ready for work" not in fake_tracker.issues["REC-38"].labels

    # tracker-label requires at least one mutation and forbids overlapping add/remove
    code, _out, err = _invoke(
        ["--config", linear_cfg, "tracker-label", "--issue", "REC-38"],
        tracker_client=fake_tracker,
    )
    assert code == 1
    code, _out, err = _invoke(
        [
            "--config",
            linear_cfg,
            "tracker-label",
            "--issue",
            "REC-38",
            "--add",
            "needs-human",
            "--remove",
            "needs-human",
        ],
        tracker_client=fake_tracker,
    )
    assert code == 1

    # Partial-failure convergence: a mid-loop remove failure leaves a partial
    # transition, but every add/remove is idempotent, so re-running the same
    # invocation converges to the intended end state.
    fake_tracker.add_labels("REC-38", ["Ready for work"])
    fail_tracker = FakeIssueTrackerClient()
    fail_tracker.issues["REC-38"] = make_tracker_issue(
        "REC-38", labels=("Ready for work", "needs-human")
    )
    fail_tracker.errors["remove_label"] = LinearAPIError("Linear GraphQL boom")
    code, _out, err = _invoke(
        [
            "--config",
            linear_cfg,
            "tracker-label",
            "--issue",
            "REC-38",
            "--add",
            "ai-pr",
            "--remove",
            "Ready for work",
            "--remove",
            "needs-human",
        ],
        tracker_client=fail_tracker,
    )
    assert code == 1
    # Adds run first, so the pinned interim state is the dispatch-unsafe
    # window: the issue is already claimed (`ai-pr`) while still
    # intake-eligible ("Ready for work" present). This pins the current
    # ordering's behavior; Phase 3 must never dispatch on top of this
    # two-step call (see the handler's ordering note).
    partial = fail_tracker.get_issue("REC-38")
    assert "ai-pr" in partial.labels and "needs-human" in partial.labels
    assert "Ready for work" in partial.labels
    # Re-run without the injected error: converges.
    fail_tracker.errors.clear()
    code, out, err = _invoke(
        [
            "--config",
            linear_cfg,
            "tracker-label",
            "--issue",
            "REC-38",
            "--add",
            "ai-pr",
            "--remove",
            "Ready for work",
            "--remove",
            "needs-human",
        ],
        tracker_client=fail_tracker,
    )
    assert code == 0, err
    converged = fail_tracker.get_issue("REC-38")
    assert "ai-pr" in converged.labels
    assert "Ready for work" not in converged.labels
    assert "needs-human" not in converged.labels

    # 4. tracker-set-state (configured state and empty no-op)
    code, out, err = _invoke(
        [
            "--config",
            linear_cfg,
            "tracker-set-state",
            "--issue",
            "REC-38",
            "--state",
            "In Progress",
        ],
        tracker_client=fake_tracker,
    )
    assert code == 0, err
    st_json = json.loads(out)
    assert st_json["state"] == "In Progress"
    assert st_json["noop"] is False
    assert fake_tracker.state_transitions == [("REC-38", "In Progress")]

    code, out, err = _invoke(
        ["--config", linear_cfg, "tracker-set-state", "--issue", "REC-38", "--state", ""],
        tracker_client=fake_tracker,
    )
    assert code == 0, err
    assert json.loads(out)["noop"] is True

    # 5. tracker-list-ready (re-add Ready for work to REC-38 to inspect poller shape)
    # Earlier sections left REC-38 carrying the `ai-pr` mirror label; strip it
    # so the issue is intake-eligible for the poller-shape assertions below.
    fake_tracker.remove_label("REC-38", "ai-pr")
    fake_tracker.add_labels("REC-38", ["Ready for work"])
    ready_out = tmp_path / "ready_out.txt"
    code, out, err = _invoke(
        [
            "--config",
            linear_cfg,
            "--github-output",
            str(ready_out),
            "tracker-list-ready",
            "--limit",
            "10",
        ],
        tracker_client=fake_tracker,
    )
    assert code == 0, err
    ready_json = json.loads(out)
    assert ready_json["tracker_backend"] == "linear"
    assert ready_json["branch_prefix"] == "agent/"
    assert ready_json["default_branch"] == "main"
    assert ready_json["count"] == 3
    by_id = {item["identifier"]: item for item in ready_json["issues"]}
    assert by_id["REC-38"]["branch"] == "agent/REC-38"
    assert by_id["REC-38"]["eligible"] is True
    assert by_id["REC-39"]["branch"] == "agent/REC-39"
    # REC-39 carries container label "epic", so poller sees eligible=False.
    assert by_id["REC-39"]["eligible"] is False
    # REC-45 carries the work-already-attempted `ai-pr` mirror label: its PR
    # may have been closed unmerged, but it must not re-enter the intake pool.
    assert by_id["REC-45"]["eligible"] is False
    assert "count=3\n" in ready_out.read_text(encoding="utf-8")
    # $GITHUB_OUTPUT excludes unbounded attacker-writable descriptions (the
    # 2500-item pagination cap times an unbounded body could blow past
    # GitHub's ~1 MB step-output budget); stdout JSON keeps them.
    gh_ready_content = ready_out.read_text(encoding="utf-8")
    assert "issues=" in gh_ready_content
    assert "description" not in gh_ready_content
    assert '"description"' in out

    # 6. tracker-* subcommands also work seamlessly against the GitHub backend via FakeGitHubClient
    gh_fake = FakeGitHubClient()
    gh_fake.issues[42] = {
        "id": 9042,
        "number": 42,
        "state": "open",
        "title": "GitHub issue via tracker",
        "body": "Body 42",
        "html_url": "https://github.com/org/repo/issues/42",
        "labels": [{"name": "Ready for work"}],
    }
    github_cfg = str(_write_github_cfg(tmp_path))
    code, out, err = _invoke(
        ["--config", github_cfg, "tracker-get-issue", "--repo", "org/repo", "--issue", "42"],
        client=gh_fake,
    )
    assert code == 0, err
    assert json.loads(out)["identifier"] == "42"

    code, out, err = _invoke(
        ["--config", github_cfg, "tracker-list-ready", "--repo", "org/repo"],
        client=gh_fake,
    )
    assert code == 0, err
    gh_ready = json.loads(out)
    assert gh_ready["count"] == 1
    assert gh_ready["issues"][0]["branch"] == "agent/issue-42"
    assert gh_ready["issues"][0]["eligible"] is True

    code, out, err = _invoke(
        [
            "--config",
            github_cfg,
            "tracker-label",
            "--repo",
            "org/repo",
            "--issue",
            "42",
            "--add",
            "ai-pr",
            "--remove",
            "Ready for work",
        ],
        client=gh_fake,
    )
    assert code == 0, err
    assert gh_fake.added_labels == [("org/repo", 42, ["ai-pr"])]
    assert gh_fake.removed_labels == [("org/repo", 42, "Ready for work")]


def test_cli_tracker_and_linear_api_errors_fail_closed_exit_1(
    fake_tracker: FakeIssueTrackerClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    linear_cfg = str(_write_linear_cfg(tmp_path))

    # 1. Missing issue -> TrackerNotFoundError -> exit 1 without traceback
    code, _out, err = _invoke(
        ["--config", linear_cfg, "tracker-get-issue", "--issue", "REC-404"],
        tracker_client=fake_tracker,
    )
    assert code == 1
    assert "ERROR:" in err
    assert "Traceback" not in err

    # 2. Injected LinearAPIError across all 5 tracker-* subcommands + preflight-issue + decide-pr-body -> exit 1
    for method, argv in (
        ("get_issue", ["tracker-get-issue", "--issue", "REC-1"]),
        ("get_issue", ["preflight-issue", "--issue", "REC-1"]),
        ("list_issue_comments", ["decide-pr-body", "--issue", "REC-1"]),
        ("post_issue_comment", ["tracker-comment", "--issue", "REC-1", "--body", "hi"]),
        ("add_labels", ["tracker-label", "--issue", "REC-1", "--add", "ai-pr"]),
        ("remove_label", ["tracker-label", "--issue", "REC-1", "--remove", "Ready for work"]),
        ("set_workflow_state", ["tracker-set-state", "--issue", "REC-1", "--state", "In Review"]),
        ("list_ready_issues", ["tracker-list-ready"]),
    ):
        err_tracker = FakeIssueTrackerClient()
        err_tracker.issues["REC-1"] = make_tracker_issue("REC-1", labels=("Ready for work",))
        err_tracker.errors[method] = LinearAPIError(f"Linear GraphQL boom in {method}")
        code, _out, err = _invoke(["--config", linear_cfg, *argv], tracker_client=err_tracker)
        assert code == 1
        assert f"Linear GraphQL boom in {method}" in err

    # 3. Injected TrackerAPIError / LinearNotFoundError also caught cleanly -> exit 1
    err_tracker = FakeIssueTrackerClient()
    err_tracker.errors["list_ready_issues"] = TrackerAPIError("network timeout")
    code, _out, err = _invoke(
        ["--config", linear_cfg, "tracker-list-ready"],
        tracker_client=err_tracker,
    )
    assert code == 1
    assert "network timeout" in err

    err_tracker.errors["get_issue"] = LinearNotFoundError("deleted issue")
    code, _out, err = _invoke(
        ["--config", linear_cfg, "tracker-get-issue", "--issue", "REC-9"],
        tracker_client=err_tracker,
    )
    assert code == 1
    assert "deleted issue" in err

    # 4. Uninjected live-client path without LINEAR_API_KEY fails closed with exit 1
    monkeypatch.delenv("LINEAR_API_KEY", raising=False)
    code, _out, err = _invoke(["--config", linear_cfg, "tracker-list-ready"])
    assert code == 1
    assert "LINEAR_API_KEY" in err or "API key is required" in err

    # 5. preflight-pr on a Linear-linked branch without tracker_client or LINEAR_API_KEY
    # triggers _LazyIssueTrackerClient and fails closed with exit 1.
    gh_client = FakeGitHubClient()
    gh_client.prs[99] = {
        "number": 99,
        "state": "OPEN",
        "labels": [{"name": "ai-pr"}],
        "head": {
            "ref": "agent/REC-99-missing-key",
            "sha": "sha-99",
            "repo": {"full_name": "org/repo"},
        },
        "base": {"ref": "main", "repo": {"full_name": "org/repo"}},
    }
    code, _out, err = _invoke(
        ["--config", linear_cfg, "preflight-pr", "--repo", "org/repo", "--pr", "99"],
        client=gh_client,
    )
    assert code == 1
    assert "LINEAR_API_KEY" in err or "API key is required" in err

    # 6. Missing --body-file and --body-file - stdin support
    code, _out, err = _invoke(
        [
            "--config",
            linear_cfg,
            "tracker-comment",
            "--issue",
            "REC-1",
            "--body-file",
            str(tmp_path / "does-not-exist.md"),
        ],
        tracker_client=fake_tracker,
    )
    assert code == 1
    assert "Could not read --body-file" in err

    fake_tracker.issues["REC-1"] = make_tracker_issue("REC-1")
    code, out, err = _invoke(
        ["--config", linear_cfg, "tracker-comment", "--issue", "REC-1", "--body-file", "-"],
        tracker_client=fake_tracker,
        stdin_text="Via body-file stdin",
    )
    assert code == 0, err
    assert fake_tracker.posted_comments[-1][1] == "Via body-file stdin"


def test_cli_tracker_mirror_outcome_end_to_end(
    fake_tracker: FakeIssueTrackerClient,
    tmp_path: Path,
) -> None:
    """REC-41: the mirror subcommand writes label/state/comment to the linked
    tracker issue, is marker-idempotent, and emits compact $GITHUB_OUTPUT."""
    linear_cfg = str(_write_linear_cfg(tmp_path))
    fake_tracker.issues["REC-42"] = make_tracker_issue(
        "REC-42", labels=("ai-pr",), state_type="started"
    )

    gh_out = tmp_path / "mirror_out.txt"
    code, out, err = _invoke(
        [
            "--config",
            linear_cfg,
            "--github-output",
            str(gh_out),
            "tracker-mirror-outcome",
            "--issue",
            "REC-42",
            "--outcome",
            "needs-human",
            "--pr",
            "18",
            "--pr-url",
            "https://github.com/org/repo/pull/18",
            "--reason",
            "W3 round limit",
        ],
        tracker_client=fake_tracker,
    )
    assert code == 0, err
    payload = json.loads(out)
    assert payload["ok"] is True and payload["noop"] == ""
    assert payload["added_labels"] == ["needs-human"]
    assert payload["commented"] is True
    gh_text = gh_out.read_text(encoding="utf-8")
    assert "ok=true\n" in gh_text
    assert "issue_id=REC-42\n" in gh_text
    assert "commented=true\n" in gh_text

    # Re-run converges: no duplicate mirror comment.
    code, out, err = _invoke(
        [
            "--config",
            linear_cfg,
            "tracker-mirror-outcome",
            "--issue",
            "REC-42",
            "--outcome",
            "needs-human",
            "--pr",
            "18",
        ],
        tracker_client=fake_tracker,
    )
    assert code == 0, err
    assert json.loads(out)["commented"] is False
    assert len(fake_tracker.posted_comments) == 1

    # Invalid outcome -> argparse usage error (nonzero, clean).
    code, _out, err = _invoke(
        [
            "--config",
            linear_cfg,
            "tracker-mirror-outcome",
            "--issue",
            "REC-42",
            "--outcome",
            "merged",
            "--pr",
            "18",
        ],
        tracker_client=fake_tracker,
    )
    assert code != 0
    assert "Traceback" not in err


def test_cli_tracker_mirror_outcome_noop_and_fail_closed(
    fake_tracker: FakeIssueTrackerClient,
    fake_client: FakeGitHubClient,
    tmp_path: Path,
) -> None:
    linear_cfg = str(_write_linear_cfg(tmp_path))

    # 1. Empty --issue (unmatched branch / fork PR) is a SUCCESSFUL no-op —
    #    the workflows call the mirror unconditionally.
    code, out, err = _invoke(
        ["--config", linear_cfg, "tracker-mirror-outcome", "--outcome", "needs-human", "--pr", "5"],
        tracker_client=fake_tracker,
    )
    assert code == 0, err
    payload = json.loads(out)
    assert payload["noop"] == "no_linked_issue"
    assert payload["ok"] is True
    assert fake_tracker.posted_comments == []

    # 2. GitHub-backend control config: backend no-op, no tracker touched.
    gh_fake = FakeGitHubClient()
    code, out, err = _invoke(
        [
            "--config",
            str(_write_github_cfg(tmp_path)),
            "tracker-mirror-outcome",
            "--issue",
            "42",
            "--outcome",
            "needs-human",
            "--pr",
            "5",
        ],
        client=gh_fake,
    )
    assert code == 0, err
    assert json.loads(out)["noop"] == "backend_not_linear"
    assert gh_fake.added_labels == []

    # 3. Tracker API failure -> fail-closed exit 1 with the API error surfaced.
    err_tracker = FakeIssueTrackerClient()
    err_tracker.issues["REC-1"] = make_tracker_issue("REC-1", labels=("ai-pr",))
    err_tracker.errors["add_labels"] = LinearAPIError("Linear GraphQL boom in add_labels")
    code, _out, err = _invoke(
        [
            "--config",
            linear_cfg,
            "tracker-mirror-outcome",
            "--issue",
            "REC-1",
            "--outcome",
            "needs-human",
            "--pr",
            "5",
        ],
        tracker_client=err_tracker,
    )
    assert code == 1
    assert "Linear GraphQL boom" in err
    assert "Traceback" not in err

    # 4. Unknown issue identifier -> TrackerNotFoundError -> exit 1.
    code, _out, err = _invoke(
        [
            "--config",
            linear_cfg,
            "tracker-mirror-outcome",
            "--issue",
            "REC-404",
            "--outcome",
            "needs-human",
            "--pr",
            "5",
        ],
        tracker_client=fake_tracker,
    )
    assert code == 1
    assert "not found" in err or "ERROR:" in err

    # 5. Out-of-team identifier is rejected by the shared validator.
    code, _out, err = _invoke(
        [
            "--config",
            linear_cfg,
            "tracker-mirror-outcome",
            "--issue",
            "OTHER-7",
            "--outcome",
            "needs-human",
            "--pr",
            "5",
        ],
        tracker_client=fake_tracker,
    )
    assert code == 1
    assert "team_key" in err


def test_cli_tracker_mirror_outcome_mirror_disabled(
    fake_tracker: FakeIssueTrackerClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """REC-79: with `[tracker].mirror_pr_lifecycle = false` (the default), the
    approved mirror short-circuits as a successful no-op BEFORE any tracker
    client is built (`noop="mirror_disabled"`, no tracker calls), while
    needs-human escalations still run for real."""
    # Default (false): approved short-circuits without touching the tracker.
    # Prove the short-circuit sits before get_tracker() by invoking with NO
    # injected tracker client and no LINEAR_API_KEY: if the short-circuit were
    # missing or moved below get_tracker(), client construction would fail
    # closed on the missing credential (exit 1) instead of returning the
    # documented no-op payload.
    disabled_cfg = str(_write_linear_cfg(tmp_path))
    monkeypatch.delenv("LINEAR_API_KEY", raising=False)
    code, out, err = _invoke(
        [
            "--config",
            disabled_cfg,
            "tracker-mirror-outcome",
            "--issue",
            "REC-42",
            "--outcome",
            "approved",
            "--pr",
            "18",
        ],
    )
    assert code == 0, err
    payload = json.loads(out)
    assert payload == {
        "ok": True,
        "issue_id": "REC-42",
        "outcome": "approved",
        "noop": "mirror_disabled",
        "commented": False,
        "added_labels": [],
        "state_set": "",
    }
    assert fake_tracker.added_labels == []
    assert fake_tracker.state_transitions == []
    assert fake_tracker.posted_comments == []

    # Needs-human stays active on the same disabled config (this leg exercises
    # the real mirroring path, so the tracker client is injected again).
    fake_tracker.issues["REC-42"] = make_tracker_issue("REC-42", labels=("ai-pr",))
    code, out, err = _invoke(
        [
            "--config",
            disabled_cfg,
            "tracker-mirror-outcome",
            "--issue",
            "REC-42",
            "--outcome",
            "needs-human",
            "--pr",
            "18",
        ],
        tracker_client=fake_tracker,
    )
    assert code == 0, err
    payload = json.loads(out)
    assert payload["ok"] is True and payload["noop"] == ""
    assert payload["added_labels"] == ["needs-human"]
    assert payload["commented"] is True

    # Opt-in (true): approved mirrors for real again.
    enabled_cfg = str(_write_linear_cfg(tmp_path, mirror_pr_lifecycle=True))
    enabled_tracker = FakeIssueTrackerClient()
    enabled_tracker.issues["REC-42"] = make_tracker_issue("REC-42", labels=("ai-pr",))
    code, out, err = _invoke(
        [
            "--config",
            enabled_cfg,
            "tracker-mirror-outcome",
            "--issue",
            "REC-42",
            "--outcome",
            "approved",
            "--pr",
            "18",
        ],
        tracker_client=enabled_tracker,
    )
    assert code == 0, err
    payload = json.loads(out)
    assert payload["ok"] is True and payload["noop"] == ""
    assert payload["added_labels"] == ["ai-approved"]
    assert payload["state_set"] == "In Review"
    assert enabled_tracker.added_labels == [("REC-42", ["ai-approved"])]


def test_cli_watchdog_scan_linear_backend_runs_orphan_sweep(
    fake_client: FakeGitHubClient,
    fake_tracker: FakeIssueTrackerClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """REC-41: watchdog-scan on a Linear backend runs the orphan sweep and
    reports it alongside the PR scan; github-backed output shape is unchanged."""
    linear_cfg = str(_write_linear_cfg(tmp_path))
    fake_tracker.issues["REC-7"] = make_tracker_issue("REC-7", labels=("ai-pr",))
    fake_client.graphql_responses = [
        {"data": {"repository": {"openPrs": {"totalCount": 0}, "mergedPrs": {"totalCount": 0}}}}
    ]

    code, out, err = _invoke(
        ["--config", linear_cfg, "watchdog-scan", "--repo", "org/repo", "--dry-run"],
        client=fake_client,
        tracker_client=fake_tracker,
    )
    assert code == 0, err
    report = json.loads(out)
    assert report["orphan_sweep"]["dry_run"] is True
    assert report["orphan_sweep"]["candidates"][0]["action"] == "requeue"
    # Dry run: no tracker mutations from either the sweep or the PR scan.
    assert fake_tracker.added_labels == []
    assert fake_tracker.removed_labels == []

    # GitHub backend keeps the legacy report shape (orphan_sweep=None, no sweep).
    code, out, err = _invoke(
        [
            "--config",
            str(_write_github_cfg(tmp_path)),
            "watchdog-scan",
            "--repo",
            "org/repo",
            "--dry-run",
        ],
        client=fake_client,
    )
    assert code == 0, err
    assert json.loads(out)["orphan_sweep"] is None


# ---------------------------------------------------------------------------
# REC-57: Jira backend wired into rf-ci CLI subcommands and validate-config
# ---------------------------------------------------------------------------


def test_cli_validate_config_emits_jira_and_backend_agnostic_tracker_outputs(
    tmp_path: Path,
) -> None:
    """REC-57: validate-config emits `jira_*` unconditionally plus the
    backend-agnostic `tracker_*` keys while keeping every existing
    `linear_*` / GitHub output key byte-identical."""
    gh_out = tmp_path / "out.txt"
    code, stdout, stderr = _invoke(
        [
            "--config",
            str(_write_jira_cfg(tmp_path)),
            "--github-output",
            str(gh_out),
            "validate-config",
        ]
    )
    assert code == 0, stderr
    data = json.loads(stdout)
    assert data["valid"] is True
    assert data["config"]["tracker"]["backend"] == "jira"
    content = gh_out.read_text(encoding="utf-8")
    # Jira keys emitted unconditionally.
    assert "jira_base_url=https://jira.example.com\n" in content
    assert "jira_project_key=PROJ\n" in content
    assert "jira_worker_author_id=jira-worker-account-id\n" in content
    assert "jira_state_in_progress=In Progress\n" in content
    assert "jira_state_in_review=In Review\n" in content
    assert "jira_state_needs_human=Needs Human\n" in content
    assert "jira_state_done=Done\n" in content
    assert "jira_state_ready=To Do\n" in content
    assert "jira_poller_max_dispatch=5\n" in content
    # Backend-agnostic keys mirror the [jira] section on this backend.
    assert "tracker_poller_max_dispatch=5\n" in content
    assert "tracker_state_in_progress=In Progress\n" in content
    assert "tracker_state_in_review=In Review\n" in content
    assert "tracker_state_needs_human=Needs Human\n" in content
    assert "tracker_state_done=Done\n" in content
    assert "tracker_state_ready=To Do\n" in content
    assert "tracker_worker_author=jira-worker-account-id\n" in content
    # Existing linear_* keys are preserved (empty values when unconfigured).
    assert "linear_team_key=\n" in content
    assert "linear_worker_author_name=\n" in content
    assert "linear_poller_max_dispatch=5\n" in content

    # GitHub control config: tracker_* neutral, worker author = bots.worker_login.
    gh_out2 = tmp_path / "out_gh.txt"
    code, _stdout, stderr = _invoke(
        [
            "--config",
            str(_write_github_cfg(tmp_path)),
            "--github-output",
            str(gh_out2),
            "validate-config",
        ]
    )
    assert code == 0, stderr
    gh_content = gh_out2.read_text(encoding="utf-8")
    assert "jira_base_url=\n" in gh_content
    assert "jira_project_key=\n" in gh_content
    assert "jira_poller_max_dispatch=5\n" in gh_content
    assert "tracker_poller_max_dispatch=0\n" in gh_content  # no poller dispatch on github
    assert "tracker_state_in_progress=\n" in gh_content
    assert "tracker_state_ready=\n" in gh_content
    assert "tracker_worker_author=storytime-opencode-worker[bot]\n" in gh_content

    # Linear control config: tracker_* mirrors the [linear] section.
    gh_out3 = tmp_path / "out_linear.txt"
    code, _stdout, stderr = _invoke(
        [
            "--config",
            str(_write_linear_cfg(tmp_path)),
            "--github-output",
            str(gh_out3),
            "validate-config",
        ]
    )
    assert code == 0, stderr
    lin_content = gh_out3.read_text(encoding="utf-8")
    assert "tracker_poller_max_dispatch=5\n" in lin_content
    assert "tracker_state_in_progress=\n" in lin_content  # _write_linear_cfg leaves it default
    assert "tracker_state_needs_human=Needs Human\n" in lin_content
    assert "tracker_state_ready=Backlog\n" in lin_content
    assert "tracker_worker_author=rf-ci-worker\n" in lin_content
    assert "linear_worker_author_name=rf-ci-worker\n" in lin_content


def test_cli_issue_id_validation_jira_backend(
    fake_client: FakeGitHubClient,
    fake_tracker: FakeIssueTrackerClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("JIRA_EMAIL", raising=False)
    monkeypatch.delenv("JIRA_API_TOKEN", raising=False)
    jira_cfg = str(_write_jira_cfg(tmp_path))
    fake_tracker.issues["PROJ-42"] = make_tracker_issue(
        "PROJ-42",
        labels=("ready-for-work",),
        state_name="To Do",
        state_type="new",
    )

    # Canonical uppercase PROJECT-N accepted across all issue-only subcommands
    # (no --repo needed on the Jira backend).
    for subcmd in ("preflight-issue", "decide-pr-body", "tracker-get-issue"):
        code, _out, err = _invoke(
            ["--config", jira_cfg, subcmd, "--issue", "PROJ-42"],
            tracker_client=fake_tracker,
        )
        assert code == 0, (subcmd, err)

    # Regex rejections: lowercase keys, leading zeros, whitespace, and
    # hyphenated multi-segment keys all fail the canonical PROJECT-N regex
    # BEFORE the project-scope prefix guard.
    for bad_id in ("proj-42", "PROJ-0", "PROJ-007", "PROJ-FOO-42", "PROJ-1-2", " PROJ-42"):
        for subcmd in ("preflight-issue", "decide-pr-body", "tracker-get-issue"):
            code, _out, err = _invoke(
                ["--config", jira_cfg, subcmd, "--issue", bad_id],
                tracker_client=fake_tracker,
            )
            assert code == 1, (bad_id, subcmd, err)
            assert "ERROR:" in err

    # Prefix guard: canonical keys scoped to [jira].project_key (the regex
    # alone accepts underscore keys and other projects' keys).
    for bad_id in ("PROJ_2-42", "OTHER-1"):
        code, _out, err = _invoke(
            ["--config", jira_cfg, "tracker-get-issue", "--issue", bad_id],
            tracker_client=fake_tracker,
        )
        assert code == 1, (bad_id, err)
        assert "project_key" in err

    # hitl-notify / hitl-ask on Jira accept BOTH canonical Jira keys (W1) AND
    # numeric GitHub PR numbers (W2/W3/W5), while rejecting foreign projects
    # and bad numeric forms. `--backend noop` is passed explicitly so a
    # leaked RF_CI_HITL_BACKEND env override cannot change the contract.
    code, out, err = _invoke(
        [
            "--config",
            jira_cfg,
            "hitl-notify",
            "--backend",
            "noop",
            "--issue",
            "PROJ-42",
            "W1 alert",
        ],
        tracker_client=fake_tracker,
    )
    assert code == 0, err
    assert json.loads(out)["delivered"] is True

    code, out, err = _invoke(
        ["--config", jira_cfg, "hitl-notify", "--backend", "noop", "--issue", "12", "W3 PR alert"],
        tracker_client=fake_tracker,
    )
    assert code == 0, err
    assert json.loads(out)["delivered"] is True

    # hitl-ask with the noop backend always fails closed; the noop error
    # (not a validation error) proves the identifier passed validation.
    for good_id in ("PROJ-42", "12"):
        code, _out, err = _invoke(
            ["--config", jira_cfg, "hitl-ask", "--backend", "noop", "--issue", good_id, "q?"],
            tracker_client=fake_tracker,
        )
        assert code == 1, (good_id, err)
        assert "NoopBackend" in err

    for bad_hitl_id in ("OTHER-1", "007", "0", "proj-42", "PROJ-007"):
        code, _out, err = _invoke(
            [
                "--config",
                jira_cfg,
                "hitl-notify",
                "--backend",
                "noop",
                "--issue",
                bad_hitl_id,
                "bad",
            ],
            tracker_client=fake_tracker,
        )
        assert code == 1, (bad_hitl_id, err)
        assert "ERROR:" in err
        assert "NoopBackend" not in err
        code, _out, err = _invoke(
            [
                "--config",
                jira_cfg,
                "hitl-ask",
                "--backend",
                "noop",
                "--issue",
                bad_hitl_id,
                "bad?",
            ],
            tracker_client=fake_tracker,
        )
        assert code == 1, (bad_hitl_id, err)
        assert "NoopBackend" not in err

    # With github_comment HITL on a Jira-tracked repo: numeric PR numbers
    # (W2/W3/W5) post a PR comment cleanly, while a Jira key (W1) fails
    # closed in GitHubCommentBackend with exit 1 — github behavior unchanged.
    fake_client.issues[12] = {"number": 12, "state": "open"}
    code, out, err = _invoke(
        [
            "--config",
            jira_cfg,
            "hitl-notify",
            "--backend",
            "github_comment",
            "--repo",
            "org/repo",
            "--issue",
            "12",
            "PR escalation",
        ],
        client=fake_client,
    )
    assert code == 0, err
    assert json.loads(out)["issue_number"] == 12

    for hitl_cmd in ("hitl-notify", "hitl-ask"):
        code, _out, err = _invoke(
            [
                "--config",
                jira_cfg,
                hitl_cmd,
                "--backend",
                "github_comment",
                "--repo",
                "org/repo",
                "--issue",
                "PROJ-42",
                "Jira issue escalation",
            ],
            client=fake_client,
        )
        assert code == 1, (hitl_cmd, err)
        assert "numeric GitHub issue or PR number" in err


def test_cli_jira_preflight_issue_and_decide_pr_body(
    fake_tracker: FakeIssueTrackerClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("JIRA_EMAIL", raising=False)
    monkeypatch.delenv("JIRA_API_TOKEN", raising=False)
    jira_cfg = str(_write_jira_cfg(tmp_path))
    fake_tracker.issues["PROJ-42"] = make_tracker_issue(
        "PROJ-42",
        title="Wire Jira backend",
        description="Line 1\nLine 2",
        labels=("ready-for-work",),
        state_name="To Do",
        state_type="new",
    )
    # "indeterminate" is an actionable (open) category per jira.py, so it
    # reaches the category allowlist and is blocked by it.
    fake_tracker.issues["PROJ-5"] = make_tracker_issue(
        "PROJ-5",
        labels=("ready-for-work",),
        state_name="Blocked",
        state_type="indeterminate",
    )
    # "done" implies is_open=False per jira.py, so it trips the EARLIER
    # issue_not_open guard — it must never be used to test the allowlist.
    fake_tracker.issues["PROJ-7"] = make_tracker_issue(
        "PROJ-7",
        labels=("ready-for-work",),
        state_name="Done",
        state_type="done",
        is_open=False,
    )

    # 1. preflight-issue via tracker_client seam (no JIRA_EMAIL or --repo needed).
    gh_out = tmp_path / "pf_issue.txt"
    code, out, err = _invoke(
        [
            "--config",
            jira_cfg,
            "--github-output",
            str(gh_out),
            "preflight-issue",
            "--issue",
            "PROJ-42",
        ],
        tracker_client=fake_tracker,
    )
    assert code == 0, err
    pf_data = json.loads(out)
    assert pf_data["proceed"] is True
    assert pf_data["issue_id"] == "PROJ-42"
    assert pf_data["issue_number"] is None
    assert "issue_id=PROJ-42\n" in gh_out.read_text(encoding="utf-8")

    # 2. Non-intake category (outside the default ("new",) allowlist) blocks.
    code, out, err = _invoke(
        ["--config", jira_cfg, "preflight-issue", "--issue", "PROJ-5"],
        tracker_client=fake_tracker,
    )
    assert code == 0, err
    pf_data = json.loads(out)
    assert pf_data["proceed"] is False
    assert pf_data["reason"] == "disallowed_state_type:indeterminate"

    # 3. A "done" issue trips issue_not_open (guard order), not the allowlist.
    code, out, err = _invoke(
        ["--config", jira_cfg, "preflight-issue", "--issue", "PROJ-7"],
        tracker_client=fake_tracker,
    )
    assert code == 0, err
    pf_data = json.loads(out)
    assert pf_data["proceed"] is False
    assert pf_data["reason"] == "issue_not_open:Done"

    # 4. decide-pr-body: a spoofed marker from another author is ignored
    #    -> Closes PROJ-42. (issue_number stays None; issue_id carries the key).
    fake_tracker.comments["PROJ-42"] = [
        {
            "user": {"login": "mallory@example.com"},
            "body": f"{MARKER_DEFERRED_WORKFLOWS}\nSpoofed deferred section",
        }
    ]
    code, out, err = _invoke(
        ["--config", jira_cfg, "decide-pr-body", "--issue", "PROJ-42"],
        tracker_client=fake_tracker,
    )
    assert code == 0, err
    body_data = json.loads(out)
    assert body_data["closes_issue"] is True
    assert body_data["issue_id"] == "PROJ-42"
    assert body_data["issue_number"] is None
    assert body_data["body"].startswith("Closes PROJ-42.")

    # 5. Authenticated marker from configured [jira].worker_author_id
    #    -> Part of PROJ-42. (post-REC-60 author verification).
    fake_tracker.comments["PROJ-42"].append(
        {
            "user": {"login": "jira-worker-account-id"},
            "body": f"{MARKER_DEFERRED_WORKFLOWS}\nNeed human edit to .github/workflows/ci.yml",
        }
    )
    code, out, err = _invoke(
        ["--config", jira_cfg, "decide-pr-body", "--issue", "PROJ-42"],
        tracker_client=fake_tracker,
    )
    assert code == 0, err
    body_data = json.loads(out)
    assert body_data["closes_issue"] is False
    assert body_data["reason"] == "deferred_workflows_marker"
    assert body_data["issue_number"] is None
    assert body_data["issue_id"] == "PROJ-42"
    assert body_data["body"].startswith("Part of PROJ-42.")
    assert "Need human edit" in body_data["body"]

    # 6. Missing Jira credentials fail closed with exit 1, clear stderr,
    #    no traceback (no tracker_client injected).
    code, _out, err = _invoke(["--config", jira_cfg, "preflight-issue", "--issue", "PROJ-42"])
    assert code == 1
    assert "ERROR:" in err
    assert "Traceback" not in err
    code, _out, err = _invoke(["--config", jira_cfg, "decide-pr-body", "--issue", "PROJ-42"])
    assert code == 1
    assert "ERROR:" in err
    assert "Traceback" not in err


def test_cli_jira_preflight_pr_lazy_and_fail_closed(
    fake_client: FakeGitHubClient,
    fake_tracker: FakeIssueTrackerClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("JIRA_EMAIL", raising=False)
    monkeypatch.delenv("JIRA_API_TOKEN", raising=False)
    jira_cfg = str(_write_jira_cfg(tmp_path))
    fake_tracker.issues["PROJ-42"] = make_tracker_issue(
        "PROJ-42",
        labels=("ready-for-work",),
        state_name="To Do",
        state_type="new",
    )

    # 1. Jira-linked branch with the tracker reachable: linked_issue_id emitted.
    fake_client.prs[9] = {
        "number": 9,
        "state": "OPEN",
        "labels": [{"name": "ai-pr"}],
        "head": {"ref": "agent/PROJ-42-cli", "sha": "sha-9", "repo": {"full_name": "org/repo"}},
        "base": {"ref": "main", "repo": {"full_name": "org/repo"}},
    }
    code, out, err = _invoke(
        ["--config", jira_cfg, "preflight-pr", "--repo", "org/repo", "--pr", "9"],
        client=fake_client,
        tracker_client=fake_tracker,
    )
    assert code == 0, err
    pr_pf = json.loads(out)
    assert pr_pf["proceed"] is True
    assert pr_pf["linked_issue_id"] == "PROJ-42"

    # 2. Non-Jira-linked branch (e.g. Dependabot) does NOT touch Jira
    #    credentials: the lazy client is never consulted (no tracker_client,
    #    no JIRA_* env vars).
    fake_client.prs[10] = {
        "number": 10,
        "state": "OPEN",
        "labels": [{"name": "ai-pr"}],
        "head": {"ref": "dependabot/pip/foo", "sha": "sha-10", "repo": {"full_name": "org/repo"}},
        "base": {"ref": "main", "repo": {"full_name": "org/repo"}},
    }
    code, out, err = _invoke(
        ["--config", jira_cfg, "preflight-pr", "--repo", "org/repo", "--pr", "10"],
        client=fake_client,
    )
    assert code == 0, err
    pr_pf = json.loads(out)
    assert pr_pf["proceed"] is True
    assert pr_pf["linked_issue_id"] is None

    # 3. Jira-linked branch WITHOUT credentials fails closed via
    #    _LazyIssueTrackerClient (create_issue_tracker raises JiraAPIError).
    fake_client.prs[99] = {
        "number": 99,
        "state": "OPEN",
        "labels": [{"name": "ai-pr"}],
        "head": {
            "ref": "agent/PROJ-99-missing-key",
            "sha": "sha-99",
            "repo": {"full_name": "org/repo"},
        },
        "base": {"ref": "main", "repo": {"full_name": "org/repo"}},
    }
    code, _out, err = _invoke(
        ["--config", jira_cfg, "preflight-pr", "--repo", "org/repo", "--pr", "99"],
        client=fake_client,
    )
    assert code == 1
    assert "ERROR:" in err
    assert "Traceback" not in err


def test_cli_jira_tracker_subcommands_end_to_end(
    fake_tracker: FakeIssueTrackerClient,
    tmp_path: Path,
) -> None:
    jira_cfg = str(_write_jira_cfg(tmp_path))
    fake_tracker.issues["PROJ-38"] = make_tracker_issue(
        "PROJ-38",
        title="Jira tracker subcommands",
        description="Line 1\nLine 2",
        url="https://jira.example.com/browse/PROJ-38",
        state_name="To Do",
        state_type="new",
        labels=("ready-for-work", "Feature"),
    )
    fake_tracker.comments["PROJ-38"] = [
        {
            "user": {"login": "jira-worker-account-id"},
            "body": "Deferred-work context lives here",
            "created_at": "2026-11-29T00:00:00Z",
        }
    ]
    fake_tracker.issues["PROJ-39"] = make_tracker_issue(
        "PROJ-39",
        title="Blocked container issue",
        state_name="To Do",
        state_type="new",
        labels=("ready-for-work", "epic"),
    )
    fake_tracker.issues["PROJ-45"] = make_tracker_issue(
        "PROJ-45",
        title="Closed-PR retry loop candidate",
        state_name="To Do",
        state_type="new",
        labels=("ready-for-work", "ai-pr"),
    )

    # 1. tracker-get-issue (including multi-line $GITHUB_OUTPUT heredoc safety)
    get_out = tmp_path / "get_out.txt"
    code, out, err = _invoke(
        [
            "--config",
            jira_cfg,
            "--github-output",
            str(get_out),
            "tracker-get-issue",
            "--issue",
            "PROJ-38",
        ],
        tracker_client=fake_tracker,
    )
    assert code == 0, err
    issue_json = json.loads(out)
    assert issue_json["identifier"] == "PROJ-38"
    assert issue_json["title"] == "Jira tracker subcommands"
    assert issue_json["state"] == "To Do"
    assert issue_json["labels"] == ["ready-for-work", "Feature"]
    assert issue_json["comments"] == [
        {
            "user": {"login": "jira-worker-account-id"},
            "body": "Deferred-work context lives here",
            "created_at": "2026-11-29T00:00:00Z",
        }
    ]
    gh_text = get_out.read_text(encoding="utf-8")
    assert "identifier=PROJ-38\n" in gh_text
    assert "state=To Do\n" in gh_text
    assert "description<<RF_CI_EOF_" in gh_text

    # 2. tracker-comment with inline --body and stdin '-'
    code, out, err = _invoke(
        [
            "--config",
            jira_cfg,
            "tracker-comment",
            "--issue",
            "PROJ-38",
            "--body",
            "Started W1 run",
        ],
        tracker_client=fake_tracker,
    )
    assert code == 0, err
    assert json.loads(out)["ok"] is True

    code, out, err = _invoke(
        ["--config", jira_cfg, "tracker-comment", "--issue", "PROJ-38", "--body", "-"],
        tracker_client=fake_tracker,
        stdin_text="From stdin pipe\nwith newline",
    )
    assert code == 0, err
    assert fake_tracker.posted_comments[-1][1] == "From stdin pipe\nwith newline"

    # 3. tracker-label (--add and --remove, plus validation)
    code, out, err = _invoke(
        [
            "--config",
            jira_cfg,
            "tracker-label",
            "--issue",
            "PROJ-38",
            "--add",
            "ai-pr",
            "--remove",
            "ready-for-work",
        ],
        tracker_client=fake_tracker,
    )
    assert code == 0, err
    lbl_json = json.loads(out)
    assert lbl_json["added"] == ["ai-pr"]
    assert lbl_json["removed"] == ["ready-for-work"]
    assert "ai-pr" in fake_tracker.issues["PROJ-38"].labels
    assert "ready-for-work" not in fake_tracker.issues["PROJ-38"].labels

    code, _out, err = _invoke(
        ["--config", jira_cfg, "tracker-label", "--issue", "PROJ-38"],
        tracker_client=fake_tracker,
    )
    assert code == 1
    code, _out, err = _invoke(
        [
            "--config",
            jira_cfg,
            "tracker-label",
            "--issue",
            "PROJ-38",
            "--add",
            "needs-human",
            "--remove",
            "needs-human",
        ],
        tracker_client=fake_tracker,
    )
    assert code == 1

    # 4. tracker-set-state (configured state and empty no-op). The fake's
    #    `state_types` map is deliberately NOT populated with Jira categories
    #    (it computes is_open from the Linear-only type tuple); only
    #    state_name changes are asserted here.
    code, out, err = _invoke(
        [
            "--config",
            jira_cfg,
            "tracker-set-state",
            "--issue",
            "PROJ-38",
            "--state",
            "In Progress",
        ],
        tracker_client=fake_tracker,
    )
    assert code == 0, err
    st_json = json.loads(out)
    assert st_json["state"] == "In Progress"
    assert st_json["noop"] is False
    assert fake_tracker.state_transitions == [("PROJ-38", "In Progress")]

    code, out, err = _invoke(
        ["--config", jira_cfg, "tracker-set-state", "--issue", "PROJ-38", "--state", ""],
        tracker_client=fake_tracker,
    )
    assert code == 0, err
    assert json.loads(out)["noop"] is True

    # 5. tracker-list-ready: intake_allowed_state_categories + blocking labels
    #    + canonical branch + $GITHUB_OUTPUT description stripping. Earlier
    #    sections left PROJ-38 carrying the `ai-pr` mirror label with
    #    `ready-for-work` removed; restore the intake-eligible shape.
    fake_tracker.remove_label("PROJ-38", "ai-pr")
    fake_tracker.add_labels("PROJ-38", ["ready-for-work"])
    ready_out = tmp_path / "ready_out.txt"
    code, out, err = _invoke(
        [
            "--config",
            jira_cfg,
            "--github-output",
            str(ready_out),
            "tracker-list-ready",
            "--limit",
            "10",
        ],
        tracker_client=fake_tracker,
    )
    assert code == 0, err
    ready_json = json.loads(out)
    assert ready_json["tracker_backend"] == "jira"
    assert ready_json["branch_prefix"] == "agent/"
    assert ready_json["default_branch"] == "main"
    assert ready_json["count"] == 3
    by_id = {item["identifier"]: item for item in ready_json["issues"]}
    assert by_id["PROJ-38"]["branch"] == "agent/PROJ-38"
    assert by_id["PROJ-38"]["eligible"] is True
    assert by_id["PROJ-45"]["branch"] == "agent/PROJ-45"
    # PROJ-45 carries the work-already-attempted `ai-pr` mirror label.
    assert by_id["PROJ-45"]["eligible"] is False
    # PROJ-39 carries container label "epic".
    assert by_id["PROJ-39"]["eligible"] is False
    assert "count=3\n" in ready_out.read_text(encoding="utf-8")
    gh_ready_content = ready_out.read_text(encoding="utf-8")
    assert "issues=" in gh_ready_content
    assert "description" not in gh_ready_content
    assert '"description"' in out

    # 6. State-category gating: an eligible-label issue in a non-intake
    #    category is reported but not eligible; an intake-category issue is.
    fake_tracker.issues["PROJ-60"] = make_tracker_issue(
        "PROJ-60",
        title="Indeterminate category",
        description="Attacker writable free text",
        state_name="Waiting",
        state_type="indeterminate",
        labels=("ready-for-work",),
    )
    fake_tracker.issues["PROJ-61"] = make_tracker_issue(
        "PROJ-61",
        title="Intake category",
        description="Also free text",
        state_name="New",
        state_type="new",
        labels=("ready-for-work",),
    )
    code, out, err = _invoke(
        ["--config", jira_cfg, "--github-output", str(ready_out), "tracker-list-ready"],
        tracker_client=fake_tracker,
    )
    assert code == 0, err
    ready_json = json.loads(out)
    by_id = {item["identifier"]: item for item in ready_json["issues"]}
    assert by_id["PROJ-60"]["eligible"] is False
    assert by_id["PROJ-61"]["eligible"] is True
    assert by_id["PROJ-61"]["state"] == "New"
    assert by_id["PROJ-61"]["branch"] == "agent/PROJ-61"
    gh_ready_content = ready_out.read_text(encoding="utf-8")
    assert "description" not in gh_ready_content
    assert '"description"' in out


def test_cli_jira_tracker_mirror_outcome(
    fake_tracker: FakeIssueTrackerClient,
    fake_client: FakeGitHubClient,
    tmp_path: Path,
) -> None:
    """REC-57: the mirror subcommand mirrors to Jira issues with
    `resolve_outcome_config`'s Jira-aware state names; the GitHub no-op
    string stays `backend_not_linear`."""
    jira_cfg = str(_write_jira_cfg(tmp_path, mirror_pr_lifecycle=True))
    fake_tracker.issues["PROJ-42"] = make_tracker_issue(
        "PROJ-42", labels=("ai-pr",), state_name="In Progress", state_type="started"
    )

    gh_out = tmp_path / "mirror_out.txt"
    code, out, err = _invoke(
        [
            "--config",
            jira_cfg,
            "--github-output",
            str(gh_out),
            "tracker-mirror-outcome",
            "--issue",
            "PROJ-42",
            "--outcome",
            "needs-human",
            "--pr",
            "18",
            "--pr-url",
            "https://github.com/org/repo/pull/18",
            "--reason",
            "W3 round limit",
        ],
        tracker_client=fake_tracker,
    )
    assert code == 0, err
    payload = json.loads(out)
    assert payload["ok"] is True and payload["noop"] == ""
    assert payload["added_labels"] == ["needs-human"]
    assert payload["state_set"] == "Needs Human"
    assert payload["commented"] is True
    gh_text = gh_out.read_text(encoding="utf-8")
    assert "ok=true\n" in gh_text
    assert "issue_id=PROJ-42\n" in gh_text
    assert "commented=true\n" in gh_text
    assert "state_set=Needs Human\n" in gh_text

    # approved outcome mirrors [jira].state_in_review.
    fake_tracker.issues["PROJ-43"] = make_tracker_issue(
        "PROJ-43", labels=("ai-pr",), state_name="In Progress", state_type="started"
    )
    code, out, err = _invoke(
        [
            "--config",
            jira_cfg,
            "tracker-mirror-outcome",
            "--issue",
            "PROJ-43",
            "--outcome",
            "approved",
            "--pr",
            "19",
        ],
        tracker_client=fake_tracker,
    )
    assert code == 0, err
    assert json.loads(out)["state_set"] == "In Review"

    # Re-run converges: no duplicate mirror comment.
    code, out, err = _invoke(
        [
            "--config",
            jira_cfg,
            "tracker-mirror-outcome",
            "--issue",
            "PROJ-42",
            "--outcome",
            "needs-human",
            "--pr",
            "18",
        ],
        tracker_client=fake_tracker,
    )
    assert code == 0, err
    assert json.loads(out)["commented"] is False
    # The approved mirror on PROJ-43 also commented; the idempotence claim is
    # per-issue: PROJ-42 carries exactly one mirror comment.
    assert sum(1 for c in fake_tracker.posted_comments if c[0] == "PROJ-42") == 1

    # GitHub backend keeps the documented no-op string, no tracker touched.
    code, out, err = _invoke(
        [
            "--config",
            str(_write_github_cfg(tmp_path)),
            "tracker-mirror-outcome",
            "--issue",
            "42",
            "--outcome",
            "needs-human",
            "--pr",
            "5",
        ],
        client=FakeGitHubClient(),
    )
    assert code == 0, err
    assert json.loads(out)["noop"] == "backend_not_linear"

    # Tracker API failure -> fail-closed exit 1 with the API error surfaced.
    err_tracker = FakeIssueTrackerClient()
    err_tracker.issues["PROJ-1"] = make_tracker_issue("PROJ-1", labels=("ai-pr",))
    err_tracker.errors["add_labels"] = JiraAPIError("Jira API boom in add_labels")
    code, _out, err = _invoke(
        [
            "--config",
            jira_cfg,
            "tracker-mirror-outcome",
            "--issue",
            "PROJ-1",
            "--outcome",
            "needs-human",
            "--pr",
            "5",
        ],
        tracker_client=err_tracker,
    )
    assert code == 1
    assert "Jira API boom" in err
    assert "Traceback" not in err

    # Out-of-project identifier is rejected by the shared validator.
    code, _out, err = _invoke(
        [
            "--config",
            jira_cfg,
            "tracker-mirror-outcome",
            "--issue",
            "OTHER-7",
            "--outcome",
            "needs-human",
            "--pr",
            "5",
        ],
        tracker_client=fake_tracker,
    )
    assert code == 1
    assert "project_key" in err


# ---------------------------------------------------------------------------
# REC-77: tracker-list-ready fail-closed Jira auth probe
# ---------------------------------------------------------------------------


def test_cli_jira_list_ready_probe_runs_once_and_listing_succeeds(
    fake_tracker: FakeIssueTrackerClient,
    tmp_path: Path,
) -> None:
    """REC-77: the probe runs exactly once per invocation, then listing proceeds."""
    jira_cfg = str(_write_jira_cfg(tmp_path))
    fake_tracker.issues["PROJ-70"] = make_tracker_issue(
        "PROJ-70", labels=("ready-for-work",), state_type="new"
    )
    code, out, err = _invoke(
        ["--config", jira_cfg, "tracker-list-ready"],
        tracker_client=fake_tracker,
    )
    assert code == 0, err
    assert fake_tracker.verify_credentials_calls == ["jira-worker-account-id"]
    assert json.loads(out)["count"] == 1

    # A second invocation probes again (exactly once per tick, never cached
    # across invocations — a token can be revoked between ticks).
    code, _out, _err = _invoke(
        ["--config", jira_cfg, "tracker-list-ready"],
        tracker_client=fake_tracker,
    )
    assert code == 0
    assert fake_tracker.verify_credentials_calls == [
        "jira-worker-account-id",
        "jira-worker-account-id",
    ]


def test_cli_jira_list_ready_probe_failure_aborts_listing(
    fake_tracker: FakeIssueTrackerClient,
    tmp_path: Path,
) -> None:
    """REC-77: a dead token fails the tick loudly BEFORE any listing."""
    jira_cfg = str(_write_jira_cfg(tmp_path))
    fake_tracker.issues["PROJ-70"] = make_tracker_issue(
        "PROJ-70", labels=("ready-for-work",), state_type="new"
    )
    fake_tracker.errors["verify_credentials"] = JiraAuthError(
        "Jira credential rejected ... HTTP 401; check JIRA_EMAIL / JIRA_API_TOKEN",
        status_code=401,
    )
    code, _out, err = _invoke(
        ["--config", jira_cfg, "tracker-list-ready"],
        tracker_client=fake_tracker,
    )
    assert code == 1
    assert "HTTP 401" in err
    assert "Traceback" not in err
    # No listing happened: the poller tick failed loudly instead of idling
    # on an empty (fail-open) result.
    assert fake_tracker.ready_listed_labels == []


def test_cli_jira_list_ready_probe_identity_mismatch_fails_closed(
    fake_tracker: FakeIssueTrackerClient,
    tmp_path: Path,
) -> None:
    """REC-77: a probe from the WRONG accountId fails closed, naming both ids."""
    jira_cfg = str(_write_jira_cfg(tmp_path))
    fake_tracker.issues["PROJ-70"] = make_tracker_issue(
        "PROJ-70", labels=("ready-for-work",), state_type="new"
    )
    fake_tracker.verify_account_id = "wrong-account-id"
    code, _out, err = _invoke(
        ["--config", jira_cfg, "tracker-list-ready"],
        tracker_client=fake_tracker,
    )
    assert code == 1
    assert "wrong-account-id" in err
    assert "jira-worker-account-id" in err
    assert "Traceback" not in err
    # No listing happened: comment-authorship checks depend on this identity.
    assert fake_tracker.ready_listed_labels == []


def test_cli_jira_list_ready_real_client_probe_route_counts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """REC-77 routed-transport check: exactly one /myself probe per tick, and
    a probe failure aborts BEFORE any search request is issued."""
    import urllib.error
    import urllib.parse
    import urllib.request

    from recursion_foundry_ci.jira import UrllibJiraClient
    from tests.test_jira import MYSELF_ROUTE, SEARCH_ROUTE, _FakeResponse

    calls: list[urllib.request.Request] = []

    def fake_open(req: urllib.request.Request) -> _FakeResponse:
        calls.append(req)
        key = f"{req.get_method()} {urllib.parse.urlsplit(req.full_url).path}"
        if key == MYSELF_ROUTE:
            return _FakeResponse({"accountId": "jira-worker-account-id"})
        if key == SEARCH_ROUTE:
            return _FakeResponse({"issues": [], "isLast": True})
        raise AssertionError(f"Unexpected request: {key}")

    client = UrllibJiraClient(
        email="worker@example.com",
        api_token="t0ken",
        base_url="https://jira.example.com",
        project_key="PROJ",
    )
    monkeypatch.setattr(client, "_open", fake_open)
    jira_cfg = str(_write_jira_cfg(tmp_path))
    code, out, err = _invoke(
        ["--config", jira_cfg, "tracker-list-ready"],
        tracker_client=client,
    )
    assert code == 0, err
    route_keys = [f"{req.get_method()} {urllib.parse.urlsplit(req.full_url).path}" for req in calls]
    assert route_keys.count(MYSELF_ROUTE) == 1
    assert route_keys.count(SEARCH_ROUTE) == 1

    # Dead token: the /myself route answers 401 -> the tick aborts and the
    # search route is never hit.
    dead_calls: list[urllib.request.Request] = []

    def dead_open(req: urllib.request.Request) -> _FakeResponse:
        dead_calls.append(req)
        raise urllib.error.HTTPError(
            req.full_url, 401, "Unauthorized", {}, io.BytesIO(b"Unauthorized")
        )

    dead_client = UrllibJiraClient(
        email="worker@example.com",
        api_token="t0ken",
        base_url="https://jira.example.com",
        project_key="PROJ",
    )
    monkeypatch.setattr(dead_client, "_open", dead_open)
    code, _out, err = _invoke(
        ["--config", jira_cfg, "tracker-list-ready"],
        tracker_client=dead_client,
    )
    assert code == 1
    assert "HTTP 401" in err
    dead_routes = [
        f"{req.get_method()} {urllib.parse.urlsplit(req.full_url).path}" for req in dead_calls
    ]
    assert dead_routes.count(MYSELF_ROUTE) == 1
    assert SEARCH_ROUTE not in dead_routes


def test_cli_jira_watchdog_scan_orphan_sweep_and_failures(
    fake_client: FakeGitHubClient,
    fake_tracker: FakeIssueTrackerClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """REC-57: watchdog-scan on a Jira backend runs escalation mirroring and
    the orphan sweep, preserving the Linear exit contracts exactly."""
    from tests.test_watchdog import _cr_reviews

    monkeypatch.delenv("JIRA_EMAIL", raising=False)
    monkeypatch.delenv("JIRA_API_TOKEN", raising=False)
    monkeypatch.delenv("RF_CI_HITL_BACKEND", raising=False)
    jira_cfg = str(_write_jira_cfg(tmp_path))

    # 1. Dry-run orphan sweep on Jira: the stranded claim is reported as
    #    requeue (state_ready configured) with zero tracker mutations.
    fake_tracker.issues["PROJ-7"] = make_tracker_issue(
        "PROJ-7", labels=("ai-pr",), state_name="In Progress", state_type="started"
    )
    fake_client.graphql_responses = [
        {
            "data": {
                "repository": {
                    "openPrs": {"totalCount": 0},
                    "mergedPrs": {"totalCount": 0},
                    "closedPrs": {"totalCount": 0},
                }
            }
        }
    ]
    code, out, err = _invoke(
        ["--config", jira_cfg, "watchdog-scan", "--repo", "org/repo", "--dry-run"],
        client=fake_client,
        tracker_client=fake_tracker,
    )
    assert code == 0, err
    report = json.loads(out)
    assert report["orphan_sweep"]["dry_run"] is True
    assert report["orphan_sweep"]["candidates"][0]["action"] == "requeue"
    assert fake_tracker.added_labels == []
    assert fake_tracker.removed_labels == []

    # 2. Missing Jira credentials during the sweep degrade to exit 0 with
    #    `skipped_reason = "tracker_unavailable: ..."`: the sweep runs
    #    unconditionally on tracker-backed repos, so the lazy client is
    #    constructed and raises JiraAPIError immediately — caught by the
    #    CLI's TrackerAPIError handler.
    code, out, err = _invoke(
        ["--config", jira_cfg, "watchdog-scan", "--repo", "org/repo"],
        client=fake_client,
    )
    assert code == 0, err
    report = json.loads(out)
    assert report["orphan_sweep"]["skipped_reason"].startswith("tracker_unavailable")

    # 3. Stuck-PR escalation mirroring fails -> exit 1, no traceback
    #    (WatchdogAllFetchesFailedError from the tracker mutation error).
    fake_client.prs[88] = {
        "number": 88,
        "state": "OPEN",
        "head": {"ref": "agent/PROJ-42", "sha": "sha-88", "repo": {"full_name": "org/repo"}},
        "labels": [{"name": "ai-pr"}],
    }
    fake_client.reviews[88] = _cr_reviews("2026-10-10T06:00:00Z")
    fake_client.workflow_runs_by_sha["sha-88"] = []
    fake_client.workflow_runs_by_branch["agent/PROJ-42"] = []
    fake_client.check_runs["sha-88"] = []
    fake_client.issue_events[88] = []
    fake_client.comments[88] = []
    # No issue seeded: the mirror's add_labels fails closed (TrackerNotFoundError).
    err_tracker = FakeIssueTrackerClient()
    code, out, err = _invoke(
        ["--config", jira_cfg, "watchdog-scan", "--repo", "org/repo"],
        client=fake_client,
        tracker_client=err_tracker,
    )
    assert code == 1
    assert "ERROR:" in err
    assert "Traceback" not in err


def test_cli_jira_tracker_api_errors_fail_closed_exit_1(
    fake_tracker: FakeIssueTrackerClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("JIRA_EMAIL", raising=False)
    monkeypatch.delenv("JIRA_API_TOKEN", raising=False)
    jira_cfg = str(_write_jira_cfg(tmp_path))

    # 1. Missing issue -> TrackerNotFoundError -> exit 1 without traceback.
    code, _out, err = _invoke(
        ["--config", jira_cfg, "tracker-get-issue", "--issue", "PROJ-404"],
        tracker_client=fake_tracker,
    )
    assert code == 1
    assert "ERROR:" in err
    assert "Traceback" not in err

    # 2. Injected JiraAPIError across all tracker-* subcommands +
    #    preflight-issue + decide-pr-body -> exit 1 (assert behaviorally:
    #    exit 1 + ERROR: + no traceback; message asserted since injected).
    for method, argv in (
        ("get_issue", ["tracker-get-issue", "--issue", "PROJ-1"]),
        ("get_issue", ["preflight-issue", "--issue", "PROJ-1"]),
        ("list_issue_comments", ["decide-pr-body", "--issue", "PROJ-1"]),
        ("post_issue_comment", ["tracker-comment", "--issue", "PROJ-1", "--body", "hi"]),
        ("add_labels", ["tracker-label", "--issue", "PROJ-1", "--add", "ai-pr"]),
        ("remove_label", ["tracker-label", "--issue", "PROJ-1", "--remove", "ready-for-work"]),
        ("set_workflow_state", ["tracker-set-state", "--issue", "PROJ-1", "--state", "In Review"]),
        ("list_ready_issues", ["tracker-list-ready"]),
    ):
        err_tracker = FakeIssueTrackerClient()
        err_tracker.issues["PROJ-1"] = make_tracker_issue(
            "PROJ-1", labels=("ready-for-work",), state_type="new"
        )
        err_tracker.errors[method] = JiraAPIError(f"Jira API boom in {method}")
        code, _out, err = _invoke(["--config", jira_cfg, *argv], tracker_client=err_tracker)
        assert code == 1, (method, argv, err)
        assert f"Jira API boom in {method}" in err
        assert "Traceback" not in err

    # 3. Injected JiraNotFoundError also caught cleanly -> exit 1.
    err_tracker = FakeIssueTrackerClient()
    err_tracker.errors["get_issue"] = JiraNotFoundError("deleted issue")
    code, _out, err = _invoke(
        ["--config", jira_cfg, "tracker-get-issue", "--issue", "PROJ-9"],
        tracker_client=err_tracker,
    )
    assert code == 1
    assert "deleted issue" in err
    assert "Traceback" not in err

    # 4. Missing JIRA_EMAIL / JIRA_API_TOKEN fail closed across
    #    preflight-issue, decide-pr-body, and every tracker-* subcommand
    #    (uninjected live-client path; behavior asserted, not message text).
    for argv in (
        ["preflight-issue", "--issue", "PROJ-42"],
        ["decide-pr-body", "--issue", "PROJ-42"],
        ["tracker-get-issue", "--issue", "PROJ-42"],
        ["tracker-comment", "--issue", "PROJ-42", "--body", "hi"],
        ["tracker-label", "--issue", "PROJ-42", "--add", "ai-pr"],
        ["tracker-set-state", "--issue", "PROJ-42", "--state", "In Review"],
        ["tracker-list-ready"],
        ["tracker-mirror-outcome", "--issue", "PROJ-42", "--outcome", "needs-human", "--pr", "5"],
    ):
        code, _out, err = _invoke(["--config", jira_cfg, *argv])
        assert code == 1, (argv, err)
        assert "ERROR:" in err, argv
        assert "Traceback" not in err, argv


def test_cli_validate_config_emits_pr_admission(tmp_path: Path) -> None:
    cfg = tmp_path / "admission.toml"
    cfg.write_text(
        '[checks]\nrequired = ["Guardrails"]\n'
        '[pr_admission]\nmode = "authors"\nallowed_authors = ["Copilot"]\n',
        encoding="utf-8",
    )
    gh_out = tmp_path / "out.txt"
    code, stdout, stderr = _invoke(
        ["--config", str(cfg), "--github-output", str(gh_out), "validate-config"]
    )
    assert code == 0, stderr
    assert json.loads(stdout)["config"]["pr_admission"]["allowed_authors"] == ["Copilot"]
    assert "pr_admission_mode=authors\n" in gh_out.read_text(encoding="utf-8")


def test_cli_pr_commands_need_no_tracker_section_or_credentials(
    fake_client: FakeGitHubClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """REC-99: without `[tracker]`, PR workflows run with no tracker at all."""
    import recursion_foundry_ci.cli as cli_mod

    for name in ("LINEAR_API_KEY", "JIRA_EMAIL", "JIRA_API_TOKEN"):
        monkeypatch.delenv(name, raising=False)

    calls: list[str] = []
    monkeypatch.setattr(cli_mod, "run_orphan_sweep", lambda *_a, **_k: calls.append("sweep"))
    monkeypatch.setattr(cli_mod, "create_issue_tracker", lambda *_a, **_k: calls.append("tracker"))

    cfg = tmp_path / "no-tracker.toml"
    cfg.write_text('[checks]\nrequired = ["Guardrails"]\n', encoding="utf-8")
    fake_client.prs[5] = {
        "number": 5,
        "state": "open",
        "labels": [{"name": "ai-pr"}],
        # Looks like a Linear/Jira branch, but no tracker is configured.
        "head": {"ref": "agent/issue-REC-42", "sha": "sha-5", "repo": {"full_name": "org/repo"}},
        "base": {"ref": "main", "repo": {"full_name": "org/repo"}},
    }

    code, out, err = _invoke(
        ["--config", str(cfg), "preflight-pr", "--repo", "org/repo", "--pr", "5"],
        client=fake_client,
    )
    assert code == 0, err
    assert json.loads(out)["proceed"] is True

    code, out, err = _invoke(
        ["--config", str(cfg), "watchdog-scan", "--repo", "org/repo"], client=fake_client
    )
    assert code == 0, err
    report = json.loads(out)
    assert report["flagged_prs"] == [5]
    assert report["orphan_sweep"] is None
    assert calls == []


@pytest.mark.parametrize(
    "overrides",
    [
        {"draft": True},
        {"labels": [{"name": "ai-approved"}]},
        {"labels": [{"name": "ai-pr"}, {"name": "ai-approved"}, {"name": "wip"}]},
    ],
)
def test_cli_ci_gate_never_processes_non_admitted_pr(
    fake_client: FakeGitHubClient, tmp_path: Path, overrides: dict[str, object]
) -> None:
    """The stale-`ai-approved` override must not rescue a PR rejected by admission."""
    cfg = tmp_path / "gate.toml"
    cfg.write_text(
        '[checks]\nrequired = ["Guardrails"]\n[pr_admission]\nexclude_labels = ["wip"]\n',
        encoding="utf-8",
    )
    fake_client.prs[5] = {
        "number": 5,
        "state": "open",
        "labels": [{"name": "ai-pr"}, {"name": "ai-approved"}],
        "head": {"ref": "feature/x", "sha": "sha-new", "repo": {"full_name": "org/repo"}},
        "base": {"ref": "main", "repo": {"full_name": "org/repo"}},
        **overrides,
    }
    fake_client.commits["sha-new"] = {"commit": {"committer": {"date": "2026-10-01T02:00:00Z"}}}

    code, out, err = _invoke(
        ["--config", str(cfg), "preflight-pr", "--repo", "org/repo", "--pr", "5"],
        client=fake_client,
    )
    assert code == 0, err
    preflight = json.loads(out)
    args = ["--config", str(cfg), "decide-ci-gate", "--repo", "org/repo", "--pr", "5"]
    args += ["--run-sha", "sha-new", "--preflight-proceed", str(preflight["proceed"]).lower()]
    args += ["--preflight-reason", preflight["reason"]]
    args += ["--preflight-head-sha", preflight["head_sha"]]
    args += ["--preflight-labels", json.dumps(preflight["labels"])]
    code, out, err = _invoke(args, client=fake_client)
    assert code == 0, err
    gate = json.loads(out)
    assert gate["stale_run"] is False
    assert gate["approved_stale"] is True
    assert gate["process_ci"] is False


@pytest.mark.parametrize("old_state", ["CHANGES_REQUESTED", "APPROVED"])
def test_re_review_of_same_commit_needs_a_new_verdict(tmp_path: Path, old_state: str) -> None:
    """REC-111: a re-review that dies is retried and escalated like a first review."""
    cfg = Path(__file__).parent.parent / ".agentic-ci.toml"
    reviewer = load_config(cfg).bots.reviewer_login

    def review(review_id: int, state: str) -> dict[str, object]:
        return {
            "id": review_id,
            "user": {"login": reviewer},
            "state": state,
            "commit_id": "sha-7",
            "submitted_at": f"2026-10-01T10:00:{review_id % 60:02d}Z",
        }

    gh = FakeGitHubClient()
    repo_ref = {"repo": {"full_name": "org/repo"}}
    gh.prs[7] = pr = {
        "number": 7,
        "state": "open",
        "head": {"sha": "sha-7", **repo_ref},
        "base": repo_ref,
        "labels": [{"name": "ai-pr"}],
    }

    def run(command: str, *args: str) -> dict[str, object]:
        argv = ["--config", str(cfg), command, "--repo", "org/repo", "--pr", "7", *args]
        code, out, err = _invoke(argv, client=gh)
        assert code == 0, err
        return json.loads(out)

    def decide(baseline: object, *args: str) -> object:
        extra = ("--head-sha", "sha-7", "--after-review-id", str(baseline), *args)
        return run("decide-no-verdict", *extra)["action"]

    assert run("review-state", "--head-sha", "sha-7")["latest_verdict_id"] == 0
    gh.reviews[7] = [review(10, old_state)]
    baseline = run("review-state", "--head-sha", "sha-7")["latest_verdict_id"]
    assert baseline == 10

    retried = ("--primary-exit-code", "1", "--in-job-retry-attempted", "--retry-token-available")
    assert decide(baseline) == "in_job_retry"
    assert decide(baseline, *retried) == "retrigger"
    gh.comments[7] = [
        {"body": "<!-- ai-review-attempt -->", "user": {"login": "github-actions[bot]"}}
    ] * 2
    assert decide(baseline, *retried) == "escalate"

    # W2 reads the baseline from the step output, where "0" and "" differ.
    output = tmp_path / "out"
    gh.reviews[7] = []
    argv = ["--config", str(cfg), "--github-output", str(output), "review-state"]
    assert _invoke([*argv, "--repo", "org/repo", "--pr", "7"], client=gh)[0] == 0
    assert "latest_verdict_id=0" in output.read_text(encoding="utf-8").splitlines()
    gh.reviews[7] = [review(10, old_state)]

    # The baseline step failed, so the reviewer never ran.
    assert decide("", *retried) == "escalate"

    for new_state in ("CHANGES_REQUESTED", "APPROVED"):
        gh.reviews[7] = [review(10, old_state), review(11, new_state)]
        assert decide(baseline) == "none"

    # W4 dismissed the new approval because someone parked or approved the PR meanwhile.
    gh.reviews[7] = [review(10, old_state), review(11, "DISMISSED")]
    assert decide(baseline) == "in_job_retry"
    for change, reason in (
        ({"labels": [{"name": "ai-pr"}, {"name": "needs-human"}]}, "labeled:needs-human"),
        ({"labels": [{"name": "ai-pr"}, {"name": "ai-approved"}]}, "labeled:ai-approved"),
        ({"labels": []}, "not_admitted:"),
        ({"draft": True}, "not_admitted:pr_is_draft"),
        ({"state": "closed"}, "not_open"),
    ):
        gh.prs[7] = {**pr, **change}
        args = ("--head-sha", "sha-7", "--after-review-id", str(baseline), *retried)
        decision = run("decide-no-verdict", *args)
        assert decision["action"] == "none"
        assert str(decision["reason"]).startswith(reason)

    argv = ["--config", str(cfg), "decide-no-verdict", "--repo", "org/repo", "--pr", "7"]
    argv += ["--head-sha", "sha-7", "--after-review-id", "x"]
    assert _invoke(argv, client=gh)[0] == 1


def test_dismissed_verdict_is_not_a_dead_review_without_worker_app() -> None:
    """W4 may dismiss an approval while W2 still runs. Its comment says how to go on."""
    cfg = Path(__file__).parent.parent / ".agentic-ci.toml"
    login = load_config(cfg).bots.reviewer_login
    gh = FakeGitHubClient()
    repo_ref = {"repo": {"full_name": "org/repo"}}
    gh.prs[7] = {
        "number": 7,
        "state": "open",
        "head": {"sha": "sha-7", **repo_ref},
        "base": repo_ref,
        "labels": [{"name": "ai-pr"}],
    }

    def review(
        review_id: int, state: str, sha: str = "sha-7", author: str = login
    ) -> dict[str, object]:
        return {
            "id": review_id,
            "user": {"login": author},
            "state": state,
            "commit_id": sha,
            "submitted_at": f"2026-10-01T10:00:{review_id:02d}Z",
        }

    def run(command: str, *args: str) -> dict[str, object]:
        argv = ["--config", str(cfg), command, "--repo", "org/repo", "--pr", "7"]
        code, out, err = _invoke([*argv, "--head-sha", "sha-7", *args], client=gh)
        assert code == 0, err
        return json.loads(out)

    def decide(baseline: object, *args: str) -> tuple[object, object]:
        decision = run("decide-no-verdict", "--after-review-id", str(baseline), *args)
        return decision["action"], decision["reason"]

    final = "--in-job-retry-attempted"
    no_app = "--no-worker-app"

    # Dismissed in an earlier run: this run's review is dead, and must not look finished.
    gh.reviews[7] = [review(9, "CHANGES_REQUESTED"), review(10, "DISMISSED")]
    baseline = run("review-state")["latest_verdict_id"]
    assert baseline == 10
    assert decide(baseline, no_app)[0] == "in_job_retry"
    assert decide(baseline, no_app, final) == ("escalate", "no_worker_app")

    # Dismissed in this run, before either decision.
    gh.reviews[7].append(review(11, "DISMISSED"))
    dismissed = ("none", "verdict_dismissed")
    assert decide(baseline, no_app) == dismissed
    assert decide(baseline, no_app, final) == dismissed
    # With a Worker App, W2 reviews again, as before.
    assert decide(baseline)[0] == "in_job_retry"
    assert decide(baseline, final, "--retry-token-available")[0] == "retrigger"

    # Another commit, another reviewer, or a baseline that could not be read.
    for other in (review(11, "DISMISSED", "sha-6"), review(11, "DISMISSED", author="octocat")):
        gh.reviews[7][-1] = other
        assert decide(baseline, no_app, final)[0] == "escalate"
    gh.reviews[7][-1] = review(11, "DISMISSED")
    assert decide("", no_app, final)[0] == "escalate"


def test_push_during_review_is_not_a_dead_review() -> None:
    """REC-116: it used to waste a retry on the old commit and then escalate the PR."""
    cfg = Path(__file__).parent.parent / ".agentic-ci.toml"
    gh = FakeGitHubClient()
    repo_ref = {"repo": {"full_name": "org/repo"}}
    pr = {
        "number": 7,
        "state": "open",
        "head": {"sha": "sha-new", **repo_ref},
        "base": repo_ref,
        "labels": [{"name": "ai-pr"}],
    }
    gh.prs[7] = pr

    def decide(*args: str) -> dict[str, object]:
        argv = ["--config", str(cfg), "decide-no-verdict", "--repo", "org/repo", "--pr", "7"]
        argv += ["--head-sha", "sha-old", "--after-review-id", "0", *args]
        code, out, err = _invoke(argv, client=gh)
        assert code == 0, err
        return json.loads(out)

    final = ("--in-job-retry-attempted", "--retry-token-available")
    attempt = {"body": "<!-- ai-review-attempt -->", "user": {"login": "github-actions[bot]"}}
    for used in (0, 2):  # The budget is 2.
        gh.comments[7] = [attempt] * used
        # Any other action than in_job_retry skips the retry in the same job.
        assert decide()["action"] == "fail_no_token"
        decision = decide(*final)
        assert (decision["action"], decision["reason"]) == ("retrigger", "head_moved")
        assert decision["marker"] == "" and decision["consume_budget"] is False
        assert decision["next_attempt"] == used
        assert decide(*final, "--primary-exit-code", "1") == decision
        assert decide("--in-job-retry-attempted")["action"] == "fail_no_token"

    # REC-110: a review-only install cannot re-trigger W2, and must not escalate a push.
    decision = decide("--in-job-retry-attempted", "--no-worker-app")
    assert (decision["action"], decision["reason"]) == ("none", "head_moved")
    gh.prs[7] = {**pr, "head": {"sha": "sha-old", **repo_ref}}
    decision = decide("--in-job-retry-attempted", "--no-worker-app")
    assert (decision["action"], decision["reason"]) == ("escalate", "no_worker_app")

    # An unreadable head must not look like a push, which would never escalate.
    gh.prs[7] = {**pr, "head": repo_ref}
    assert decide(*final)["action"] == "escalate"
    gh.prs[7] = {**pr, "labels": [{"name": "ai-pr"}, {"name": "needs-human"}]}
    assert decide(*final)["action"] == "none"


@pytest.mark.parametrize(
    ("reviews", "events", "gate_args", "awaiting_fix"),
    [
        pytest.param([("CHANGES_REQUESTED", "sha-1", 1)], [], {}, True, id="ci-re-run"),
        # The label events of the review itself come before its verdict.
        pytest.param(
            [("CHANGES_REQUESTED", "sha-1", 3)], [("requested", 2)], {}, True, id="own-events"
        ),
        pytest.param([], [], {}, False, id="never-reviewed"),
        pytest.param([("CHANGES_REQUESTED", "sha-0", 1)], [], {}, False, id="fix-pushed"),
        pytest.param([("APPROVED", "sha-1", 1)], [], {}, False, id="approved"),
        # W2 deferred a requested re-review because CI was red, and W5 has to catch up.
        pytest.param(
            [("CHANGES_REQUESTED", "sha-1", 1)], [("requested", 2)], {}, False, id="deferred"
        ),
        pytest.param(
            [("CHANGES_REQUESTED", "sha-1", 1)], [("pending", 2)], {}, False, id="deferred-dispatch"
        ),
        # W4 failed, dismissed the approval, and announced that W5 requests a review.
        pytest.param(
            [("CHANGES_REQUESTED", "sha-1", 1), ("DISMISSED", "sha-1", 2)],
            [],
            {},
            False,
            id="later-approval-dismissed",
        ),
        pytest.param(
            [("CHANGES_REQUESTED", "sha-1", 1)],
            [],
            {"--preflight-fixes-allowed": "true"},
            False,
            id="fixes-allowed",
        ),
        # An older workflow does not pass the flag.
        pytest.param(
            [("CHANGES_REQUESTED", "sha-1", 1)],
            [],
            {"--preflight-fixes-allowed": None},
            False,
            id="flag-missing",
        ),
        pytest.param(
            [("CHANGES_REQUESTED", "sha-1", 1)],
            [],
            {"--preflight-proceed": "false"},
            False,
            id="blocked",
        ),
    ],
)
def test_ci_gate_does_not_review_a_review_only_commit_twice(
    fake_client: FakeGitHubClient,
    reviews: list[tuple[str, str, int]],
    events: list[tuple[str, int]],
    gate_args: dict[str, str | None],
    awaiting_fix: bool,
) -> None:
    """Re-running CI must not pay for the same review, or count towards the round limit."""
    reviewer = load_config(Path(DOGFOOD_CFG)).bots.reviewer_login
    fake_client.reviews[5] = [
        {
            "id": hour,
            "user": {"login": reviewer},
            "state": state,
            "commit_id": sha,
            "submitted_at": f"2026-10-01T0{hour}:00:00Z",
        }
        for state, sha, hour in reviews
    ]
    fake_client.issue_events[5] = [
        {
            "event": "labeled",
            "label": {"name": f"ai-review-{label}"},
            "created_at": f"2026-10-01T0{hour}:00:00Z",
        }
        for label, hour in events
    ]
    options = {
        "--run-sha": "sha-1",
        "--preflight-proceed": "true",
        "--preflight-head-sha": "sha-1",
        "--preflight-labels": "[]",
        "--preflight-fixes-allowed": "false",
        **gate_args,
    }
    args = ["--config", DOGFOOD_CFG, "decide-ci-gate", "--repo", "org/repo", "--pr", "5"]
    code, out, err = _invoke(
        [*args, *(x for k, v in options.items() if v is not None for x in (k, v))],
        client=fake_client,
    )
    assert code == 0, err
    gate = json.loads(out)
    assert gate["awaiting_fix"] is awaiting_fix
    assert gate["process_ci"] is (options["--preflight-proceed"] == "true")


def _run_validate_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    in_actions: bool,
    override: str | None = None,
    hitl: str = "slack",
    ready_label: str = "ready-for-work",
    linear: str = "",
) -> tuple[int, str, str, str]:
    """Run `validate-config` and return its exit code, stdout, stderr and step outputs."""
    monkeypatch.setenv("GITHUB_ACTIONS", str(in_actions).lower())
    monkeypatch.delenv("RF_CI_HITL_BACKEND", raising=False)
    if override is not None:
        monkeypatch.setenv("RF_CI_HITL_BACKEND", override)
    tracker = (
        f'backend = "linear"\n{linear}'
        if linear
        else 'backend = "jira"\n[jira]\nbase_url = "https://jira.example.com"\n'
        'project_key = "PROJ"\nworker_author_id = "abc"\n'
    )
    cfg = tmp_path / "pitfall.toml"
    cfg.write_text(
        f'[checks]\nrequired = ["Guardrails"]\n[hitl]\nbackend = "{hitl}"\n'
        f'[labels]\nready_for_work = "{ready_label}"\n[tracker]\n{tracker}',
        encoding="utf-8",
    )
    gh_out = tmp_path / "out.txt"
    gh_out.write_text("", encoding="utf-8")
    code, stdout, stderr = _invoke(
        ["--config", str(cfg), "--github-output", str(gh_out), "validate-config"]
    )
    return code, stdout, stderr, gh_out.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("in_actions", "override", "hitl", "reported"),
    [
        (False, None, "github_comment", "[hitl].backend"),
        (False, "slack", "github_comment", None),
        (False, "github_comment", "slack", "RF_CI_HITL_BACKEND"),
        # Without the variable, a workflow step cannot tell whether HITL_BACKEND is set.
        (True, None, "github_comment", None),
        # `${{ vars.HITL_BACKEND || '' }}` with the variable unset.
        (True, "", "github_comment", "[hitl].backend"),
        (True, "slack", "github_comment", None),
        (True, "github_comment", "slack", "RF_CI_HITL_BACKEND"),
    ],
)
def test_cli_validate_config_github_comment_with_external_tracker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    in_actions: bool,
    override: str | None,
    hitl: str,
    reported: str | None,
) -> None:
    code, stdout, stderr, outputs = _run_validate_config(
        tmp_path, monkeypatch, in_actions=in_actions, override=override, hitl=hitl
    )
    if reported is None:
        assert (code, stderr) == (0, "")
    else:
        prefix = "::warning::" if in_actions else "ERROR: "
        assert stderr.startswith(f'{prefix}{reported} = "github_comment" does not work')
        assert stderr.count("\n") == 1
        assert code == (0 if in_actions else 1)
    assert bool(stdout) == bool(outputs) == (code == 0)


@pytest.mark.parametrize("override", [None, "", "slack"])
def test_cli_bad_jira_label_never_stops_a_workflow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, override: str | None
) -> None:
    def run(in_actions: bool) -> tuple[int, str, str, str]:
        return _run_validate_config(
            tmp_path,
            monkeypatch,
            in_actions=in_actions,
            override=override,
            ready_label="Ready for work",
        )

    code, stdout, stderr, _ = run(in_actions=False)
    assert (code, stdout) == (1, "")
    assert stderr.startswith("ERROR: [labels].ready_for_work must not contain spaces")

    code, stdout, stderr, outputs = run(in_actions=True)
    assert code == 0
    assert stderr.startswith("::warning::[labels].ready_for_work must not contain spaces")
    assert json.loads(stdout)["valid"] is True
    assert "label_ready_for_work=Ready for work\n" in outputs


def test_cli_other_commands_ignore_config_pitfalls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """W6 reports its own failure with `hitl-notify`, which must work with any such config."""
    _run_validate_config(
        tmp_path, monkeypatch, in_actions=True, hitl="noop", ready_label="Ready for work"
    )
    code, _, stderr = _invoke(["--config", str(tmp_path / "pitfall.toml"), "hitl-notify", "x"])
    assert (code, stderr) == (0, "")


def test_cli_validate_config_reports_every_problem(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for in_actions, prefix in ((False, "ERROR: "), (True, "::warning::")):
        _, _, stderr, _ = _run_validate_config(
            tmp_path,
            monkeypatch,
            in_actions=in_actions,
            override="",
            hitl="github_comment",
            ready_label="Ready for work",
        )
        label, hitl = stderr.splitlines()
        assert label.startswith(f"{prefix}[labels].ready_for_work")
        assert hitl.startswith(f"{prefix}[hitl].backend")


def test_cli_validate_config_warnings_cannot_inject_workflow_commands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    code, _, stderr, _ = _run_validate_config(
        tmp_path, monkeypatch, in_actions=True, ready_label="a\\r\\n::error::b%0A::error::c"
    )
    assert code == 0
    assert len(stderr.splitlines()) == 1
    # GitHub decodes `%0A` in a message, so a literal one is encoded too.
    assert "%0A" not in stderr and "b%250A::error::c" in stderr

    from recursion_foundry_ci.cli import _actions_warning

    assert _actions_warning("a\r\n::error::b%") == "::warning::a%0D%0A::error::b%25\n"


@pytest.mark.parametrize(("in_actions", "prefix"), [(False, "WARNING: "), (True, "::warning::")])
def test_cli_validate_config_warnings_leave_outputs_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, in_actions: bool, prefix: str
) -> None:
    code, stdout, stderr, outputs = _run_validate_config(
        tmp_path,
        monkeypatch,
        in_actions=in_actions,
        linear='mirror_pr_lifecycle = true\n[linear]\nteam_key = "REC"\n'
        'worker_author_name = "bot"\nstate_in_progress = "In Progress"\n',
    )
    assert code == 0
    assert stderr.startswith(f"{prefix}[linear].state_in_progress is set without")
    assert stderr.count("\n") == 1
    assert set(json.loads(stdout)) == {"valid", "config"}
    assert "warning" not in outputs.lower()


@pytest.mark.parametrize(
    ("run_sha", "workflow", "event", "status", "acts"),
    [
        ("sha-old", 7, "pull_request", "completed", True),
        # Its end starts W5 again.
        ("sha-old", 7, "pull_request", "in_progress", False),
        ("sha-old", 7, "pull_request", "queued", False),
        # The end of these does not, as far as W5 knows.
        ("sha-old", 7, "push", "in_progress", True),
        ("sha-old", 8, "pull_request", "in_progress", True),
        ("sha-old", None, "", "", True),
        ("sha-new", 7, "pull_request", "in_progress", True),
    ],
)
def test_ci_gate_acts_on_the_head_after_ci_of_an_older_commit(
    fake_client: FakeGitHubClient,
    run_sha: str,
    workflow: int | None,
    event: str,
    status: str,
    acts: bool,
) -> None:
    """REC-136: that run may have cancelled or replaced the one for the head."""
    if workflow:
        run = {"workflow_id": workflow, "event": event, "status": status}
        fake_client.workflow_runs_by_sha["sha-new"] = [run]
    args = ["--config", DOGFOOD_CFG, "decide-ci-gate", "--repo", "org/repo", "--pr", "5"]
    args += ["--run-sha", run_sha, "--preflight-proceed", "true"]
    args += ["--preflight-head-sha", "sha-new", "--preflight-labels", "[]"]
    code, out, err = _invoke([*args, "--workflow-id", "7"], client=fake_client)
    assert code == 0, err
    gate = json.loads(out)
    assert gate["process_ci"] is acts and gate["stale_run"] is not acts
    # An older workflow file passes no workflow, and expects the old answer.
    code, out, err = _invoke(args, client=fake_client)
    assert code == 0 and json.loads(out)["process_ci"] is (run_sha == "sha-new")


@pytest.mark.parametrize(
    ("run_sha", "fixes_allowed", "awaiting_fix"),
    [
        ("sha-new", "true", False),
        ("sha-old", "true", True),
        # A review-only PR never gets the same review twice.
        ("sha-new", "false", True),
        ("sha-old", "false", True),
    ],
)
def test_ci_of_an_older_commit_starts_no_second_review(
    fake_client: FakeGitHubClient, run_sha: str, fixes_allowed: str, awaiting_fix: bool
) -> None:
    """W3 may still be working on the review of the head."""
    fake_client.reviews[5] = [
        {
            "id": 1,
            "user": {"login": load_config(Path(DOGFOOD_CFG)).bots.reviewer_login},
            "state": "CHANGES_REQUESTED",
            "commit_id": "sha-new",
            "submitted_at": "2026-10-01T01:00:00Z",
        }
    ]
    args = ["--config", DOGFOOD_CFG, "decide-ci-gate", "--repo", "org/repo", "--pr", "5"]
    args += ["--run-sha", run_sha, "--workflow-id", "7", "--preflight-proceed", "true"]
    args += ["--preflight-head-sha", "sha-new", "--preflight-labels", "[]"]
    args += ["--preflight-fixes-allowed", fixes_allowed]
    code, out, err = _invoke(args, client=fake_client)
    assert code == 0, err
    assert json.loads(out)["awaiting_fix"] is awaiting_fix


@pytest.mark.parametrize(
    ("run_sha", "attempt", "again"),
    [
        ("sha-new", "1", False),  # another workflow, or CI on `ready_for_review`
        ("sha-new", "2", True),
        ("sha-new", "", True),  # not known, so it may be a re-run
        ("", "", False),  # a draft was marked ready
        ("sha-old", "2", False),
    ],
)
@pytest.mark.parametrize("state", ["APPROVED", "CHANGES_REQUESTED"])
def test_only_a_re_run_of_ci_reviews_a_commit_again(
    fake_client: FakeGitHubClient, run_sha: str, attempt: str, again: bool, state: str
) -> None:
    """REC-138: W4 or W3 may have removed `ai-review-pending` already."""
    config = load_config(Path(DOGFOOD_CFG))
    fake_client.prs[5] = {"head": {"sha": "sha-new"}}
    # A clock is wrong, so the commit's date is later than its review.
    fake_client.commits["sha-new"] = {"commit": {"committer": {"date": "2026-10-01T02:00:00Z"}}}
    fake_client.reviews[5] = [
        {
            "id": 1,
            "user": {"login": config.bots.reviewer_login},
            "state": state,
            "commit_id": "sha-new",
            "submitted_at": "2026-10-01T01:00:00Z",
        }
    ]

    def gate(proceed: str, reason: str, *labels: str) -> dict[str, Any]:
        args = ["--config", DOGFOOD_CFG, "decide-ci-gate", "--repo", "org/repo", "--pr", "5"]
        args += ["--run-sha", run_sha, "--run-attempt", attempt]
        args += ["--workflow-id", "7" if run_sha else "", "--preflight-reason", reason]
        args += ["--preflight-proceed", proceed, "--preflight-head-sha", "sha-new"]
        code, out, err = _invoke(
            [*args, "--preflight-labels", json.dumps(labels)], client=fake_client
        )
        assert code == 0, err
        return json.loads(out)

    result = gate("true", "ok")
    # Red checks still get their fix.
    assert result["process_ci"] is True and result["stale_run"] is False
    assert result["awaiting_fix"] is (state == "CHANGES_REQUESTED" and not again)
    assert result["already_approved"] is (state == "APPROVED" and not again)
    if state == "APPROVED":
        label = config.labels.approved
        assert gate("false", f"blocked_label:{label}", label)["approved_stale"] is again


@pytest.mark.parametrize(
    ("status", "email", "check", "expected"),
    [
        ("cancelled", None, "failure", "interrupted"),
        ("success", None, "failure", "escalate"),
        ("success", None, "success", "interrupted"),
        ("success", None, None, "none"),
        ("success", "octocat@example.com", "failure", "interrupted"),
    ],
)
def test_ci_post_run_reads_the_job_status_the_pushes_and_the_checks(
    fake_client: FakeGitHubClient, status: str, email: str | None, check: str | None, expected: str
) -> None:
    required = load_config(Path(DOGFOOD_CFG)).checks.required
    runs = [{"name": n, "status": "completed", "conclusion": check} for n in required]
    fake_client.check_runs["old"] = runs if check else []
    fake_client.prs[5] = {"labels": [], "head": {"sha": "new" if email else "old"}}
    commit = {"sha": "new", "commit": {"committer": {"email": email}}}
    fake_client.compares["old", "new"] = {"commits": [commit]}
    args = ["--config", DOGFOOD_CFG, "decide-ci-post-run", "--repo", "org/repo", "--pr", "5"]
    args += ["--before-sha", "old", "--worker-outcome", "cancelled", "--job-status", status]
    code, out, err = _invoke(args, client=fake_client)
    assert code == 0, err
    assert json.loads(out)["action"] == expected


def test_wait_for_push_and_the_wait_for_checks_end_after_a_push(
    fake_client: FakeGitHubClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_client.prs[5] = {"head": {"sha": "new"}}
    commit = {"sha": "new", "commit": {"committer": {"email": "octocat@example.com"}}}
    fake_client.compares["old", "new"] = {"commits": [commit]}
    args = ["--config", DOGFOOD_CFG, "wait-for-push", "--repo", "org/repo", "--pr", "5"]
    code, out, err = _invoke([*args, "--head-sha", "old"], client=fake_client)
    assert code == 0, err
    assert json.loads(out) == {"head_sha": "new"}
    fake_client.check_runs["new"] = [
        {"name": name, "status": "completed", "conclusion": "success"}
        for name in load_config(Path(DOGFOOD_CFG)).checks.required
    ]
    code, out, err = _invoke([*args, "--head-sha", "new", "--or-green"], client=fake_client)
    assert code == 0 and json.loads(out) == {"head_sha": "new"}, err
    fake_client.check_runs.clear()

    now = [0.0]
    fake_time = functools.partial(
        wait_for_checks,
        monotonic=lambda: now[0],
        sleep=lambda seconds: now.__setitem__(0, now[0] + seconds),
    )
    monkeypatch.setattr("recursion_foundry_ci.cli.wait_for_checks", fake_time)
    args = ["--config", DOGFOOD_CFG, "evaluate-checks", "--repo", "org/repo", "--wait"]

    def waited(*more: str) -> float:
        now[0] = 0.0
        assert _invoke([*args, *more], client=fake_client)[0] == 1
        return now[0]

    assert waited("--ref", "old", "--pr", "5") == 60
    assert waited("--ref", "new", "--pr", "5") == 1800
    assert waited("--ref", "old") == 1800


@pytest.mark.parametrize(
    ("run_sha", "states", "already_approved"),
    [
        ("sha-old", ["sha-new APPROVED"], True),
        ("sha-old", ["sha-new CHANGES_REQUESTED", "sha-new APPROVED"], True),
        # Not the last word, or not about the head.
        ("sha-old", ["sha-new APPROVED", "sha-new CHANGES_REQUESTED"], False),
        ("sha-old", ["sha-old APPROVED"], False),
        ("sha-old", ["sha-new DISMISSED"], False),
        ("sha-old", [], False),
        # Somebody re-ran CI of the head, as before.
        ("sha-new", ["sha-new APPROVED"], False),
    ],
)
def test_ci_of_an_older_commit_starts_no_review_of_an_approved_head(
    fake_client: FakeGitHubClient, run_sha: str, states: list[str], already_approved: bool
) -> None:
    """REC-136: without W4, nothing else tells W5 that the bot has approved the head."""
    fake_client.reviews[5] = [
        {
            "id": i,
            "user": {"login": load_config(Path(DOGFOOD_CFG)).bots.reviewer_login},
            "commit_id": state.split()[0],
            "state": state.split()[1],
            "submitted_at": f"2026-10-01T0{i}:00:00Z",
        }
        for i, state in enumerate(states)
    ]
    args = ["--config", DOGFOOD_CFG, "decide-ci-gate", "--repo", "org/repo", "--pr", "5"]
    args += ["--run-sha", run_sha, "--workflow-id", "7", "--preflight-proceed", "true"]
    args += ["--preflight-head-sha", "sha-new", "--preflight-labels", "[]"]
    # Also on a review-only PR.
    for fixes_allowed in ("true", "false"):
        more = ["--preflight-fixes-allowed", fixes_allowed]
        code, out, err = _invoke([*args, *more], client=fake_client)
        assert code == 0, err
        gate = json.loads(out)
        # If a check of the head has failed, W5 still fixes it.
        assert gate["process_ci"] is True and gate["already_approved"] is already_approved


@pytest.mark.parametrize(
    ("event", "label", "hour", "already_approved"),
    [
        ("unlabeled", "ai-approved", 2, False),
        ("unlabeled", "ai-approved", 0, True),  # before this approval
        ("labeled", "ai-approved", 2, True),
        ("unlabeled", "ai-review-pending", 2, True),
    ],
)
def test_an_approval_without_its_label_is_repeated(
    fake_client: FakeGitHubClient, event: str, label: str, hour: int, already_approved: bool
) -> None:
    """REC-138: W4 adds `ai-approved` only after a new approval."""
    login = load_config(Path(DOGFOOD_CFG)).bots.reviewer_login
    fake_client.reviews[5] = [
        {
            "id": i,
            "user": {"login": login},
            "commit_id": sha,
            "state": state,
            "submitted_at": f"2026-10-01T0{i}:30:00Z",
        }
        # W4 has dismissed the approval of a commit that was gone by then.
        for i, (sha, state) in enumerate([("sha-new", "APPROVED"), ("sha-gone", "DISMISSED")], 1)
    ]
    created_at = f"2026-10-01T0{hour}:00:00Z"
    fake_client.issue_events[5] = [
        {"event": event, "label": {"name": label}, "created_at": created_at}
    ]
    args = ["--config", DOGFOOD_CFG, "decide-ci-gate", "--repo", "org/repo", "--pr", "5"]
    args += ["--run-sha", "sha-new", "--workflow-id", "7", "--run-attempt", "1"]
    args += ["--preflight-proceed", "true", "--preflight-head-sha", "sha-new"]
    code, out, err = _invoke([*args, "--preflight-labels", "[]"], client=fake_client)
    assert code == 0, err
    assert json.loads(out)["already_approved"] is already_approved


@pytest.mark.parametrize(
    ("run_sha", "approved", "clears"),
    [
        # The commit's date is later than its approval, because a clock is wrong.
        ("sha-old", "sha-new", False),
        ("sha-new", "sha-new", True),
        ("sha-old", "sha-old", True),
    ],
)
def test_ci_of_an_older_commit_leaves_the_approval_of_the_head_alone(
    fake_client: FakeGitHubClient, run_sha: str, approved: str, clears: bool
) -> None:
    """REC-136: W5 would clear `ai-approved` and, with this approval, request no new review."""
    config = load_config(Path(DOGFOOD_CFG))
    fake_client.prs[5] = {"head": {"sha": "sha-new"}}
    fake_client.commits["sha-new"] = {"commit": {"committer": {"date": "2026-10-01T10:15:00Z"}}}
    fake_client.reviews[5] = [
        {
            "id": 1,
            "user": {"login": config.bots.reviewer_login},
            "commit_id": approved,
            "state": "APPROVED",
            "submitted_at": "2026-10-01T10:10:00Z",
        }
    ]
    label = config.labels.approved
    args = ["--config", DOGFOOD_CFG, "decide-ci-gate", "--repo", "org/repo", "--pr", "5"]
    args += ["--run-sha", run_sha, "--workflow-id", "7", "--preflight-proceed", "false"]
    args += ["--preflight-reason", f"blocked_label:{label}", "--preflight-head-sha", "sha-new"]
    code, out, err = _invoke([*args, "--preflight-labels", json.dumps([label])], client=fake_client)
    assert code == 0, err
    gate = json.loads(out)
    assert gate["process_ci"] is gate["approved_stale"] is clears
    # Whoever clears the label also lets a new review start.
    assert not (clears and gate["already_approved"])
