"""End-to-end offline tests for the `rf-ci` CLI subcommands and `$GITHUB_OUTPUT` writer."""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest

from recursion_foundry_ci.cli import run_cli, write_github_outputs
from tests.conftest import FakeGitHubClient

REPO_ROOT = Path(__file__).resolve().parent.parent
DOGFOOD_CFG = str(REPO_ROOT / ".agentic-ci.toml")


def _invoke(
    argv: list[str],
    *,
    client: FakeGitHubClient | None = None,
) -> tuple[int, str, str]:
    out = io.StringIO()
    err = io.StringIO()
    code = run_cli(argv, client=client, stdout=out, stderr=err)
    return code, out.getvalue(), err.getvalue()


def test_write_github_outputs_handles_booleans_and_multiline_heredoc(tmp_path: Path) -> None:
    out_file = tmp_path / "github_output.txt"
    write_github_outputs(
        out_file,
        {"ok": True, "skip": False, "details": "Unit Tests=success\nLint=failure"},
    )
    content = out_file.read_text(encoding="utf-8")
    assert "ok=true\n" in content
    assert "skip=false\n" in content
    assert "details<<RF_CI_EOF_" in content
    assert "Unit Tests=success\nLint=failure\n" in content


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
    # Default (omitted [tracker]) emits the github backend additively.
    assert "tracker_backend=github" in gh_content
    assert "linear_team_key=" in gh_content


def test_cli_validate_config_emits_tracker_backend_and_linear_team_key(tmp_path: Path) -> None:
    cfg = tmp_path / "tracker.toml"
    cfg.write_text(
        '[checks]\nrequired = ["Guardrails"]\n'
        '[tracker]\nbackend = "linear"\n'
        '[linear]\nteam_key = "REC"\n',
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


def test_cli_preflight_scan_checks_reviews_recovery_watchdog_prompt_and_hitl(
    fake_client: FakeGitHubClient,
    tmp_path: Path,
) -> None:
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
            "user": {"login": "rf-ci-reviewer[bot]"},
            "state": "APPROVED",
            "commit_id": "sha-7",
            "submitted_at": "2026-10-01T01:00:00Z",
        }
    ]
    fake_client.commits["sha-7"] = {"commit": {"committer": {"date": "2026-10-01T00:30:00Z"}}}
    fake_client.comments[7] = []

    # preflight-issue
    code, out, err = _invoke(
        ["--config", DOGFOOD_CFG, "preflight-issue", "--repo", "org/repo", "--issue", "7"],
        client=fake_client,
    )
    assert code == 0, err
    assert json.loads(out)["proceed"] is True

    # preflight-pr
    code, out, err = _invoke(
        [
            "--config",
            DOGFOOD_CFG,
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
        ["--config", DOGFOOD_CFG, "scan-protected-paths", "--repo", "org/repo", "--pr", "7"],
        client=fake_client,
    )
    assert code == 0, err
    assert json.loads(out)["clean"] is True

    fake_client.pr_files[7] = [{"filename": ".github/workflows/ci.yml"}]
    code, out, _ = _invoke(
        ["--config", DOGFOOD_CFG, "scan-protected-paths", "--repo", "org/repo", "--pr", "7"],
        client=fake_client,
    )
    assert code == 2
    assert json.loads(out)["clean"] is False

    # evaluate-checks
    code, out, err = _invoke(
        ["--config", DOGFOOD_CFG, "evaluate-checks", "--repo", "org/repo", "--ref", "sha-7"],
        client=fake_client,
    )
    assert code == 0, err
    assert json.loads(out)["all_green"] is True

    # review-state
    code, out, err = _invoke(
        [
            "--config",
            DOGFOOD_CFG,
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
        ["--config", DOGFOOD_CFG, "decide-pr-body", "--repo", "org/repo", "--issue", "7"],
        client=fake_client,
    )
    assert code == 0, err
    assert json.loads(out)["closes_issue"] is True

    # decide-no-verdict
    code, out, err = _invoke(
        [
            "--config",
            DOGFOOD_CFG,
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
            DOGFOOD_CFG,
            "decide-noop-round",
            "--repo",
            "org/repo",
            "--pr",
            "7",
            "--before-sha",
            "sha-7",
            "--reviewer",
            "rf-ci-reviewer[bot]",
        ],
        client=fake_client,
    )
    assert code == 0, err
    assert json.loads(out)["action"] == "reclaim"

    # watchdog-scan (dry-run)
    code, out, err = _invoke(
        ["--config", DOGFOOD_CFG, "watchdog-scan", "--repo", "org/repo", "--dry-run"],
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
        ["--config", DOGFOOD_CFG, "hitl-notify", "--backend", "noop", "Hello operator"]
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
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The watchdog's flag comment and the github_comment HITL notification land
    on the same PR — the HITL notify must be skipped to avoid double-posting."""
    import recursion_foundry_ci.cli as cli_mod
    from tests.test_watchdog import _cr_reviews, _stuck_pr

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
        ["--config", DOGFOOD_CFG, "watchdog-scan", "--repo", "org/repo"],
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
            "user": {"login": "rf-ci-reviewer[bot]"},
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
