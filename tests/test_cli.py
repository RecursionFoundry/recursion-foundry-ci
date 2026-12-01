"""End-to-end offline tests for the `rf-ci` CLI subcommands and `$GITHUB_OUTPUT` writer."""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest

from recursion_foundry_ci.cli import run_cli, write_github_outputs
from recursion_foundry_ci.linear import LinearAPIError, LinearNotFoundError
from recursion_foundry_ci.markers import MARKER_DEFERRED_WORKFLOWS
from recursion_foundry_ci.tracker import TrackerAPIError
from tests.conftest import FakeGitHubClient, FakeIssueTrackerClient, make_tracker_issue

REPO_ROOT = Path(__file__).resolve().parent.parent
DOGFOOD_CFG = str(REPO_ROOT / ".agentic-ci.toml")


def _invoke(
    argv: list[str],
    *,
    client: FakeGitHubClient | None = None,
    tracker_client: FakeIssueTrackerClient | None = None,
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
    assert data["config"]["linear"]["team_key"] == "REC"
    content = gh_out.read_text(encoding="utf-8")
    assert "tracker_backend=linear" in content
    assert "linear_team_key=REC" in content
    assert "linear_worker_author_name=rf-ci-worker" in content
    assert "label_ready_for_work=Ready for work" in content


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
            "--require-ai-pr",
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

    # watchdog-scan (dry-run)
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

    # decide-ci-post-run: unchanged SHA with worker success -> escalate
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

    # decide-ci-post-run: head moved -> no escalation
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


def _write_linear_cfg(tmp_path: Path, *, team_key: str = "REC") -> Path:
    cfg = tmp_path / "linear.toml"
    cfg.write_text(
        '[repo]\nbranch_prefix = "agent/"\n'
        '[checks]\nrequired = ["Guardrails"]\n'
        '[hitl]\nbackend = "noop"\n'
        '[tracker]\nbackend = "linear"\n'
        f'[linear]\nteam_key = "{team_key}"\nworker_author_name = "rf-ci-worker"\n'
        'state_needs_human = "Needs Human"\nstate_in_review = "In Review"\n'
        'state_ready = "Backlog"\n',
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
