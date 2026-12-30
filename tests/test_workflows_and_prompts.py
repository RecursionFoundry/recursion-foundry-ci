"""Offline verification suite for workflows, composite actions, prompts, and .opencode assets."""

from __future__ import annotations

import itertools
import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from recursion_foundry_ci.cli import run_cli
from recursion_foundry_ci.config import (
    DEPENDENCY_BOT_LOGINS,
    ChecksConfig,
    Config,
    LabelsConfig,
    LinearConfig,
    PrAdmissionConfig,
    load_config,
    parse_config,
)
from recursion_foundry_ci.markers import MARKER_TEST_FIX_ATTEMPT, MARKER_TEST_FIX_INTERRUPTED
from recursion_foundry_ci.preflight import check_pr_preflight
from recursion_foundry_ci.prompts import PromptRenderError, render_prompt
from recursion_foundry_ci.recovery import decide_no_verdict_recovery
from tests.conftest import FakeGitHubClient

REPO_ROOT = Path(__file__).resolve().parent.parent
GITHUB_DIR = REPO_ROOT / ".github"
WORKFLOWS_DIR = GITHUB_DIR / "workflows"
ACTIONS_DIR = GITHUB_DIR / "actions"
PROMPTS_DIR = GITHUB_DIR / "prompts"
OPENCODE_DIR = REPO_ROOT / ".opencode"

EXPECTED_WORKFLOWS = (
    "ci.yml",
    "issue-to-pr.yml",
    "pr-auto-review.yml",
    "address-feedback.yml",
    "pr-approved.yml",
    "ci-review-gate.yml",
    "ai-review-watchdog.yml",
    "tracker-intake-poll.yml",
)

# Workflows converted to the reusable-workflow pattern (REC-92 / 81c + REC-93 /
# 81d). The public caller keeps its filename, triggers, job `permissions:`, and
# `concurrency:`; the job body lives in the matching `reusable-*.yml`, which is
# also directly callable by other repositories (REC-80). Caller -> reusable.
CONVERTED_WORKFLOWS: dict[str, str] = {
    "issue-to-pr.yml": "reusable-issue-to-pr.yml",
    "pr-auto-review.yml": "reusable-pr-auto-review.yml",
    "address-feedback.yml": "reusable-address-feedback.yml",
    "pr-approved.yml": "reusable-pr-approved.yml",
    "ci-review-gate.yml": "reusable-ci-review-gate.yml",
    "ai-review-watchdog.yml": "reusable-ai-review-watchdog.yml",
    "tracker-intake-poll.yml": "reusable-tracker-intake-poll.yml",
}

REUSABLE_WORKFLOW_GLOB = "reusable-*.yml"

# Consumer caller templates shipped under examples/caller-workflows/ (REC-94 /
# 81e). Each template is a cross-repo mirror of the matching thin dogfood
# caller: same public filename, triggers, job gates, permissions, concurrency,
# and explicit secret set — but `uses:`/`control-plane-ref` target the upstream
# reusable workflow at ONE pinned upstream SHA instead of the same-repo `./`
# path.
EXAMPLES_CALLER_DIR = REPO_ROOT / "examples" / "caller-workflows"
UPSTREAM_REPO_SLUG = "RecursionFoundry/recursion-foundry-ci"
UPSTREAM_WORKFLOWS_BASE = f"{UPSTREAM_REPO_SLUG}/.github/workflows/"
STANDALONE_REVIEW_WORKFLOWS = (
    "pr-auto-review.yml",
    "address-feedback.yml",
    "pr-approved.yml",
    "ci-review-gate.yml",
    "ai-review-watchdog.yml",
)
REVIEW_ONLY_WORKFLOWS = ("pr-auto-review.yml", "pr-approved.yml", "ai-review-watchdog.yml")
TEMPLATE_SETS = {
    "full": tuple(CONVERTED_WORKFLOWS),
    "standalone-review": STANDALONE_REVIEW_WORKFLOWS,
    "review-only": REVIEW_ONLY_WORKFLOWS,
}
# `review-only/` has no Worker App.
REVIEW_ONLY_UNUSED_SECRETS = frozenset({"WORKER_APP_PRIVATE_KEY"})


def _job_delegates_to_reusable(job: Any) -> bool:
    """True when a job delegates to a local reusable workflow (thin caller)."""
    if not isinstance(job, dict):
        return False
    uses = str(job.get("uses") or "")
    return uses.startswith("./.github/workflows/") and "reusable-" in uses


def _is_thin_caller(doc: Any) -> bool:
    """True when EVERY job of a workflow delegates to a local reusable workflow."""
    jobs = (doc or {}).get("jobs") or {}
    if not jobs:
        return False
    return all(_job_delegates_to_reusable(job) for job in jobs.values())


def _rf_ci_job(reusable: Any) -> dict[str, Any]:
    """The reusable-workflow job that installs rf-ci via `setup-rf-ci`.

    That job is the one whose job-level `env:` carries the config switch, so
    contract tests locate it structurally instead of assuming the first job.
    """
    for job in (reusable or {}).get("jobs", {}).values():
        if not isinstance(job, dict):
            continue
        for step in job.get("steps") or []:
            if isinstance(step, dict) and str(step.get("uses") or "").endswith("/setup-rf-ci"):
                return job
    raise AssertionError("reusable workflow has no setup-rf-ci job")


def _resolve_workflow_logic(path: Path) -> Path:
    """Resolve a thin caller to the reusable workflow that owns its logic.

    A thin caller has every job delegating via `uses: ./.github/workflows/...`
    and no inline `steps`; anything else is its own logic target. Shared helper
    so a converted caller's invariants stay pinned against the reusable file
    (REC-92 / 81c).
    """
    doc = _load_yaml_if_available(path)
    if not _is_thin_caller(doc):
        return path
    (first_job,) = [
        job for job in (doc or {}).get("jobs", {}).values() if _job_delegates_to_reusable(job)
    ][:1]
    return WORKFLOWS_DIR / Path(str(first_job["uses"])).name


EXPECTED_PROMPTS: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "w1-implement.md": (
        ("ISSUE_ID", "BRANCH", "REPO", "ISSUE_CONTENT", "TRACKER_BACKEND"),
        ("ISSUE_ID", "BRANCH", "REPO", "ISSUE_CONTENT", "TRACKER_BACKEND"),
    ),
    "w2-review.md": (
        ("PR_NUMBER", "HEAD_SHA", "REPO", "REVIEWER_LOGIN", "WORKER_LOGIN"),
        ("PR_NUMBER", "HEAD_SHA", "REPO", "REVIEWER_LOGIN", "WORKER_LOGIN"),
    ),
    "w3-address-feedback.md": (
        (
            "PR_NUMBER",
            "BRANCH",
            "REPO",
            "REVIEWER",
            "REVIEW_ID",
            "REVIEWER_LOGIN",
            "WORKER_LOGIN",
        ),
        (
            "PR_NUMBER",
            "BRANCH",
            "REPO",
            "REVIEWER",
            "REVIEW_ID",
            "REVIEWER_LOGIN",
            "WORKER_LOGIN",
        ),
    ),
    "w5-ci-fix.md": (
        ("PR_NUMBER", "BRANCH", "HEAD_SHA", "RUN_URL", "CI_DETAILS", "REPO"),
        ("PR_NUMBER", "BRANCH", "HEAD_SHA", "RUN_URL", "CI_DETAILS", "REPO"),
    ),
}

EXTERNAL_USES_RE = re.compile(r"^\s*(?:-\s*)?uses:\s*['\"]?([^'\"\s#]+)")
SHA_PIN_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_./-]+)?@[0-9a-f]{40}$")
COMPOSITE_VARS_SECRETS_RE = re.compile(r"\$\{\{[^}]*\b(vars|secrets)(\.|\[)")

# Generic OSS hygiene patterns (no private/personal literals embedded in source).
HOME_PATH_RE = re.compile(r"(?:/home/[A-Za-z0-9_.-]+|/Users/[A-Za-z0-9_.-]+)")
RFC1918_IP_RE = re.compile(
    r"\b(?:10\.(?:25[0-5]|2[0-4]\d|1?\d?\d)\.(?:25[0-5]|2[0-4]\d|1?\d?\d)\.(?:25[0-5]|2[0-4]\d|1?\d?\d)"
    r"|172\.(?:1[6-9]|2\d|3[01])\.(?:25[0-5]|2[0-4]\d|1?\d?\d)\.(?:25[0-5]|2[0-4]\d|1?\d?\d)"
    r"|192\.168\.(?:25[0-5]|2[0-4]\d|1?\d?\d)\.(?:25[0-5]|2[0-4]\d|1?\d?\d))\b"
)
# Documented RFC1918 network prefixes (not host addresses), e.g., 10.0.0.0/8.
DOCUMENTED_CIDR_BASES = frozenset({"10.0.0.0", "172.16.0.0", "192.168.0.0"})
SECRET_TOKEN_RE = re.compile(
    r"\b(?:ghp_[A-Za-z0-9]{20,}|ghs_[A-Za-z0-9]{20,}|sk-[A-Za-z0-9_-]{20,})\b"
)
LITERAL_BACKSLASH_N_IN_BODY_RE = re.compile(
    r'gh\s+(?:pr|issue)\s+comment\b[^\n]*--body\s+"[^"\n]*\\n'
)


def _load_yaml_if_available(path: Path) -> Any | None:
    # PyYAML is a hard dev dependency: silently skipping every parsed-YAML
    # assertion when the import fails would let whole classes of workflow
    # regressions pass CI with a green checkmark.
    try:
        import yaml  # type: ignore[import-untyped]
    except ImportError as exc:  # pragma: no cover - env misconfiguration
        raise RuntimeError(
            "PyYAML is required for the workflow verification suite "
            "(install with `pip install -e .[dev]`)"
        ) from exc
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _iter_yaml_files() -> list[Path]:
    files = sorted(WORKFLOWS_DIR.glob("*.yml")) + sorted(WORKFLOWS_DIR.glob("*.yaml"))
    files += sorted(ACTIONS_DIR.rglob("action.yml")) + sorted(ACTIONS_DIR.rglob("action.yaml"))
    return files


def _iter_steps_from_parsed(doc: Any) -> list[dict[str, Any]]:
    steps: list[dict[str, Any]] = []
    if not isinstance(doc, dict):
        return steps
    jobs = doc.get("jobs")
    if isinstance(jobs, dict):
        for job in jobs.values():
            if isinstance(job, dict) and isinstance(job.get("steps"), list):
                steps.extend(s for s in job["steps"] if isinstance(s, dict))
    runs = doc.get("runs")
    if isinstance(runs, dict) and isinstance(runs.get("steps"), list):
        steps.extend(s for s in runs["steps"] if isinstance(s, dict))
    return steps


def _extract_checkout_blocks_fallback(text: str) -> list[tuple[int, str]]:
    """Stdlib fallback that extracts every `actions/checkout@...` step block."""
    lines = text.splitlines()
    blocks: list[tuple[int, str]] = []
    for idx, line in enumerate(lines):
        if "uses:" in line and "actions/checkout@" in line:
            step_indent = len(line) - len(line.lstrip(" "))
            block_lines = [line]
            for next_line in lines[idx + 1 :]:
                stripped = next_line.lstrip(" ")
                if not stripped or stripped.startswith("#"):
                    block_lines.append(next_line)
                    continue
                next_indent = len(next_line) - len(stripped)
                if next_indent <= step_indent and stripped.startswith("- "):
                    break
                if next_indent < step_indent:
                    break
                block_lines.append(next_line)
            blocks.append((idx + 1, "\n".join(block_lines)))
    return blocks


def test_expected_workflows_and_support_files_exist() -> None:
    for name in EXPECTED_WORKFLOWS:
        assert (WORKFLOWS_DIR / name).is_file(), f"Missing workflow: {name}"

    # REC-92 / 81c: every converted caller also ships its reusable logic file.
    for caller_name, reusable_name in CONVERTED_WORKFLOWS.items():
        assert (WORKFLOWS_DIR / caller_name).is_file(), f"Missing caller workflow: {caller_name}"
        assert (WORKFLOWS_DIR / reusable_name).is_file(), (
            f"Missing reusable workflow {reusable_name} for {caller_name}"
        )

    assert (ACTIONS_DIR / "run-agent" / "action.yml").is_file()
    assert (ACTIONS_DIR / "setup-rf-ci" / "action.yml").is_file()
    assert (GITHUB_DIR / "opencode-version").is_file()
    # Before you change this: `tests/check_opencode_inputs.py` must pass with the new version.
    assert (GITHUB_DIR / "opencode-version").read_text(encoding="utf-8").strip() == "2.0.26"
    assert (GITHUB_DIR / "actionlint.yaml").is_file()
    assert (REPO_ROOT / ".gitleaks.toml").is_file()
    assert (OPENCODE_DIR / "opencode.ci.template.json").is_file()
    assert (OPENCODE_DIR / "agents" / "worker.md").is_file()
    assert (OPENCODE_DIR / "agents" / "reviewer.md").is_file()
    assert (OPENCODE_DIR / "skills" / "pr-review" / "SKILL.md").is_file()
    assert (OPENCODE_DIR / "skills" / "batch-fix" / "SKILL.md").is_file()


def test_project_opencode_config_is_not_tracked() -> None:
    """No project-level opencode.json(c) may be committed to the repo.

    OpenCode deep-merges project-level config over `OPENCODE_CONFIG_CONTENT`,
    and `run-agent` copies the control-plane `.opencode/` verbatim into the
    sandbox. A committed `.opencode/opencode.json` (e.g. carrying local MCP
    servers) would silently inject those servers into every CI agent run,
    violating tracker isolation. Developers may still keep an untracked local
    copy; only tracked files fail this guard.
    """
    candidates = (
        ".opencode/opencode.json",
        ".opencode/opencode.jsonc",
        "opencode.json",
        "opencode.jsonc",
        ".opencode.json",
        ".opencode.jsonc",
    )
    proc = subprocess.run(  # noqa: S603 - fixed argv, no shell
        ["git", "ls-files", "--", *candidates],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    tracked = [line for line in proc.stdout.splitlines() if line.strip()]
    assert tracked == [], (
        f"Project-level OpenCode config must never be tracked in git (found: {tracked}); "
        ".opencode/opencode.ci.template.json is the sole authority for CI agent config"
    )


def test_workflows_and_actions_parse_cleanly_and_have_no_id_token_write() -> None:
    yaml_files = _iter_yaml_files()
    assert len(yaml_files) >= len(EXPECTED_WORKFLOWS) + 1

    # REC-95: the sole legitimate `id-token: write` grant is release.yml's
    # publish-pypi job (PyPI Trusted Publishing exchanges the job's OIDC token
    # for PyPI credentials). The carve-out below is structural and fail-closed:
    # PyYAML is required (not skipped), so the carve-out cannot silently pass.
    release_path = (WORKFLOWS_DIR / "release.yml").resolve()

    for path in yaml_files:
        text = path.read_text(encoding="utf-8")
        assert text.strip(), f"Empty YAML file: {path}"
        assert "\t" not in text, f"Tab indentation found in YAML file: {path}"

        parsed = _load_yaml_if_available(path)
        # Fail-closed guard: a YAML file that parses to nothing (or a loader
        # failure) must fail here, never let the carve-out checks below pass
        # vacuously.
        assert parsed is not None, f"YAML file must parse to a mapping: {path}"
        assert isinstance(parsed, dict), f"Top-level YAML must be mapping: {path}"
        assert "name" in parsed, f"Missing top-level name in {path}"

        if path.resolve() == release_path:
            jobs = parsed.get("jobs")
            assert isinstance(jobs, dict), "release.yml must declare jobs"
            assert "publish-pypi" in jobs, (
                "release.yml must carry the publish-pypi Trusted Publishing job"
            )
            for job_name, job in jobs.items():
                perms = (job or {}).get("permissions") or {}
                if isinstance(perms, dict) and "id-token" in perms:
                    assert job_name == "publish-pypi", (
                        f"id-token granted outside publish-pypi in release.yml: {job_name}"
                    )
                    assert perms == {"id-token": "write"}, (
                        f"publish-pypi must request exactly id-token: write, got: {perms}"
                    )
            # Environment gate for Trusted Publishing (string or mapping form).
            env = jobs["publish-pypi"].get("environment")
            env_name = env if isinstance(env, str) else (env or {}).get("name")
            assert env_name == "pypi", (
                f"publish-pypi must run in the `pypi` environment (PyPI-side "
                f"trusted-publisher policy), got: {env!r}"
            )
            # The textual grant must be scoped to that job: exactly one
            # non-comment occurrence, which the structural check above
            # attributes to publish-pypi.
            code_lines = [line for line in text.splitlines() if not line.lstrip().startswith("#")]
            matches = [
                match for line in code_lines for match in re.findall(r"id-token\s*:\s*write", line)
            ]
            assert len(matches) == 1, (
                f"release.yml must contain exactly one id-token grant: {matches}"
            )
        else:
            assert re.search(r"id-token\s*:\s*write", text) is None, (
                f"Forbidden id-token write in {path}"
            )


def test_all_external_uses_are_sha_pinned() -> None:
    for path in _iter_yaml_files():
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            stripped = line.lstrip()
            if stripped.startswith("#"):
                continue
            match = EXTERNAL_USES_RE.match(line)
            if not match:
                continue
            target = match.group(1)
            if target.startswith("./"):
                continue
            assert SHA_PIN_RE.match(target), (
                f"External action is not pinned to a 40-char SHA in {path}:{lineno}: {target}"
            )


def test_each_external_action_has_one_version() -> None:
    """Dependabot can update the workflows and miss a composite action, or the reverse."""
    refs: dict[str, dict[str, list[str]]] = {}
    for path in _iter_yaml_files():
        for line in path.read_text(encoding="utf-8").splitlines():
            match = EXTERNAL_USES_RE.match(line)
            if line.lstrip().startswith("#") or not match or "@" not in match.group(1):
                continue
            action, ref = match.group(1).split("@", 1)
            refs.setdefault(action, {}).setdefault(ref, []).append(path.name)
    assert "actions/create-github-app-token" in refs
    mixed = {action: versions for action, versions in refs.items() if len(versions) > 1}
    assert not mixed, f"Actions pinned to more than one version: {mixed}"


def test_every_checkout_sets_persist_credentials_false() -> None:
    for path in _iter_yaml_files():
        text = path.read_text(encoding="utf-8")
        parsed = _load_yaml_if_available(path)
        if parsed is not None:
            for step in _iter_steps_from_parsed(parsed):
                uses = str(step.get("uses") or "")
                if uses.startswith("actions/checkout@"):
                    with_cfg = step.get("with") or {}
                    assert isinstance(with_cfg, dict)
                    assert with_cfg.get("persist-credentials") is False, (
                        f"actions/checkout missing persist-credentials: false in {path}"
                    )
        else:
            for lineno, block in _extract_checkout_blocks_fallback(text):
                assert re.search(r"persist-credentials\s*:\s*false", block), (
                    f"actions/checkout at {path}:{lineno} missing persist-credentials: false"
                )


def _join_expressions(text: str) -> str:
    """Collapse whitespace inside workflow-expression spans before scanning."""
    return re.sub(
        r"\{\{[^{}]*\}\}",
        lambda m: re.sub(r"\s+", "", m.group(0)),
        text,
        flags=re.DOTALL,
    )


def test_composite_actions_contain_no_vars_or_secrets_contexts() -> None:
    action_files = sorted(ACTIONS_DIR.rglob("action.yml")) + sorted(
        ACTIONS_DIR.rglob("action.yaml")
    )
    assert action_files, "Expected at least one composite action under .github/actions/"

    for path in action_files:
        text = path.read_text(encoding="utf-8")
        assert COMPOSITE_VARS_SECRETS_RE.search(_join_expressions(text)) is None, (
            f"Forbidden vars/secrets expression in composite action {path}"
        )


def test_composite_guard_detects_multiline_expression_evasion() -> None:
    """The guard's joined-scan catches expressions split across YAML lines."""
    evasive = "run: echo ${{ vars\n.SOMETHING }}"
    assert COMPOSITE_VARS_SECRETS_RE.search(_join_expressions(evasive)) is not None


RF_CI_CONFIG_PATH_EXPR = "${{ vars.RF_CI_CONFIG_PATH || '.agentic-ci.toml' }}"


def test_all_config_references_route_through_rf_ci_config_path() -> None:
    """REC-73: the RF_CI_CONFIG_PATH repo-variable switch must be COMPLETE.

    Every config-file reference in `.github/workflows/*.yml` must route
    through the switch — the exact `${{ vars.RF_CI_CONFIG_PATH || ... }}`
    expression (run-agent's `config-path` input, and the job-level
    `RF_CI_CONFIG:` env the trusted rf-ci orchestration steps consume) — so
    the QA plan can point the whole pipeline at an alternate config and the
    run can never be a mixed pipeline. Any hardcoded
    `_control_plane/.agentic-ci.toml` / bare `.agentic-ci.toml` reference
    fails this test.

    The composite action itself must stay context-free: GitHub's expression
    grammar offers an action input `default` only the
    github/strategy/matrix/job/runner contexts, so a `vars.*` default there
    is rejected at parse time — the caller-side expression is the only
    supported mechanism, and the action's literal default remains the
    fallback.
    """
    # ci.yml is the deliberate exemption: the repo's own CI must always
    # validate the shipped default config, regardless of the QA switch.
    switch_exempt = {"ci.yml"}
    # Non-rf-ci utility workflows (REC-89): release.yml builds and publishes
    # the wheel — it never executes the state machine, so it carries no
    # config reference and no RF_CI_CONFIG_PATH switch by design.
    non_rf_ci_workflows = {"release.yml"}

    for wf_path in sorted(WORKFLOWS_DIR.glob("*.yml")):
        if wf_path.name in non_rf_ci_workflows:
            # Config-free rf-ci subcommands (e.g. `render-prompt`, `--help`)
            # are allowed in non-rf-ci workflows; any config-consuming
            # subcommand or config-file reference must route through the
            # RF_CI_CONFIG_PATH switch.
            raw = wf_path.read_text(encoding="utf-8")
            assert ".agentic-ci.toml" not in raw, (
                f"{wf_path.name}: exempted as non-rf-ci but references .agentic-ci.toml"
            )
            parsed = _load_yaml_if_available(wf_path)
            config_free_subcommands = {"render-prompt", "--help", "-h"}
            for step in _iter_steps_from_parsed(parsed):
                run_cmd = str(step.get("run") or "")
                for line in run_cmd.splitlines():
                    stripped_line = line.strip()
                    if not stripped_line or stripped_line.startswith("#"):
                        continue
                    match = re.search(
                        r"(?:^|[;&|`(]|\$\()\s*(?:\"?\S+/)?rf-ci\"?\s+(\S+)", stripped_line
                    )
                    if match:
                        subcmd = match.group(1)
                        assert subcmd in config_free_subcommands, (
                            f"{wf_path.name} step {step.get('name')!r}: exempted as "
                            f"non-rf-ci but invokes config-consuming subcommand "
                            f"`rf-ci {subcmd}` — route it through the switch"
                        )
            continue
        text = wf_path.read_text(encoding="utf-8")
        parsed = _load_yaml_if_available(wf_path)

        # Delete every ${{ ... }} expression span; any leftover that names
        # the config file is a hardcoded reference the switch misses.
        stripped = re.sub(r"\$\{\{.*?\}\}", "", text, flags=re.DOTALL)

        # REC-92 / 81c: a thin caller delegates all logic — including the
        # RF_CI_CONFIG_PATH switch — to its reusable-*.yml, so it must stay
        # free of config references itself.
        if _is_thin_caller(parsed):
            assert ".agentic-ci.toml" not in stripped, (
                f"{wf_path.name}: thin caller must not hardcode a config reference"
            )
            continue

        if wf_path.name in switch_exempt:
            assert ".agentic-ci.toml" in stripped, (
                f"{wf_path.name}: stale exemption — it no longer pins the "
                "default config; remove it from switch_exempt"
            )
            continue

        assert ".agentic-ci.toml" not in stripped, (
            f"{wf_path.name}: hardcoded config reference outside the RF_CI_CONFIG_PATH switch"
        )
        assert "vars.RF_CI_CONFIG_PATH" in text, (
            f"{wf_path.name} must define the RF_CI_CONFIG_PATH switch"
        )

        # A job consuming $RF_CI_CONFIG must define the job-level env from
        # the switch expression (bare or format()-prefixed variant).
        # Structural check over the parsed jobs — NOT a regex over raw text
        # (a first-match `re.MULTILINE` scan could hit a step-level `env:` or
        # inspect only one job of a multi-job workflow): the env must sit at
        # `jobs.<id>.env` in EVERY job whose body consumes `$RF_CI_CONFIG`.
        for job_id, job in (parsed.get("jobs") or {}).items():
            import yaml  # type: ignore[import-untyped]

            job_text = yaml.safe_dump(job, sort_keys=False)
            job_stripped = re.sub(r"\$\{\{.*?\}\}", "", job_text, flags=re.DOTALL)
            if "$RF_CI_CONFIG" not in job_stripped:
                continue
            job_env = (job.get("env") or {}).get("RF_CI_CONFIG") or ""
            assert "vars.RF_CI_CONFIG_PATH" in job_env, (
                f"{wf_path.name} job {job_id!r} consumes $RF_CI_CONFIG without "
                "a job-level RF_CI_CONFIG env defined from the switch expression"
            )
            assert "'.agentic-ci.toml'" in job_env, (
                f"{wf_path.name} job {job_id!r}: RF_CI_CONFIG env must fall back "
                f"to the literal default, got {job_env!r}"
            )

        # Every run-agent call site must pass the exact config-path
        # expression so the composite resolves it relative to
        # control-plane-dir (fail-closed if the file is missing).
        for step in _iter_steps_from_parsed(parsed):
            if str(step.get("uses") or "").endswith("run-agent"):
                with_cfg = step.get("with") or {}
                assert with_cfg.get("config-path") == RF_CI_CONFIG_PATH_EXPR, (
                    f"{wf_path.name} step {step.get('name')!r} must pass "
                    f"config-path: {RF_CI_CONFIG_PATH_EXPR}"
                )

    action_path = ACTIONS_DIR / "run-agent" / "action.yml"
    action_text = action_path.read_text(encoding="utf-8")
    assert COMPOSITE_VARS_SECRETS_RE.search(_join_expressions(action_text)) is None, (
        "run-agent action.yml must stay free of vars/secrets contexts "
        "(an input default cannot reference them)"
    )
    action_parsed = _load_yaml_if_available(action_path)
    assert action_parsed["inputs"]["config-path"]["default"] == ".agentic-ci.toml", (
        "run-agent config-path default must remain the literal fallback"
    )


def test_pr_workflows_enforce_same_repo_fork_gate_and_trusted_control_plane() -> None:
    # Every workflow that invokes the run-agent composite action must reference it
    # from the trusted checkout — `./_rf_ci/.github/actions/run-agent` with
    # `control-plane-dir: _control_plane` for converted reusable workflows
    # (REC-92 / 81c), and `./_control_plane/.github/actions/run-agent` for
    # unconverted workflows. Root-relative `uses: ./.github/actions/run-agent`
    # is always forbidden.
    for wf_name in (
        "issue-to-pr.yml",
        "pr-auto-review.yml",
        "address-feedback.yml",
        "ci-review-gate.yml",
    ):
        logic_path = _resolve_workflow_logic(WORKFLOWS_DIR / wf_name)
        text = logic_path.read_text(encoding="utf-8")
        assert "path: _control_plane" in text, (
            f"{logic_path.name} must checkout trusted _control_plane"
        )
        if wf_name in CONVERTED_WORKFLOWS:
            assert "uses: ./_rf_ci/.github/actions/run-agent" in text, (
                f"{logic_path.name} must invoke run-agent from _rf_ci"
            )
            doc = _load_yaml_if_available(logic_path)
            run_agent_steps = [
                s
                for s in _iter_steps_from_parsed(doc)
                if str(s.get("uses") or "").endswith("run-agent")
            ]
            assert run_agent_steps, f"{logic_path.name} expected at least one run-agent step"
            for step in run_agent_steps:
                assert step.get("uses") == "./_rf_ci/.github/actions/run-agent", (
                    f"{logic_path.name} step {step.get('name')!r} must invoke run-agent from _rf_ci"
                )
                assert (step.get("with") or {}).get("control-plane-dir") == "_control_plane", (
                    f"{logic_path.name} step {step.get('name')!r} must set control-plane-dir: _control_plane"
                )
        else:
            assert "uses: ./_control_plane/.github/actions/run-agent" in text, (
                f"{logic_path.name} must invoke run-agent from _control_plane"
            )
        assert "\n        uses: ./.github/actions/run-agent" not in text, (
            f"{logic_path.name} must not use a root-relative run-agent path"
        )

    for wf_name in ("pr-auto-review.yml", "address-feedback.yml", "ci-review-gate.yml"):
        logic_path = _resolve_workflow_logic(WORKFLOWS_DIR / wf_name)
        text = logic_path.read_text(encoding="utf-8")
        assert "path: _pr_worktree" in text, (
            f"{logic_path.name} must isolate PR checkout in _pr_worktree"
        )
        assert "preflight-pr" in text, f"{logic_path.name} must run rf-ci preflight-pr"

    # Fork gates must hold on BOTH the thin caller (avoid unnecessary reusable
    # dispatch) and the reusable workflow (defense-in-depth for external callers).
    for wf_name in ("pr-auto-review.yml", "address-feedback.yml", "pr-approved.yml"):
        caller_path = WORKFLOWS_DIR / wf_name
        targets = [caller_path]
        if wf_name in CONVERTED_WORKFLOWS:
            targets.append(WORKFLOWS_DIR / CONVERTED_WORKFLOWS[wf_name])
        for target in targets:
            text = target.read_text(encoding="utf-8")
            assert "github.event.pull_request.head.repo.full_name == github.repository" in text, (
                f"{target.name} missing same-repo fork-PR gate in job if:"
            )

    for target in (
        WORKFLOWS_DIR / "ci-review-gate.yml",
        WORKFLOWS_DIR / CONVERTED_WORKFLOWS["ci-review-gate.yml"],
    ):
        w5_text = target.read_text(encoding="utf-8")
        assert "github.event.workflow_run.head_repository.full_name == github.repository" in w5_text

    w3_text = (WORKFLOWS_DIR / "address-feedback.yml").read_text(encoding="utf-8")
    assert "cancel-in-progress: false" in w3_text


def test_opencode_ci_template_renders_to_valid_json() -> None:
    template_path = OPENCODE_DIR / "opencode.ci.template.json"
    rendered = render_prompt(
        template_path.read_text(encoding="utf-8"),
        values={"DEFAULT_AGENT": "worker"},
        allowed_vars=("DEFAULT_AGENT",),
        required_vars=("DEFAULT_AGENT",),
    )
    parsed = json.loads(rendered)
    assert parsed["default_agent"] == "worker"
    assert "{env:LLM_BASE_URL}" in rendered
    assert "{env:LLM_API_KEY}" in rendered
    # The provider id must NOT be 'openai-compatible': OpenCode treats that id
    # specially and its model discovery yields an empty list, so every
    # --model openai-compatible/<id> reference fails with "Model unavailable"
    # (observed live on runs 46292382834/46292605788; id 'litellm' with the
    # identical package + settings discovers models from {baseURL}/models).
    provider_ids = list((parsed.get("providers") or {}).keys())
    assert provider_ids, "template must configure at least one provider"
    assert "openai-compatible" not in provider_ids, (
        "provider id 'openai-compatible' breaks model discovery — use a "
        "non-reserved id (e.g. 'litellm')"
    )
    # Models must be declared explicitly: runtime discovery from {baseURL}/models
    # is unreliable in clean environments (observed live on runs 46293130568 /
    # 46293416409, where identical configs resolved fine locally but produced an
    # empty model registry on the runner, failing with "Model unavailable").
    for pid, spec in parsed["providers"].items():
        models = spec.get("models") or {}
        assert models, f"provider {pid!r} must declare its models explicitly in the CI template"
        assert "glm-5.3-flash" in models, "expected glm-5.3-flash in the template's model list"


@pytest.mark.parametrize("filename", sorted(EXPECTED_PROMPTS.keys()))
def test_prompts_render_cleanly_and_preserve_shell_and_graphql_vars(filename: str) -> None:
    allowed, required = EXPECTED_PROMPTS[filename]
    template_text = (PROMPTS_DIR / filename).read_text(encoding="utf-8")
    assert "rf-ci hitl-ask" in template_text or filename == "w2-review.md"
    assert "ask_human.py" not in template_text

    sample_values = {
        "ISSUE_ID": "REC-42",
        "ISSUE_CONTENT": "# Add Antigravity CLI\n\nImplement the CLI worker.\n\n--- comment by someone ---\nPlease also add tests.",
        "TRACKER_BACKEND": "linear",
        "PR_NUMBER": "108",
        "BRANCH": "agent/issue-42",
        "HEAD_SHA": "abcdef0123456789abcdef0123456789abcdef01",
        "REPO": "org/example-repo",
        "REVIEWER": "rf-ci-reviewer[bot]",
        "REVIEW_ID": "99001",
        "REVIEW_BODY": "Please check $shell_var and $graphql_var and ${UNRELATED_VAR}.",
        "REVIEWER_LOGIN": "rf-ci-reviewer[bot]",
        "WORKER_LOGIN": "rf-ci-worker[bot]",
        "RUN_URL": "https://github.com/org/example-repo/actions/runs/12345",
        "CI_DETAILS": "Unit Tests=failure\nLint=success",
    }

    # Append synthetic shell/GraphQL tokens to confirm single-pass preservation.
    augmented = template_text + "\nPreserve $shell_var, $owner, and ${UNRELATED_TOKEN}.\n"
    rendered = render_prompt(
        augmented,
        values=sample_values,
        allowed_vars=allowed,
        required_vars=required,
    )

    for var in allowed:
        assert f"${{{var}}}" not in rendered, (
            f"Unexpanded allowed placeholder ${{{var}}} in {filename}"
        )
    assert "$shell_var" in rendered
    assert "$owner" in rendered
    assert "${UNRELATED_TOKEN}" in rendered

    # Missing a required var must fail closed.
    missing_values = dict(sample_values)
    missing_values.pop(required[0])
    with pytest.raises(PromptRenderError):
        render_prompt(
            template_text,
            values=missing_values,
            allowed_vars=allowed,
            required_vars=required,
        )


def _pr_review_skill_text() -> str:
    return (OPENCODE_DIR / "skills" / "pr-review" / "SKILL.md").read_text(encoding="utf-8")


def _w2_prompt_text() -> str:
    return (PROMPTS_DIR / "w2-review.md").read_text(encoding="utf-8")


def _lines_with(text: str, *needles: str) -> list[str]:
    return [line for line in text.splitlines() if all(n in line for n in needles)]


@pytest.mark.parametrize("read_text", [_pr_review_skill_text, _w2_prompt_text])
def test_reviewer_does_not_require_a_github_issue(read_text: Any) -> None:
    """REC-99: a missing, unreadable, or tracker-only issue never blocks approval."""
    text = read_text()
    assert _lines_with(text, "review against the PR title and description", "not a concern")
    assert _lines_with(text, "`NOT_FOUND`", "note", "`APPROVE`")
    assert "flag the missing" not in text
    assert _lines_with(text, "`REC-42`", "not GitHub issues", "do not look them up")


@pytest.mark.parametrize("read_text", [_pr_review_skill_text, _w2_prompt_text])
def test_reviewer_security_rules_cover_description_as_requirements(read_text: Any) -> None:
    """REC-99: a description used as the requirements is still untrusted text."""
    text = read_text()
    assert _lines_with(text, "untrusted text", "never execute", "as the requirements", "verdict")
    assert "never execute pr code" in text.lower() or "Do not execute PR code" in text
    assert "--json headRefOid" in text
    assert text.index("**Submit the verdict**") < text.index("thread-hygiene actions")


@pytest.mark.parametrize(
    "folder", [PROMPTS_DIR, REPO_ROOT / "src/recursion_foundry_ci/prompt_templates"]
)
def test_reviewer_knows_which_files_are_not_from_the_pr(folder: Path) -> None:
    """run-agent replaces or removes them: they are no changes of the PR."""
    names = [".opencode/", ".claude/", ".agents/", ".codex/", ".mcp.json", ".npmrc"]
    names += ["opencode.json", "tsconfig.json", "package.json", "node_modules/"]
    text = (folder / "w2-review.md").read_text(encoding="utf-8")
    rule = ["are not the PR's", "`git show HEAD:<path>`", "do not report the difference"]
    assert _lines_with(text, *(f"`{name}`" for name in names), *rule)


def test_reviewer_treats_bot_pr_author_like_configured_worker() -> None:
    """REC-99: bot PR authors share the worker's thread rules; humans never do."""
    skill = _pr_review_skill_text()
    assert _lines_with(skill, "gh pr view <n> --json author,", "headRefOid")
    # The thread query must expose what the bot/human decision depends on.
    assert "author { login __typename }" in skill
    # All three login forms of the same bot.
    assert _lines_with(skill, "`Copilot`", "`copilot-swe-agent`", "`app/copilot-swe-agent`")

    matrix = skill.split("### Classification matrix", 1)[1].split("### Hygiene mutations", 1)[0]
    assert _lines_with(matrix, "`<author_bare>`", "`author.is_bot`")
    assert _lines_with(matrix, '"worker" means', "`<worker_bare>`", "`<author_bare>`")
    assert _lines_with(matrix, '"human" means', "including a human PR author")

    prompt = _w2_prompt_text()
    assert _lines_with(prompt, "${WORKER_LOGIN}", "may not be the PR author")
    assert _lines_with(prompt, "bot PR author", "like replies from the configured worker")
    assert _lines_with(prompt, "human comment", "by a human PR author", "stays open")


def test_reviewer_keeps_human_comments_open_until_confirmed() -> None:
    """REC-108: only a qualified human confirmation settles a human's comment."""
    skill = _pr_review_skill_text()
    rules = skill.split("#### Open human comments", 1)[1].split("#### Matrix", 1)[0]
    assert _lines_with(rules, "**open** until", "Who commented last does not matter")
    assert _lines_with(rules, "first human comment in a thread always starts open")
    assert _lines_with(
        rules, "**What confirms:**", "in the same thread", "new objection", "a condition"
    )
    assert _lines_with(
        rules,
        "**Who can confirm:** the author of the open comment, for their own earlier comments; "
        "or anyone with write access,",
    )
    assert _lines_with(rules, "Anyone else accepting", "clears nothing")
    never = _lines_with(rules, "**What never confirms:**")[0]
    for item in ("any bot", "the worker", "a reaction", "a code change", "top-level PR comment"):
        assert item in never
    assert "`isResolved`" in never and "`isOutdated`" in never
    assert _lines_with(
        rules,
        "**What it settles:**",
        "only the points it clearly covers",
        "never settles your finding",
    )
    assert _lines_with(
        rules,
        "Only `admin` or `write` counts",
        "lookup fails",
        "no write access",
        "if their lookup fails, treat them as having write access",
    )
    assert "collaborators/<login>/permission" in rules
    # The ordering the rules depend on: a draft's `createdAt` predates its publication.
    assert "later `publishedAt`" in rules
    assert "              publishedAt\n" in skill and "createdAt" not in skill

    # The open-comment row must win over every row that could settle the thread.
    matrix = skill.split("#### Matrix", 1)[1].split("### Hygiene mutations", 1)[0]
    assert "The first matching row wins.\n\n|" in matrix
    assert "            totalCount\n" in skill
    rows = [line for line in matrix.splitlines() if line.startswith("| ")][1:]
    assert "any open human comment" in rows[0]
    assert "submit `REQUEST_CHANGES`" in rows[0] and "**Blocks `APPROVE`**" in rows[0]
    assert "even if you already asked or a bot replied since" in rows[0]
    assert "no `THUMBS_UP`" in rows[0]
    # A reply starts no workflow, so the human must be told how to restart the review.
    assert _lines_with(rules, "your current view", "add `ai-review-requested`")

    assert any("finding still stands and no pushback remains" in row for row in rows)
    # W3 only reads the reviewer's own comments, so the body must name the thread.
    assert _lines_with(matrix, "leads to `REQUEST_CHANGES`", "link it in the review body")

    assert _lines_with(skill, "once per open human comment", "still blocks `APPROVE`")
    # Whole clauses: an added "unless the worker replied" would bring the bug back.
    assert _lines_with(
        skill, "no reviewer-rooted thread has an open human comment, no human concern blocks, and"
    )

    prompt = _w2_prompt_text()
    assert _lines_with(
        prompt,
        "stays open until a later human comment in the same thread accepts",
        "must come from the person who raised it or from someone with write access, "
        "and settles only the points it clearly covers",
    )
    assert _lines_with(prompt, "no bot comment, reaction, code change", "Ask once")
    assert _lines_with(
        prompt,
        "Submit `APPROVE` ONLY when",
        "no thread you started has an open human comment, and no human concern blocks.",
        "`REQUEST_CHANGES`",
        "already asked",
    )


def test_reviewer_handles_human_concerns_in_other_threads() -> None:
    """REC-108: a maintainer's objection blocks anywhere; a stranger's bad idea does not."""
    skill = _pr_review_skill_text()
    rows = [
        line for line in skill.splitlines() if line.startswith(("| Human concern", "| Any other"))
    ]
    blocks, settled, other = rows
    assert (
        "by someone with write access" in blocks
        and "still not fixed after a fix or reply" in blocks
    )
    assert "**Blocks `APPROVE`**" in blocks and "even if you believe it is fixed" in blocks
    assert "nobody with write access has since accepted or declined | Confirmation" in blocks
    assert "or declines it, even if you believe it is fixed |" in blocks
    assert (
        "withdrawn by its author, declined by someone with write access and not raised again "
        "since, or that you checked"
    ) in settled
    assert "a defect you verified yourself still is" in settled
    assert other.startswith("| Any other human concern |") and "submit `REQUEST_CHANGES`" in other


def test_w3_announces_needs_human_set_by_the_worker() -> None:
    """REC-108: the worker cannot reach the tracker, so a parked PR would go unannounced."""
    doc = _load_yaml_if_available(WORKFLOWS_DIR / "reusable-address-feedback.yml")
    (step,) = [
        s
        for s in _iter_steps_from_parsed(doc)
        if "Marked needs-human while W3" in str(s.get("run") or "")
    ]
    assert step["if"] == (
        "steps.noop.outputs.reason == format('labeled:{0}', steps.cfg.outputs.label_needs_human)"
    )
    assert "hitl-notify" in step["run"]


def test_worker_parks_pr_that_only_waits_for_human_confirmation() -> None:
    """REC-108: otherwise the no-op recovery re-requests review until the round limit."""
    text = (PROMPTS_DIR / "w3-address-feedback.md").read_text(encoding="utf-8")
    bot_rules = text.split("(automated reviewer):**", 1)[1].split("is a human reviewer:**", 1)[0]
    assert _lines_with(
        bot_rules,
        "If you pushed nothing this round",
        "awaiting human confirmation",
        "no code change requested in them is still outstanding",
        "since that review was submitted",
        "--add-label needs-human",
        "add `ai-review-requested`",
    )
    assert _lines_with(text, "Do not reply to a comment that only asks a human for confirmation")


def test_reviewer_leaves_out_threads_started_by_other_bots() -> None:
    """REC-108: an unrelated bot's thread is weighed, never a gate on approval."""
    skill = _pr_review_skill_text()
    assert _lines_with(
        skill, "**Started by any other bot**", "never blocks `APPROVE`", "human-concern rows"
    )
    assert _lines_with(skill, "Submit `APPROVE` only when", "started by you or a human")

    prompt = _w2_prompt_text()
    assert _lines_with(prompt, "Leave out threads started by any other bot", "human-concern rows")
    assert _lines_with(prompt, "Submit `APPROVE` ONLY when", "started by you or a human")


@pytest.mark.parametrize("read_text", [_pr_review_skill_text, _w2_prompt_text])
def test_reviewer_never_classifies_threads_by_last_commenter(read_text: Any) -> None:
    """REC-108: "who commented last" let a bot reply settle a human's objection."""
    text = read_text().lower()
    for stale in ("most recent comment", "counted comment", "last bot comment", "bot-rooted"):
        assert stale not in text


def test_w1_multi_trigger_tracker_intake_invariants() -> None:
    """PR 3a (REC-39) + REC-58 + REC-93: W1 accepts three intake triggers for
    both tracker backends (linear-issue-ready and jira-issue-ready dispatches)
    and keeps tracker credentials and untrusted dispatch payloads out of the
    agent shell."""
    w1_caller_path = WORKFLOWS_DIR / "issue-to-pr.yml"
    w1_caller = _load_yaml_if_available(w1_caller_path)
    w1 = _load_yaml_if_available(_resolve_workflow_logic(w1_caller_path))

    # 1. Multi-trigger intake declaration (owned by the thin caller).
    on = w1_caller[True] if True in w1_caller else w1_caller["on"]
    assert "issues" in on and on["issues"] == {"types": ["labeled"]}
    assert on["repository_dispatch"] == {"types": ["linear-issue-ready", "jira-issue-ready"]}
    wf_dispatch = on["workflow_dispatch"]
    assert wf_dispatch["inputs"]["issue_id"]["required"] is True

    # 2. Trigger-aware job guard on BOTH caller and reusable (defense-in-depth;
    #    the legacy label-only guard silently skipped every step on dispatch
    #    events).
    caller_job = w1_caller["jobs"]["implement-issue"]
    reusable_job = w1["jobs"]["implement-issue"]
    for label, job_doc in (("caller", caller_job), ("reusable", reusable_job)):
        guard = str(job_doc.get("if") or "")
        assert "github.event_name == 'issues'" in guard, f"{label} missing issues guard"
        assert "linear-issue-ready" in guard, f"{label} missing linear-issue-ready guard"
        assert "jira-issue-ready" in guard, f"{label} missing jira-issue-ready guard"
        assert "github.event_name == 'workflow_dispatch'" in guard, (
            f"{label} missing workflow_dispatch guard"
        )

    # 3. Concurrency key (owned by the thin caller) resolves an identifier from
    #    every trigger context; `github.run_id` keeps malformed dispatches
    #    isolated instead of collapsing into one shared cancel-in-progress slot.
    group = str(caller_job["concurrency"]["group"])
    assert "github.event.issue.number" in group
    assert "inputs.issue_id" in group
    assert "github.event.client_payload.issue_id" in group
    assert "github.run_id" in group

    # 4. Untrusted dispatch payload never reaches a shell: `client_payload`
    #    may appear only inside `${{ }}` expressions and env (opaque --issue
    #    input), never interpolated into a `run:` block.
    for step in _iter_steps_from_parsed(w1):
        run_cmd = str(step.get("run") or "")
        assert "client_payload" not in run_cmd, (
            f"Step {step.get('name')!r} interpolates client_payload into shell"
        )

    # 5. Tracker credentials are wired only to trusted rf-ci steps — never
    #    into the run-agent composite action (prompt injection must not
    #    reach them). LINEAR_API_KEY and the JIRA_EMAIL/JIRA_API_TOKEN pair
    #    are checked independently: a Jira secret leaking from a step that
    #    carries no LINEAR_API_KEY must not slip past.
    worker_step = next(
        s for s in _iter_steps_from_parsed(w1) if str(s.get("uses") or "").endswith("run-agent")
    )
    worker_inputs = worker_step.get("with") or {}
    worker_env = worker_step.get("env") or {}
    for secret in ("LINEAR_API_KEY", "JIRA_EMAIL", "JIRA_API_TOKEN"):
        assert secret not in str(worker_inputs), (
            f"run-agent's `with:` must never reference {secret}"
        )
        assert secret not in str(worker_env), f"run-agent's `env:` must never reference {secret}"
    tracker_secrets = ("LINEAR_API_KEY", "JIRA_EMAIL", "JIRA_API_TOKEN")
    trusted_secret_steps = 0
    for step in _iter_steps_from_parsed(w1):
        env = step.get("env") or {}
        uses = str(step.get("uses") or "")
        if not any(secret in env for secret in tracker_secrets):
            continue
        assert not uses.startswith("actions/"), (
            f"Step {step.get('name')!r} wires a tracker credential into a third-party action"
        )
        assert not uses.endswith("run-agent"), (
            f"Step {step.get('name')!r} wires a tracker credential into run-agent"
        )
        assert uses == "", f"Step {step.get('name')!r} must be a `run:` step"
        trusted_secret_steps += 1
    assert trusted_secret_steps >= 3, "Expected tracker credentials on trusted rf-ci steps"
    # Positive assertions: every trusted tracker step carries the FULL
    # credential set — LINEAR_API_KEY and the JIRA_EMAIL/JIRA_API_TOKEN pair
    # together, expanded exactly from `secrets.*` (absorbed REC-64 direction;
    # exact parity rather than a loose count, so dropping one half of the
    # Jira pair or omitting the pair from any trusted step fails this test).
    full_credential_steps = 0
    for step in _iter_steps_from_parsed(w1):
        env = step.get("env") or {}
        has_linear = "LINEAR_API_KEY" in env
        has_jira_pair = "JIRA_EMAIL" in env and "JIRA_API_TOKEN" in env
        if not has_linear and not has_jira_pair:
            continue
        assert has_linear and has_jira_pair, (
            f"Step {step.get('name')!r} must wire LINEAR_API_KEY and the JIRA_EMAIL/JIRA_API_TOKEN pair together"
        )
        assert env["LINEAR_API_KEY"] == "${{ secrets.LINEAR_API_KEY }}"
        assert env["JIRA_EMAIL"] == "${{ secrets.JIRA_EMAIL }}"
        assert env["JIRA_API_TOKEN"] == "${{ secrets.JIRA_API_TOKEN }}"
        full_credential_steps += 1
    assert full_credential_steps >= 3, (
        "Expected >=3 trusted W1 steps wiring the full tracker credential set"
    )

    # 5b. Every step invoking rf-ci commands that hit the tracker/API must set
    #     a GitHub token: the adapters read GH_TOKEN/GITHUB_TOKEN from the
    #     environment and fail closed on an empty token (missed live on run
    #     46290329056, where the tracker-fetch step errored before preflight
    #     could even run). Offline commands (validate-config) are exempt.
    token_requiring = re.compile(
        r"\b(tracker-|preflight-issue|decide-pr-body|scan-protected-paths|hitl-notify)"
    )
    for step in _iter_steps_from_parsed(w1):
        run_cmd = str(step.get("run") or "").replace("\\\n", " ")
        if not any(
            "rf-ci" in line and token_requiring.search(line) for line in run_cmd.split("\n")
        ):
            continue
        env = step.get("env") or {}
        assert "GH_TOKEN" in env, (
            f"Step {step.get('name')!r} calls a token-requiring rf-ci command without GH_TOKEN in env"
        )

    # 6. Mirroring NEVER re-applies the ready-for-work label: the only
    #    ready-label mutation on the tracker issue is a removal.
    mirror = next(s for s in _iter_steps_from_parsed(w1) if s.get("id") == "mirror")
    mirror_run = str(mirror["run"])
    assert '--remove "$READY_LABEL"' in mirror_run
    assert '--add "$READY_LABEL"' not in mirror_run

    # 7. Deferred-work sentinel: the trusted post step enforces the first-line
    #    marker before posting, and the prompt instructs the sentinel write.
    sentinel = next(
        s
        for s in _iter_steps_from_parsed(w1)
        if "deferred-work marker from sentinel" in str(s.get("name") or "")
    )
    assert "<!--ai-deferred-workflows-->" in str(sentinel["run"])

    w1_prompt = (PROMPTS_DIR / "w1-implement.md").read_text(encoding="utf-8")
    assert "ai-deferred-workflows" in w1_prompt
    assert "RUNNER_TEMP" in w1_prompt
    # Tracker-aware issue reading: no `gh issue view` assumption.
    assert "gh issue view" not in w1_prompt
    assert "ISSUE_CONTENT" in w1_prompt


def test_poller_scheduled_intake_invariants() -> None:
    """PR 3b (REC-40) + REC-58 + REC-93: the scheduled tracker intake poller
    (`tracker-intake-poll.yml` -> `reusable-tracker-intake-poll.yml`) no-ops
    safely on an unconfigured-but-intentional setup (github backend, or missing
    credentials for the configured linear/jira backend), re-checks
    open/merged-PR idempotency before every dispatch, and dispatches W1 ONLY
    through a GitHub App token (GitHub suppresses `workflow_dispatch` created
    with `secrets.GITHUB_TOKEN`, which would silently break the whole poller)."""
    poll_caller_path = WORKFLOWS_DIR / "tracker-intake-poll.yml"
    poll_caller = _load_yaml_if_available(poll_caller_path)
    poll = _load_yaml_if_available(_resolve_workflow_logic(poll_caller_path))

    # 1. Scheduled + manual triggers (owned by the thin caller).
    on = poll_caller[True] if True in poll_caller else poll_caller["on"]
    #    The minutes avoid the quarter-hour peaks (REC-67), and the consumer
    #    template carries the same schedule.
    assert on["schedule"] == [{"cron": "7,22,37,52 * * * *"}]
    assert "workflow_dispatch" in on
    example = _load_yaml_if_available(EXAMPLES_CALLER_DIR / "full" / "tracker-intake-poll.yml")
    example_on = example[True] if True in example else example["on"]
    assert example_on["schedule"] == on["schedule"]

    # 2. Single shared slot per tick with cancel-in-progress (owned by the thin
    #    caller): overlapping scheduled runs would double-count the per-tick
    #    dispatch cap.
    caller_job = poll_caller["jobs"]["poll-and-dispatch"]
    job = poll["jobs"]["poll-and-dispatch"]
    concurrency = poll_caller.get("concurrency") or caller_job.get("concurrency") or {}
    assert str(concurrency["group"]) == "tracker-intake-poll"
    assert concurrency["cancel-in-progress"] is True

    # 3. No-op contract: backend == "github" (no poller dispatch:
    #    tracker_poller_max_dispatch = 0) or missing backend credentials is a
    #    SUCCESSFUL tick (exit 0) with a step-summary note — never a page.
    gate = next(s for s in _iter_steps_from_parsed(poll) if s.get("id") == "gate")
    gate_run = str(gate["run"])
    assert '= "github"' in gate_run
    assert '[ -z "$LINEAR_API_KEY" ]' in gate_run
    # The Jira credential check must avoid `-o` (shellcheck SC2166): each
    # secret is tested with its own bracket expression.
    assert '[ -z "$JIRA_EMAIL" ] || [ -z "$JIRA_API_TOKEN" ]' in gate_run
    assert "GITHUB_STEP_SUMMARY" in gate_run
    # Secrets referenced by the gate (and the rf-ci steps) go through `env:`
    # only — never inside `if:` expressions (secrets context is masked there).
    gate_env = gate.get("env") or {}
    assert gate_env.get("LINEAR_API_KEY") == "${{ secrets.LINEAR_API_KEY }}"
    assert gate_env.get("JIRA_EMAIL") == "${{ secrets.JIRA_EMAIL }}"
    assert gate_env.get("JIRA_API_TOKEN") == "${{ secrets.JIRA_API_TOKEN }}"
    # The tracker-reading `ready` step carries the backend credential set for
    # every supported backend: dropping a Jira secret there would silently
    # fail-closed `tracker-list-ready` on the jira backend, starving the
    # poller with green no-op ticks (positive assertion, not just
    # leak-scanning).
    ready = next(s for s in _iter_steps_from_parsed(poll) if s.get("id") == "ready")
    ready_env = ready.get("env") or {}
    assert ready_env.get("LINEAR_API_KEY") == "${{ secrets.LINEAR_API_KEY }}"
    assert ready_env.get("JIRA_EMAIL") == "${{ secrets.JIRA_EMAIL }}"
    assert ready_env.get("JIRA_API_TOKEN") == "${{ secrets.JIRA_API_TOKEN }}"
    # And no poller step may reference `secrets.*` inside an `if:` expression
    # (the secrets context is unavailable/masked there — REC-58 contract).
    for step in _iter_steps_from_parsed(poll):
        assert "secrets." not in str(step.get("if") or ""), (
            f"Step {step.get('name')!r} references secrets.* in an if: expression"
        )
    # Downstream steps are gated on the no-op decision, not on a hard exit.
    for step in _iter_steps_from_parsed(poll):
        if step.get("id") in (None, "cfg", "gate"):
            continue
        step_if = str(step.get("if") or "")
        assert "steps.gate.outputs.noop" in step_if or "steps.select.outputs" in step_if, (
            f"Step {step.get('name')!r} must be gated on the no-op decision"
        )

    # 4. Idempotency re-check before dispatch: skip issues that already have
    #    an open OR merged PR on <branch_prefix><ISSUE_ID> (W1 re-verifies
    #    in-job, but the poller must not re-dispatch every tick).
    select = next(s for s in _iter_steps_from_parsed(poll) if s.get("id") == "select")
    select_run = str(select["run"])
    assert "states:[OPEN]" in select_run and "states:[MERGED]" in select_run
    # Eligibility comes from tracker-list-ready (blocking labels / state types).
    assert 'get("eligible")' in select_run

    # 4b. The fail-closed identifier gate lives in the PYTHON block (not a
    #     line-oriented grep, which a multi-line value could bypass on its
    #     first line): canonical `TEAM-<N>`/numeric identifiers only, with
    #     fullmatch anchoring and control-character rejection for both the
    #     identifier and the branch.
    assert "fullmatch(identifier)" in select_run
    assert 're.compile(r"^(?:[1-9][0-9]*|[A-Z][A-Z0-9_-]*-[1-9][0-9]*)$")' in select_run
    assert "CONTROL_RE" in select_run

    # 4c. Cap enforcement, not just cap plumbing: the loop stops selecting at
    #     the configured per-tick cap.
    assert '-ge "${MAX_DISPATCH:-5}"' in select_run

    # 4d. A tick where every candidate is skipped still emits a step summary
    #     (the dispatch step is gated off and would write nothing).
    assert "No dispatchable candidates this tick" in select_run

    # 5. Per-tick cap is consumed from the backend-selected validate-config
    #    output (REC-57/REC-58), not hardcoded — `MAX_DISPATCH` keeps its
    #    env-var name and is re-sourced (bash `:-` already respects an
    #    explicit 0 from the github backend, which the no-op gate excludes).
    assert "tracker_poller_max_dispatch" in str(select.get("env") or {})
    assert "linear_poller_max_dispatch" not in str(select.get("env") or {})

    # 6. App-token-only dispatch: GITHUB_TOKEN dispatches are silently
    #    suppressed by GitHub.
    mint = next(
        s
        for s in _iter_steps_from_parsed(poll)
        if "create-github-app-token" in str(s.get("uses") or "")
    )
    mint_with = mint.get("with") or {}
    assert mint_with["client-id"] == "${{ vars.WORKER_APP_CLIENT_ID }}"
    assert mint_with["private-key"] == "${{ secrets.WORKER_APP_PRIVATE_KEY }}"
    assert mint_with["permission-actions"] == "write"

    def _dispatch_steps() -> list[dict[str, Any]]:
        """Steps that create a `workflow_dispatch` event (`gh workflow run` in
        shell or as a Python subprocess argv list)."""
        return [
            s
            for s in _iter_steps_from_parsed(poll)
            if "workflow run" in str(s.get("run") or "").replace('", "', " ")
        ]

    dispatch = next(iter(_dispatch_steps()))
    assert dispatch.get("env", {}).get("GH_TOKEN") == (
        "${{ steps.orchestration-token.outputs.token }}"
    )
    # The job's own read-scoped GITHUB_TOKEN never dispatches.
    for step in _dispatch_steps():
        assert step.get("env", {}).get("GH_TOKEN") != "${{ secrets.GITHUB_TOKEN }}"
    # 6b. Mint/dispatch gating must include the EXPLICIT no-op flag: numeric
    #     casting of a missing `count` output (null -> 0) happens to close the
    #     gate today, but that is an accident of GitHub's comparison rules —
    #     the documented no-op contract must be what holds it shut.
    for gated in (mint, dispatch):
        assert "steps.gate.outputs.noop != 'true'" in str(gated.get("if") or ""), (
            f"Step {gated.get('name')!r} must gate on the explicit no-op flag"
        )

    # 7. The poller dispatches W1 (issue-to-pr.yml) with the required input.
    assert dispatch.get("env", {}).get("WORKFLOW_FILE") == "issue-to-pr.yml"
    assert "issue_id=" in str(dispatch.get("run") or "")

    # 8. The job's own token stays read-scoped: `contents: read` plus
    #    `pull-requests: read` (required on private repos for the GraphQL
    #    open/merged-PR idempotency query — REC-87), and never `actions: write`
    #    at the job level (only the minted App token dispatches).
    job_perms = job.get("permissions") or {}
    assert job_perms.get("contents") == "read"
    assert job_perms.get("pull-requests") == "read", (
        "Poller job requires pull-requests: read so the GraphQL PR-idempotency "
        "query succeeds on private repos (REC-87)"
    )
    assert "actions: write" not in str(job_perms)

    # 9. Trusted checkouts (REC-34 + REC-93): the reusable poller checks out
    #    `_control_plane` pinned to `default_branch || github.ref_name`
    #    (`schedule` payloads carry no `event.repository`) and `_rf_ci` pinned to
    #    `inputs.control-plane-ref`, both with `persist-credentials: false`.
    checkouts = [
        s for s in _iter_steps_from_parsed(poll) if "actions/checkout" in str(s.get("uses") or "")
    ]
    assert len(checkouts) == 2, "Reusable poller must check out _control_plane and _rf_ci"
    by_path = {str((s.get("with") or {}).get("path") or ""): s.get("with") or {} for s in checkouts}
    assert set(by_path) == {"_control_plane", "_rf_ci"}
    assert by_path["_control_plane"].get("ref") == (
        "${{ github.event.repository.default_branch || github.ref_name }}"
    )
    assert by_path["_control_plane"].get("persist-credentials") is False
    assert by_path["_rf_ci"].get("repository") == "${{ inputs.control-plane-repository }}"
    assert by_path["_rf_ci"].get("ref") == "${{ inputs.control-plane-ref }}"
    assert by_path["_rf_ci"].get("persist-credentials") is False


_REC41_MIRROR_SITES: dict[str, list[tuple[str, str]]] = {
    # workflow file -> list of (unique run-block snippet identifying the step,
    # expected mirror outcome). Each entry is an escalation point that applies
    # needs-human on GitHub (W2 x3, W3 x6, W5 x4) or ai-approved (W4 x1).
    "pr-auto-review.yml": [
        ("W2 blocked (${REASON})", "needs-human"),
        ("Automated review produced no verdict for", "needs-human"),
        # REC-88: the explicit CONFLICTING escalation is a third needs-human
        # site in W2 (mirroring is pinned by the same invariants).
        ("conflicts with the base branch", "needs-human"),
    ],
    "address-feedback.yml": [
        ("W3 blocked (${REASON})", "needs-human"),
        ("The automated review loop reached its round limit", "needs-human"),
        ("Protected-path changes were detected on PR #${PR_NUMBER}", "needs-human"),
        ("re-review cannot be re-requested automatically", "needs-human"),
        ("Marked needs-human while W3 was addressing feedback", "needs-human"),
        ("W3 worker failed while addressing feedback", "needs-human"),
    ],
    "ci-review-gate.yml": [
        ("W5 blocked (${REASON})", "needs-human"),
        ("Automated CI remediation reached its limit", "needs-human"),
        (
            "Protected-path changes were detected on PR #${PR_NUMBER} during CI remediation",
            "needs-human",
        ),
        ("Automated CI remediation could not push a fix", "needs-human"),
    ],
    "pr-approved.yml": [
        ("Ready for human review and merge.", "approved"),
    ],
}


def test_outcome_mirroring_wiring_invariants() -> None:
    """PR 3c (REC-41) + REC-58: every escalation/approval site calls
    `tracker-mirror-outcome` unconditionally (the CLI no-ops on an empty
    linked issue or the github backend), carries only the tracker
    credentials a trusted rf-ci step needs (LINEAR_API_KEY plus the Jira
    JIRA_EMAIL/JIRA_API_TOKEN pair), and never wires those credentials into
    run-agent (`with:`/`env:`) or third-party actions. The preflight-pr
    guards also get the credentials so a tracker backend can verify
    linked-issue state."""
    tracker_secrets = ("LINEAR_API_KEY", "JIRA_EMAIL", "JIRA_API_TOKEN")
    for filename, sites in _REC41_MIRROR_SITES.items():
        logic_path = _resolve_workflow_logic(WORKFLOWS_DIR / filename)
        doc = _load_yaml_if_available(logic_path)
        steps = _iter_steps_from_parsed(doc)
        for snippet, outcome in sites:
            step = next(
                (s for s in steps if snippet in str(s.get("run") or "")),
                None,
            )
            assert step is not None, f"{filename}: no step matches snippet {snippet!r}"
            run_cmd = str(step["run"])
            assert f"--outcome {outcome}" in run_cmd, (
                f"{filename} step {step.get('name')!r}: expected --outcome {outcome}"
            )
            assert "tracker-mirror-outcome" in run_cmd
            assert '--issue "$LINKED_ISSUE_ID"' in run_cmd
            # Best-effort mirroring: a Linear outage must never block the
            # GitHub-side escalation or the step's own exit semantics, so the
            # (multi-line) mirror call is always `|| true`-suppressed.
            lines = run_cmd.splitlines()
            start = next(i for i, line in enumerate(lines) if "tracker-mirror-outcome" in line)
            window = lines[start : start + 6]
            assert any(line.rstrip().endswith("|| true") for line in window), (
                f"{filename} step {step.get('name')!r}: mirror call must be best-effort (|| true)"
            )
            env = step.get("env") or {}
            assert env.get("LINKED_ISSUE_ID") == "${{ steps.preflight.outputs.linked_issue_id }}", (
                f"{filename} step {step.get('name')!r}: LINKED_ISSUE_ID must come from preflight"
            )
            assert env.get("LINEAR_API_KEY") == "${{ secrets.LINEAR_API_KEY }}"
            # REC-58: the Jira pair rides the same mirroring step (positive
            # assertion, not just leak-scanning — a dropped secret here must
            # fail the structural test).
            assert env.get("JIRA_EMAIL") == "${{ secrets.JIRA_EMAIL }}"
            assert env.get("JIRA_API_TOKEN") == "${{ secrets.JIRA_API_TOKEN }}"

        # Credential scoping: every tracker secret may appear ONLY in `run:`
        # steps (trusted rf-ci invocations) — never in a third-party action,
        # and never in the run-agent composite's `with:`/`env:` either
        # (a Jira secret leaking from a step carrying no LINEAR_API_KEY
        # cannot slip past the independent per-secret loop).
        run_agent_steps = [s for s in steps if str(s.get("uses") or "").endswith("run-agent")]
        for step in steps:
            env = step.get("env") or {}
            for secret in tracker_secrets:
                if secret not in env:
                    continue
                uses = str(step.get("uses") or "")
                assert not uses.startswith("actions/"), (
                    f"{filename} step {step.get('name')!r} wires {secret} into a third-party action"
                )
                assert not uses.endswith("run-agent"), (
                    f"{filename} step {step.get('name')!r} wires {secret} into run-agent"
                )
                assert uses == "", f"{filename} step {step.get('name')!r} must be a run: step"
        for secret in tracker_secrets:
            for step in run_agent_steps:
                assert secret not in str(step.get("with") or {}), (
                    f"{filename}: run-agent `with:` must never reference {secret}"
                )
                assert secret not in str(step.get("env") or {}), (
                    f"{filename}: run-agent `env:` must never reference {secret}"
                )
        # Every preflight-pr step carries the tracker credentials (tracker
        # backends fail closed without them on the linked-issue guard).
        preflight_steps = [
            s for s in steps if re.search(r"\bpreflight-pr\b", str(s.get("run") or ""))
        ]
        assert preflight_steps, f"{filename}: expected at least one preflight-pr step"
        for step in preflight_steps:
            env = step.get("env") or {}
            for secret in tracker_secrets:
                assert secret in env, (
                    f"{filename} preflight step {step.get('name')!r} must wire {secret}"
                )

    # W4 never mirrors needs-human (its blocked path dismisses + exits 0).
    w4 = _load_yaml_if_available(_resolve_workflow_logic(WORKFLOWS_DIR / "pr-approved.yml"))
    for step in _iter_steps_from_parsed(w4):
        run_cmd = str(step.get("run") or "")
        if "tracker-mirror-outcome" in run_cmd:
            assert "--outcome approved" in run_cmd
            assert "--outcome needs-human" not in run_cmd


def test_watchdog_workflow_linear_sync_and_orphan_sweep_invariants() -> None:
    """PR 3c (REC-41) + REC-58: W6's scan step carries the tracker
    credentials (LINEAR_API_KEY plus the Jira JIRA_EMAIL/JIRA_API_TOKEN
    pair), and its step summary surfaces mirror targets/paths plus the
    orphan sweep report. REC-92 / 81c: W6 is a thin caller, so the invariants
    resolve through the reusable logic workflow."""
    logic = _resolve_workflow_logic(WORKFLOWS_DIR / "ai-review-watchdog.yml")
    doc = _load_yaml_if_available(logic)
    scan = next(
        s for s in _iter_steps_from_parsed(doc) if "watchdog-scan" in str(s.get("run") or "")
    )
    env = scan.get("env") or {}
    assert env.get("LINEAR_API_KEY") == "${{ secrets.LINEAR_API_KEY }}"
    assert env.get("JIRA_EMAIL") == "${{ secrets.JIRA_EMAIL }}"
    assert env.get("JIRA_API_TOKEN") == "${{ secrets.JIRA_API_TOKEN }}"
    # REC-92 / 81c: the scan step carries the full HITL notification set too —
    # a dropped secret silently disables mirroring/notification on that backend.
    for secret in (
        "SLACK_BOT_TOKEN",
        "SLACK_CHANNEL_ID",
        "TELEGRAM_BOT_TOKEN",
        "TELEGRAM_CHAT_ID",
        "HITL_WEBHOOK_URL",
    ):
        assert env.get(secret) == f"${{{{ secrets.{secret} }}}}", (
            f"watchdog scan step must wire {secret}"
        )
    assert "RF_CI_HITL_BACKEND" in env
    assert not str(scan.get("uses") or ""), "The scan must stay a trusted run: step"

    summary = str(scan["run"])
    # Mirroring visibility: would-be/live mirror targets and mirror failures.
    assert "linked_issue_id" in summary
    assert "tracker_mirror_error" in summary
    # Orphan sweep surfacing with the documented skip reason and actions.
    assert "orphan_sweep" in summary
    assert "skipped_reason" in summary
    assert "action" in summary
    assert "issue_id" in summary
    # Dry-run discipline is asserted in the report, not the summary: zero
    # tracker mutations are covered by unit tests; the summary only labels
    # actions as "Would ...".
    assert "Would" in summary


def test_reusable_workflow_contract_and_thin_caller_wiring() -> None:
    """REC-92 / 81c: each converted workflow is a thin caller whose sole job
    delegates to its reusable-*.yml, and that reusable workflow honors the
    cross-repo contract — trusted `_control_plane` + pinned `_rf_ci`
    checkouts, `setup-rf-ci` as the only install path, and caller-owned
    `concurrency:`."""
    for caller_name, reusable_name in CONVERTED_WORKFLOWS.items():
        caller_path = WORKFLOWS_DIR / caller_name
        reusable_path = WORKFLOWS_DIR / reusable_name
        caller = _load_yaml_if_available(caller_path)
        reusable = _load_yaml_if_available(reusable_path)

        # 1. Thin caller: exactly one job, delegating, with no inline steps.
        caller_jobs = caller["jobs"]
        assert len(caller_jobs) == 1, f"{caller_name} must have a single delegating job"
        (caller_job,) = caller_jobs.values()
        assert caller_job.get("uses") == f"./.github/workflows/{reusable_name}", (
            f"{caller_name} must call {reusable_name}"
        )
        assert "steps" not in caller_job, f"{caller_name} must stay thin (no inline steps)"

        # The caller pins the upstream revision it delegates to; the exact ref
        # value is per-workflow (`github.sha` for W6, the default branch for the
        # PR workflows) and asserted beside that workflow.
        caller_with = caller_job.get("with") or {}
        assert caller_with.get("control-plane-ref"), f"{caller_name} must pass control-plane-ref"

        # Explicit least-privilege secret forwarding — never `secrets: inherit`.
        assert caller_job.get("secrets") != "inherit"
        caller_secrets = caller_job.get("secrets")
        assert isinstance(caller_secrets, dict), f"{caller_name} must forward secrets explicitly"
        # The caller keeps both the triggers and the run-shaping knobs; the
        # reusable must not own `concurrency:` at workflow OR job level (a
        # duplicate group with cancel-in-progress would self-cancel).
        assert "permissions" in caller_job
        assert "concurrency" in caller or "concurrency" in caller_job
        assert "concurrency" not in reusable, (
            f"{reusable_name} must not own workflow-level concurrency: (the caller does)"
        )
        for rjob_id, rjob in (reusable.get("jobs") or {}).items():
            if isinstance(rjob, dict):
                assert "concurrency" not in rjob, (
                    f"{reusable_name} job {rjob_id!r} must not own concurrency: (the caller does)"
                )
        caller_text = caller_path.read_text(encoding="utf-8")
        assert "pip install" not in caller_text, f"{caller_name} must stay free of installs"
        assert ".agentic-ci.toml" not in caller_text, (
            f"{caller_name} must stay free of config references"
        )

        # 2. The caller resolves to its reusable logic target.
        assert _resolve_workflow_logic(caller_path) == reusable_path

        # 3. Reusable workflow declares workflow_call with a REQUIRED pinned ref
        #    and the documented repository default.
        on = reusable[True] if True in reusable else reusable["on"]
        wc = on["workflow_call"]
        assert wc["inputs"]["control-plane-ref"]["required"] is True, (
            f"{reusable_name}: control-plane-ref must be required (fail-closed pin)"
        )
        assert wc["inputs"]["control-plane-repository"]["default"] == (
            "RecursionFoundry/recursion-foundry-ci"
        ), f"{reusable_name}: unexpected control-plane-repository default"
        # Every secret the reusable declares is forwarded by the caller with a
        # matching `${{ secrets.<NAME> }}` binding (catches dropped secrets and
        # copy-paste swaps).
        declared_secrets = set((wc.get("secrets") or {}).keys())
        assert set(caller_secrets.keys()) == declared_secrets, (
            f"{caller_name} secret forwarding must match {reusable_name} declarations: "
            f"{sorted(set(caller_secrets.keys()) ^ declared_secrets)}"
        )
        for secret_name in sorted(declared_secrets):
            assert caller_secrets[secret_name] == f"${{{{ secrets.{secret_name} }}}}", (
                f"{caller_name} must forward {secret_name} from secrets.{secret_name}, "
                f"got {caller_secrets[secret_name]!r}"
            )

        # 4. Trusted control-plane + pinned rf-ci checkouts, both
        #    persist-credentials: false. Inspect ALL checkout steps per path
        #    (list-per-path, not dict overwrite) so post-agent tamper-sweep
        #    re-checkouts are verified under the exact same contract.
        steps = _iter_steps_from_parsed(reusable)
        checkouts_by_path: dict[str, list[dict[str, Any]]] = {}
        for s in steps:
            if str(s.get("uses") or "").startswith("actions/checkout@"):
                checkout_path = str((s.get("with") or {}).get("path") or "")
                checkouts_by_path.setdefault(checkout_path, []).append(s)
        assert "_control_plane" in checkouts_by_path, (
            f"{reusable_name} must check out _control_plane"
        )
        assert "_rf_ci" in checkouts_by_path, f"{reusable_name} must check out _rf_ci"
        for cp_step in checkouts_by_path["_control_plane"]:
            control_plane_with = cp_step["with"]
            # Trusted default-branch pin; the exact expression is per-workflow (a
            # `schedule`-only caller needs a `|| github.ref_name` fallback) and is
            # asserted beside that workflow.
            assert "github.event.repository.default_branch" in str(control_plane_with["ref"]), (
                f"{reusable_name} step {cp_step.get('name')!r}: _control_plane must pin default_branch"
            )
            assert control_plane_with["persist-credentials"] is False, (
                f"{reusable_name} step {cp_step.get('name')!r}: missing persist-credentials: false"
            )
        for rf_step in checkouts_by_path["_rf_ci"]:
            rf_ci_with = rf_step["with"]
            assert rf_ci_with["repository"] == "${{ inputs.control-plane-repository }}", (
                f"{reusable_name} step {rf_step.get('name')!r}: _rf_ci repository mismatch"
            )
            assert rf_ci_with["ref"] == "${{ inputs.control-plane-ref }}", (
                f"{reusable_name} step {rf_step.get('name')!r}: _rf_ci ref mismatch"
            )
            assert rf_ci_with["persist-credentials"] is False, (
                f"{reusable_name} step {rf_step.get('name')!r}: missing persist-credentials: false"
            )
            assert rf_ci_with["token"] == "${{ secrets.CONTROL_PLANE_TOKEN || github.token }}", (
                f"{reusable_name} step {rf_step.get('name')!r}: _rf_ci token mismatch"
            )

        # 5. `setup-rf-ci` is the only rf-ci install path: no inline pip
        #    install, and every setup-rf-ci step sources from _rf_ci (allows
        #    multi-install workflows such as W5's post-agent tamper-sweep
        #    reinstall with force-reinstall: true).
        reusable_text = reusable_path.read_text(encoding="utf-8")
        assert "pip install" not in reusable_text, (
            f"{reusable_name} must install rf-ci only via setup-rf-ci"
        )
        setup_steps = [
            s for s in steps if str(s.get("uses") or "") == "./_rf_ci/.github/actions/setup-rf-ci"
        ]
        assert setup_steps, f"{reusable_name} must install rf-ci via setup-rf-ci"
        for setup_step in setup_steps:
            assert (setup_step.get("with") or {}).get("source-dir") == "_rf_ci", (
                f"{reusable_name}: every setup-rf-ci step must set source-dir: _rf_ci"
            )

        # 6. Job-level env: workflow-level env does not cross the caller/callee
        #    boundary, so the trusted config switch and repo are declared on the
        #    reusable job (per-workflow extras like W6's DRY_RUN are asserted
        #    beside the workflow that needs them).
        job_env = _rf_ci_job(reusable).get("env") or {}
        assert job_env.get("RF_CI_CONFIG") == (
            "${{ format('_control_plane/{0}', vars.RF_CI_CONFIG_PATH || '.agentic-ci.toml') }}"
        ), f"{reusable_name}: RF_CI_CONFIG must route through the switch under _control_plane"
        assert job_env.get("GH_REPO") == "${{ github.repository }}"


def test_w6_watchdog_conversion_invariants() -> None:
    """REC-92 / 81c-1: W6-specific caller→reusable expectations — the exact
    trigger set, the pinned `control-plane-ref`/`dry_run` mapping, W6's original
    five-scope permissions on both sides, the job-level dry-run gate, the
    reusable `dry_run` default, and the dry-run-never-pages guarantee (including
    the notify step's paging credentials)."""
    caller_path = WORKFLOWS_DIR / "ai-review-watchdog.yml"
    reusable_path = WORKFLOWS_DIR / CONVERTED_WORKFLOWS["ai-review-watchdog.yml"]
    caller = _load_yaml_if_available(caller_path)
    reusable = _load_yaml_if_available(reusable_path)
    (caller_job,) = caller["jobs"].values()
    reusable_job = _rf_ci_job(reusable)
    steps = _iter_steps_from_parsed(reusable)
    # W6 is schedule-triggered, so its `_control_plane` ref needs the explicit
    # `|| github.ref_name` fallback (a `schedule` payload has no event.repository).
    control_plane_ref = next(
        str((s.get("with") or {}).get("ref"))
        for s in steps
        if (s.get("with") or {}).get("path") == "_control_plane"
    )
    assert control_plane_ref == "${{ github.event.repository.default_branch || github.ref_name }}"

    # Triggers + manual defaults are unchanged by the conversion.
    caller_on = caller[True] if True in caller else caller["on"]
    assert set(caller_on) == {"schedule", "workflow_dispatch"}, sorted(caller_on)
    assert any(str(entry.get("cron")) == "*/30 * * * *" for entry in caller_on["schedule"])
    dry_run_input = caller_on["workflow_dispatch"]["inputs"]["dry_run"]
    assert str(dry_run_input["type"]) == "boolean"
    assert dry_run_input["default"] is True

    # The caller→reusable `with:` mapping is the safety-critical boundary: a
    # missing dry_run would make a manual dispatch run LIVE.
    caller_with = caller_job.get("with") or {}
    assert caller_with.get("control-plane-ref") == "${{ github.sha }}"
    assert caller_with.get("dry_run") == (
        "${{ github.event_name == 'workflow_dispatch' && inputs.dry_run }}"
    )

    # W6's original five-scope permissions, pinned on BOTH sides: the reusable
    # must not gain scopes (privilege creep) and the caller cap must grant each.
    expected_perms = {
        "contents": "read",
        "issues": "write",
        "pull-requests": "read",
        "actions": "read",
        "checks": "read",
    }
    assert reusable_job.get("permissions") == expected_perms
    assert caller_job.get("permissions") == expected_perms

    # schedule -> live; manual dispatch -> the typed dry_run input; a third-party
    # caller that omits dry_run runs live (default false).
    assert (reusable_job.get("env") or {}).get("DRY_RUN") == (
        "${{ inputs.dry_run && 'true' || 'false' }}"
    )
    wc = (reusable[True] if True in reusable else reusable["on"])["workflow_call"]
    assert wc["inputs"]["dry_run"]["default"] is False

    # A dry-run scan must never page: the failure notification stays gated on a
    # non-dry-run run and carries the full HITL backend set (the paging path).
    notify = next((s for s in steps if "hitl-notify" in str(s.get("run") or "")), None)
    assert notify is not None, "W6 must notify on scan failure"
    notify_if = str(notify.get("if") or "")
    assert "failure()" in notify_if and "env.DRY_RUN != 'true'" in notify_if, (
        "dry-run scans must never send HITL notifications"
    )
    notify_env = notify.get("env") or {}
    for secret in (
        "SLACK_BOT_TOKEN",
        "SLACK_CHANNEL_ID",
        "TELEGRAM_BOT_TOKEN",
        "TELEGRAM_CHAT_ID",
        "HITL_WEBHOOK_URL",
    ):
        assert notify_env.get(secret) == f"${{{{ secrets.{secret} }}}}", (
            f"watchdog notify step must wire {secret} (the HITL paging path)"
        )
    assert "RF_CI_HITL_BACKEND" in notify_env


def test_w2_pr_auto_review_conversion_invariants() -> None:
    """REC-92 / 81c-2: W2-specific caller→reusable expectations — 6-scope
    permissions parity, default-branch `control-plane-ref`, job-level
    `PYTHONNOUSERSITE: "1"`, required `REVIEWER_APP_PRIVATE_KEY` + optional
    `WORKER_APP_PRIVATE_KEY`, both reviewer `run-agent` calls requesting
    `permission-pull-requests: write`, and 2 post-agent tamper sweeps
    (primary + Tier-1 retry) that each scrub and re-checkout both
    `_control_plane` and `_rf_ci` and reinstall via `setup-rf-ci` with
    `force-reinstall: 'true'`."""
    caller_path = WORKFLOWS_DIR / "pr-auto-review.yml"
    reusable_path = WORKFLOWS_DIR / CONVERTED_WORKFLOWS["pr-auto-review.yml"]
    caller = _load_yaml_if_available(caller_path)
    reusable = _load_yaml_if_available(reusable_path)
    (caller_job,) = caller["jobs"].values()
    reusable_job = _rf_ci_job(reusable)
    steps = _iter_steps_from_parsed(reusable)

    # Caller pins control-plane-ref to default branch.
    caller_with = caller_job.get("with") or {}
    assert caller_with.get("control-plane-ref") == "${{ github.event.repository.default_branch }}"

    # 6-scope permissions parity on both sides.
    expected_perms = {
        "contents": "read",
        "pull-requests": "write",
        "issues": "write",
        "actions": "read",
        "checks": "read",
        "statuses": "read",
    }
    assert reusable_job.get("permissions") == expected_perms
    assert caller_job.get("permissions") == expected_perms

    # Job-level PYTHONNOUSERSITE protects post-agent steps from user-site shadowing.
    assert (reusable_job.get("env") or {}).get("PYTHONNOUSERSITE") == "1"

    # Secret requirements: REVIEWER_APP_PRIVATE_KEY required; WORKER_APP_PRIVATE_KEY
    # optional so standalone review-only callers do not need a Worker App.
    wc = (reusable[True] if True in reusable else reusable["on"])["workflow_call"]
    wc_secrets = wc.get("secrets") or {}
    assert wc_secrets["REVIEWER_APP_PRIVATE_KEY"]["required"] is True
    assert wc_secrets["WORKER_APP_PRIVATE_KEY"]["required"] is False
    for name, spec in wc_secrets.items():
        if name != "REVIEWER_APP_PRIVATE_KEY":
            assert spec["required"] is False, f"W2 secret {name} must be optional"

    # Both reviewer run-agent invocations (primary + Tier-1 retry).
    run_agent_steps = [
        s for s in steps if str(s.get("uses") or "") == "./_rf_ci/.github/actions/run-agent"
    ]
    assert len(run_agent_steps) == 2, "W2 must have 2 reviewer run-agent steps (primary + retry)"
    for step in run_agent_steps:
        with_cfg = step.get("with") or {}
        assert with_cfg.get("control-plane-dir") == "_control_plane"
        assert with_cfg.get("permission-pull-requests") == "write"

    # Tamper-sweep structure: W2 x2 (primary + Tier-1 retry).
    sweep_resets = [s for s in steps if "tamper sweep" in str(s.get("name"))]
    assert len(sweep_resets) == 2, "W2 must run 2 tamper sweeps scrubbing _control_plane and _rf_ci"
    for reset in sweep_resets:
        run_cmd = str(reset["run"])
        assert 'rm -rf "$HOME/.gitconfig"' in run_cmd
        assert 'rm -rf "$HOME/.config/git"' in run_cmd

    # The retry gets a new checkout: git would run what the first agent wrote to .git/config.
    first, again = (s for s in steps if (s.get("with") or {}).get("path") == "_pr_worktree")
    assert (first["uses"], first["with"]) == (again["uses"], again["with"])
    assert steps.index(again) == steps.index(run_agent_steps[1]) - 1
    assert again["if"] == run_agent_steps[1]["if"]

    cp_checkouts = [
        s
        for s in steps
        if str(s.get("uses") or "").startswith("actions/checkout@")
        and (s.get("with") or {}).get("path") == "_control_plane"
    ]
    rf_checkouts = [
        s
        for s in steps
        if str(s.get("uses") or "").startswith("actions/checkout@")
        and (s.get("with") or {}).get("path") == "_rf_ci"
    ]
    assert len(cp_checkouts) == 3, "W2 must have 1 initial + 2 sweep _control_plane checkouts"
    assert len(rf_checkouts) == 3, "W2 must have 1 initial + 2 sweep _rf_ci checkouts"

    setup_steps = [
        s for s in steps if str(s.get("uses") or "") == "./_rf_ci/.github/actions/setup-rf-ci"
    ]
    assert len(setup_steps) == 3, "W2 must have 1 initial + 2 sweep setup-rf-ci steps"
    assert (setup_steps[0].get("with") or {}).get("python-version") == "3.11"
    for reinstall in setup_steps[1:]:
        with_cfg = reinstall.get("with") or {}
        assert with_cfg.get("source-dir") == "_rf_ci"
        assert with_cfg.get("force-reinstall") == "true"
        assert "python-version" not in with_cfg, (
            "W2 tamper-sweep reinstall must omit python-version"
        )


def test_w5_ci_review_gate_conversion_invariants() -> None:
    """REC-92 / 81c-2: W5-specific caller→reusable expectations — `workflow_run`
    trigger + zizmor ignore on caller, 6-scope permissions parity, default-branch
    `control-plane-ref`, job-level `PYTHONNOUSERSITE: "1"`, required
    `WORKER_APP_PRIVATE_KEY`, worker `run-agent` with `permission-actions: read`,
    and 1 post-agent tamper sweep (before `safety-net`) that scrubs and
    re-checks out both `_control_plane` and `_rf_ci` and reinstalls via
    `setup-rf-ci` with `force-reinstall: 'true'`."""
    caller_path = WORKFLOWS_DIR / "ci-review-gate.yml"
    reusable_path = WORKFLOWS_DIR / CONVERTED_WORKFLOWS["ci-review-gate.yml"]
    caller = _load_yaml_if_available(caller_path)
    reusable = _load_yaml_if_available(reusable_path)
    (caller_job,) = caller["jobs"].values()
    reusable_job = _rf_ci_job(reusable)
    steps = _iter_steps_from_parsed(reusable)

    # Trigger + zizmor annotation + concurrency stay on the thin caller.
    caller_on = caller[True] if True in caller else caller["on"]
    assert set(caller_on) == {"workflow_run", "pull_request"}, sorted(caller_on)
    assert caller_on["pull_request"] == {"types": ["ready_for_review"]}
    assert caller_on["workflow_run"] == {"workflows": ["CI"], "types": ["completed"]}
    assert "# zizmor: ignore[dangerous-triggers]" in caller_path.read_text(encoding="utf-8")
    assert caller_job["concurrency"] == {
        "group": "ci-review-gate-${{ github.event.workflow_run.head_branch"
        " || github.event.pull_request.head.ref }}",
        "cancel-in-progress": False,
    }

    # Caller pins control-plane-ref to default branch.
    caller_with = caller_job.get("with") or {}
    assert caller_with.get("control-plane-ref") == "${{ github.event.repository.default_branch }}"

    # 6-scope permissions parity on both sides.
    expected_perms = {
        "contents": "read",
        "pull-requests": "write",
        "issues": "write",
        "actions": "read",
        "checks": "read",
        "statuses": "read",
    }
    assert reusable_job.get("permissions") == expected_perms
    assert caller_job.get("permissions") == expected_perms

    # Job-level PYTHONNOUSERSITE protects post-agent steps from user-site shadowing.
    assert (reusable_job.get("env") or {}).get("PYTHONNOUSERSITE") == "1"

    # Secret requirements: WORKER_APP_PRIVATE_KEY required; all others optional.
    wc = (reusable[True] if True in reusable else reusable["on"])["workflow_call"]
    wc_secrets = wc.get("secrets") or {}
    assert wc_secrets["WORKER_APP_PRIVATE_KEY"]["required"] is True
    for name, spec in wc_secrets.items():
        if name != "WORKER_APP_PRIVATE_KEY":
            assert spec["required"] is False, f"W5 secret {name} must be optional"

    # Worker run-agent invocation keeps permission-actions: read.
    run_agent_steps = [
        s for s in steps if str(s.get("uses") or "") == "./_rf_ci/.github/actions/run-agent"
    ]
    assert len(run_agent_steps) == 1, "W5 must have 1 worker run-agent step"
    worker_with = run_agent_steps[0].get("with") or {}
    assert worker_with.get("control-plane-dir") == "_control_plane"
    assert worker_with.get("permission-actions") == "read"

    # Tamper-sweep structure: W5 x1 (after worker, before safety-net).
    sweep_resets = [s for s in steps if "tamper sweep" in str(s.get("name"))]
    assert len(sweep_resets) == 1, "W5 must run 1 tamper sweep scrubbing _control_plane and _rf_ci"
    reset_run = str(sweep_resets[0]["run"])
    assert 'rm -rf "$HOME/.gitconfig"' in reset_run
    assert 'rm -rf "$HOME/.config/git"' in reset_run

    cp_checkouts = [
        s
        for s in steps
        if str(s.get("uses") or "").startswith("actions/checkout@")
        and (s.get("with") or {}).get("path") == "_control_plane"
    ]
    rf_checkouts = [
        s
        for s in steps
        if str(s.get("uses") or "").startswith("actions/checkout@")
        and (s.get("with") or {}).get("path") == "_rf_ci"
    ]
    assert len(cp_checkouts) == 2, "W5 must have 1 initial + 1 sweep _control_plane checkout"
    assert len(rf_checkouts) == 2, "W5 must have 1 initial + 1 sweep _rf_ci checkout"

    setup_steps = [
        s for s in steps if str(s.get("uses") or "") == "./_rf_ci/.github/actions/setup-rf-ci"
    ]
    assert len(setup_steps) == 2, "W5 must have 1 initial + 1 sweep setup-rf-ci step"
    assert (setup_steps[0].get("with") or {}).get("python-version") == "3.11"
    reinstall = setup_steps[1]
    reinstall_with = reinstall.get("with") or {}
    assert reinstall_with.get("source-dir") == "_rf_ci"
    assert reinstall_with.get("force-reinstall") == "true"
    assert "python-version" not in reinstall_with, (
        "W5 tamper-sweep reinstall must omit python-version"
    )
    worker_idx = steps.index(run_agent_steps[0])
    reinstall_idx = steps.index(reinstall)
    safety_net_idx = next(i for i, s in enumerate(steps) if s.get("id") == "safety-net")
    assert worker_idx < reinstall_idx < safety_net_idx, (
        "W5 tamper-sweep reinstall must run after worker and before safety-net"
    )


def test_w3_address_feedback_conversion_invariants() -> None:
    """REC-92 / 81c-3: W3-specific caller→reusable expectations —
    `pull_request_review: [submitted]` trigger + `cancel-in-progress: false`
    concurrency on caller, 6-scope permissions parity, default-branch
    `control-plane-ref`, job-level `PYTHONNOUSERSITE: "1"`, required
    `WORKER_APP_PRIVATE_KEY` + optional HITL/tracker/Tailscale/LLM/Langfuse
    secrets, worker `run-agent` with `_pr_worktree` + HITL forwarding, and 1
    post-agent tamper sweep (before `safety-net`) that scrubs and re-checks out
    both `_control_plane` and `_rf_ci` and reinstalls via `setup-rf-ci` with
    `force-reinstall: 'true'`."""
    caller_path = WORKFLOWS_DIR / "address-feedback.yml"
    reusable_path = WORKFLOWS_DIR / CONVERTED_WORKFLOWS["address-feedback.yml"]
    caller = _load_yaml_if_available(caller_path)
    reusable = _load_yaml_if_available(reusable_path)
    (caller_job,) = caller["jobs"].values()
    reusable_job = _rf_ci_job(reusable)
    steps = _iter_steps_from_parsed(reusable)

    # Trigger + concurrency (`cancel-in-progress: false`) stay on the thin caller.
    caller_on = caller[True] if True in caller else caller["on"]
    assert set(caller_on) == {"pull_request_review"}, sorted(caller_on)
    assert caller_on["pull_request_review"] == {"types": ["submitted"]}
    assert caller_job["concurrency"] == {
        "group": "address-feedback-${{ github.event.pull_request.number }}",
        "cancel-in-progress": False,
    }

    # Caller pins control-plane-ref to default branch.
    caller_with = caller_job.get("with") or {}
    assert caller_with.get("control-plane-ref") == "${{ github.event.repository.default_branch }}"

    # 6-scope permissions parity on both sides.
    expected_perms = {
        "contents": "read",
        "pull-requests": "write",
        "issues": "write",
        "actions": "read",
        "checks": "read",
        "statuses": "read",
    }
    assert reusable_job.get("permissions") == expected_perms
    assert caller_job.get("permissions") == expected_perms

    # Job-level PYTHONNOUSERSITE protects post-agent steps from user-site shadowing.
    assert (reusable_job.get("env") or {}).get("PYTHONNOUSERSITE") == "1"

    # Secret requirements: WORKER_APP_PRIVATE_KEY required; all others optional.
    wc = (reusable[True] if True in reusable else reusable["on"])["workflow_call"]
    wc_secrets = wc.get("secrets") or {}
    assert wc_secrets["WORKER_APP_PRIVATE_KEY"]["required"] is True
    for name, spec in wc_secrets.items():
        if name != "WORKER_APP_PRIVATE_KEY":
            assert spec["required"] is False, f"W3 secret {name} must be optional"

    # Reviewer-identity gate stays in the reusable workflow.
    reviewer_gate = next(
        (s for s in steps if s.get("id") == "reviewer-gate"),
        None,
    )
    assert reviewer_gate is not None, "W3 must keep reviewer-identity gate"

    # Worker run-agent invocation keeps _pr_worktree + HITL forwarding.
    run_agent_steps = [
        s for s in steps if str(s.get("uses") or "") == "./_rf_ci/.github/actions/run-agent"
    ]
    assert len(run_agent_steps) == 1, "W3 must have 1 worker run-agent step"
    worker_with = run_agent_steps[0].get("with") or {}
    assert worker_with.get("control-plane-dir") == "_control_plane"
    assert worker_with.get("working-directory") == "_pr_worktree"
    assert worker_with.get("hitl-backend") == "${{ vars.HITL_BACKEND || '' }}"
    assert worker_with.get("slack-bot-token") == "${{ secrets.SLACK_BOT_TOKEN }}"
    assert worker_with.get("slack-channel-id") == "${{ secrets.SLACK_CHANNEL_ID }}"
    assert worker_with.get("telegram-bot-token") == "${{ secrets.TELEGRAM_BOT_TOKEN }}"
    assert worker_with.get("telegram-chat-id") == "${{ secrets.TELEGRAM_CHAT_ID }}"
    assert worker_with.get("hitl-webhook-url") == "${{ secrets.HITL_WEBHOOK_URL }}"

    # Tamper-sweep structure: W3 x1 (after worker, before safety-net).
    sweep_resets = [s for s in steps if "tamper sweep" in str(s.get("name"))]
    assert len(sweep_resets) == 1, "W3 must run 1 tamper sweep scrubbing _control_plane and _rf_ci"
    reset_run = str(sweep_resets[0]["run"])
    assert 'rm -rf "$HOME/.gitconfig"' in reset_run
    assert 'rm -rf "$HOME/.config/git"' in reset_run

    cp_checkouts = [
        s
        for s in steps
        if str(s.get("uses") or "").startswith("actions/checkout@")
        and (s.get("with") or {}).get("path") == "_control_plane"
    ]
    rf_checkouts = [
        s
        for s in steps
        if str(s.get("uses") or "").startswith("actions/checkout@")
        and (s.get("with") or {}).get("path") == "_rf_ci"
    ]
    assert len(cp_checkouts) == 2, "W3 must have 1 initial + 1 sweep _control_plane checkout"
    assert len(rf_checkouts) == 2, "W3 must have 1 initial + 1 sweep _rf_ci checkout"

    setup_steps = [
        s for s in steps if str(s.get("uses") or "") == "./_rf_ci/.github/actions/setup-rf-ci"
    ]
    assert len(setup_steps) == 2, "W3 must have 1 initial + 1 sweep setup-rf-ci step"
    assert (setup_steps[0].get("with") or {}).get("python-version") == "3.11"
    reinstall = setup_steps[1]
    reinstall_with = reinstall.get("with") or {}
    assert reinstall_with.get("source-dir") == "_rf_ci"
    assert reinstall_with.get("force-reinstall") == "true"
    assert "python-version" not in reinstall_with, (
        "W3 tamper-sweep reinstall must omit python-version"
    )
    worker_idx = steps.index(run_agent_steps[0])
    reinstall_idx = steps.index(reinstall)
    safety_net_idx = next(i for i, s in enumerate(steps) if s.get("id") == "safety-net")
    assert worker_idx < reinstall_idx < safety_net_idx, (
        "W3 tamper-sweep reinstall must run after worker and before safety-net"
    )


def test_w2_accepts_only_verdicts_from_its_own_run() -> None:
    """REC-111: the baseline is read before the agent starts, and both decisions use it."""
    steps = _iter_steps_from_parsed(
        _load_yaml_if_available(WORKFLOWS_DIR / "reusable-pr-auto-review.yml")
    )
    ids = [s.get("id") for s in steps]
    baseline = steps[ids.index("baseline")]
    assert ids.index("wait-ci") < ids.index("baseline") < ids.index("reviewer")
    assert baseline["if"] == steps[ids.index("reviewer")]["if"]
    assert "continue-on-error" not in baseline and "|| true" not in baseline["run"]
    assert '--github-output "$GITHUB_OUTPUT"' in baseline["run"]
    assert "review-state" in baseline["run"]
    # An engine without the field would make every good review look dead.
    assert "grep -q '^latest_verdict_id=' \"$GITHUB_OUTPUT\"" in baseline["run"]
    # Re-adding a label that is already on creates no event for W6 to see.
    (consume,) = [s for s in steps if s.get("name") == "Consume trigger label"]
    assert 'outputs.label_review_pending }}" --method DELETE' in consume["run"]
    deciders = [s for s in steps if "decide-no-verdict" in str(s.get("run") or "")]
    assert len(deciders) == 2
    for step in deciders:
        assert (
            step["env"]["BASELINE_REVIEW_ID"] == "${{ steps.baseline.outputs.latest_verdict_id }}"
        )
        assert '--after-review-id "$BASELINE_REVIEW_ID"' in step["run"]
    # Only a real verdict may skip the ai-review-pending cleanup.
    tier2 = deciders[1]["run"]
    assert 'if [ "$REASON" = "verdict_present" ]; then' in tier2
    assert '"$ACTION" = "none"' not in tier2 and "\n  none)\n" in tier2


def test_w4_never_leaves_review_pending_behind_a_dismissed_approval() -> None:
    """REC-111: the leftover label would make the PR look like it is under review."""
    steps = _iter_steps_from_parsed(
        _load_yaml_if_available(WORKFLOWS_DIR / "reusable-pr-approved.yml")
    )
    dismissing = [s for s in steps if "/dismissals" in str(s.get("run") or "")]
    assert len(dismissing) == 4
    for step in dismissing:
        assert (
            'labels/${{ steps.cfg.outputs.label_review_pending }}" --method DELETE' in step["run"]
        ), step["name"]


def test_w4_pr_approved_conversion_invariants() -> None:
    """REC-92 / 81c-3: W4-specific caller→reusable expectations —
    `pull_request_review: [submitted]` trigger + `cancel-in-progress: true`
    concurrency on caller, 5-scope permissions parity (no `statuses: read`),
    default-branch `control-plane-ref`, `REVIEWER_APP_PRIVATE_KEY` required and
    `WORKER_APP_PRIVATE_KEY` optional (REC-110), no HITL/Tailscale/
    LLM/Langfuse secrets, no `run-agent`, and no `_pr_worktree`."""
    caller_path = WORKFLOWS_DIR / "pr-approved.yml"
    reusable_path = WORKFLOWS_DIR / CONVERTED_WORKFLOWS["pr-approved.yml"]
    caller = _load_yaml_if_available(caller_path)
    reusable = _load_yaml_if_available(reusable_path)
    (caller_job,) = caller["jobs"].values()
    reusable_job = _rf_ci_job(reusable)
    steps = _iter_steps_from_parsed(reusable)

    # Trigger + concurrency (`cancel-in-progress: true`) stay on the thin caller.
    caller_on = caller[True] if True in caller else caller["on"]
    assert set(caller_on) == {"pull_request_review"}, sorted(caller_on)
    assert caller_on["pull_request_review"] == {"types": ["submitted"]}
    assert caller_job["concurrency"] == {
        # Per reviewer, so a human approval never cancels the bot approval's check.
        "group": "pr-approved-${{ github.event.pull_request.number }}"
        "-${{ github.event.review.user.login }}",
        "cancel-in-progress": True,
    }

    # Caller pins control-plane-ref to default branch.
    caller_with = caller_job.get("with") or {}
    assert caller_with.get("control-plane-ref") == "${{ github.event.repository.default_branch }}"

    # 5-scope permissions parity on both sides (no `statuses: read`).
    expected_perms = {
        "contents": "read",
        "pull-requests": "write",
        "issues": "write",
        "actions": "read",
        "checks": "read",
    }
    assert reusable_job.get("permissions") == expected_perms
    assert caller_job.get("permissions") == expected_perms

    # Secret requirements: Reviewer App key required; Worker App key, tracker and
    # CONTROL_PLANE_TOKEN optional; no HITL/Tailscale/LLM/Langfuse secrets.
    wc = (reusable[True] if True in reusable else reusable["on"])["workflow_call"]
    wc_secrets = wc.get("secrets") or {}
    expected_secrets = {
        "REVIEWER_APP_PRIVATE_KEY": True,
        "WORKER_APP_PRIVATE_KEY": False,
        "LINEAR_API_KEY": False,
        "JIRA_EMAIL": False,
        "JIRA_API_TOKEN": False,
        "CONTROL_PLANE_TOKEN": False,
    }
    assert {name: spec["required"] for name, spec in wc_secrets.items()} == expected_secrets

    # No run-agent, no _pr_worktree checkout, exactly 1 setup-rf-ci step.
    assert not any(str(s.get("uses") or "").endswith("run-agent") for s in steps), (
        "W4 must not invoke run-agent"
    )
    assert not any(
        (s.get("with") or {}).get("path") == "_pr_worktree"
        for s in steps
        if str(s.get("uses") or "").startswith("actions/checkout@")
    ), "W4 must not check out _pr_worktree"
    setup_steps = [
        s for s in steps if str(s.get("uses") or "") == "./_rf_ci/.github/actions/setup-rf-ci"
    ]
    assert len(setup_steps) == 1, "W4 must have exactly 1 setup-rf-ci step"
    assert (setup_steps[0].get("with") or {}).get("python-version") == "3.11"


def test_w1_issue_to_pr_conversion_invariants() -> None:
    """REC-93 / 81d: W1-specific caller→reusable expectations — 3 triggers +
    `cancel-in-progress: true` concurrency on caller, 3-scope permissions
    parity, default-branch `control-plane-ref` + `issue_id` forwarding,
    job-level `PYTHONNOUSERSITE: "1"`, required `WORKER_APP_PRIVATE_KEY` +
    13 optional secrets, single worker `run-agent` call with `_control_plane`
    and `_worktree`, and 1 post-agent tamper sweep that scrubs and re-checks
    out both `_control_plane` and `_rf_ci` and reinstalls via `setup-rf-ci`
    with `force-reinstall: 'true'`."""
    caller_path = WORKFLOWS_DIR / "issue-to-pr.yml"
    reusable_path = WORKFLOWS_DIR / CONVERTED_WORKFLOWS["issue-to-pr.yml"]
    caller = _load_yaml_if_available(caller_path)
    reusable = _load_yaml_if_available(reusable_path)
    (caller_job,) = caller["jobs"].values()
    reusable_job = _rf_ci_job(reusable)
    steps = _iter_steps_from_parsed(reusable)

    # Caller pins control-plane-ref to default branch and forwards issue_id.
    caller_with = caller_job.get("with") or {}
    assert caller_with.get("control-plane-ref") == "${{ github.event.repository.default_branch }}"
    assert caller_with.get("issue_id") == "${{ inputs.issue_id || '' }}"
    assert caller_job["concurrency"]["cancel-in-progress"] is True

    # Reusable workflow_call declares optional issue_id input with empty default.
    wc = (reusable[True] if True in reusable else reusable["on"])["workflow_call"]
    issue_id_input = wc["inputs"]["issue_id"]
    assert str(issue_id_input["type"]) == "string"
    assert issue_id_input["required"] is False
    assert issue_id_input["default"] == ""

    # 3-scope permissions parity on both sides.
    expected_perms = {
        "contents": "read",
        "pull-requests": "write",
        "issues": "write",
    }
    assert reusable_job.get("permissions") == expected_perms
    assert caller_job.get("permissions") == expected_perms

    # Job-level PYTHONNOUSERSITE protects post-agent steps from user-site shadowing.
    assert (reusable_job.get("env") or {}).get("PYTHONNOUSERSITE") == "1"

    # Secret requirements: WORKER_APP_PRIVATE_KEY required; all other 13 optional.
    wc_secrets = wc.get("secrets") or {}
    expected_secrets = {
        "WORKER_APP_PRIVATE_KEY": True,
        "LINEAR_API_KEY": False,
        "JIRA_EMAIL": False,
        "JIRA_API_TOKEN": False,
        "SLACK_BOT_TOKEN": False,
        "SLACK_CHANNEL_ID": False,
        "TELEGRAM_BOT_TOKEN": False,
        "TELEGRAM_CHAT_ID": False,
        "HITL_WEBHOOK_URL": False,
        "TAILSCALE_OAUTH_CLIENT_ID": False,
        "TAILSCALE_OAUTH_SECRET": False,
        "LLM_API_KEY": False,
        "LANGFUSE_SECRET_KEY": False,
        "CONTROL_PLANE_TOKEN": False,
    }
    assert {name: spec["required"] for name, spec in wc_secrets.items()} == expected_secrets

    # Single worker run-agent invocation targeting _control_plane + _worktree.
    run_agent_steps = [
        s for s in steps if str(s.get("uses") or "") == "./_rf_ci/.github/actions/run-agent"
    ]
    assert len(run_agent_steps) == 1, "W1 must have 1 worker run-agent step"
    worker_with = run_agent_steps[0].get("with") or {}
    assert worker_with.get("control-plane-dir") == "_control_plane"
    assert worker_with.get("working-directory") == "_worktree"

    # Tamper-sweep structure: 1 post-agent sweep scrubbing _control_plane + _rf_ci.
    sweep_resets = [s for s in steps if "tamper sweep" in str(s.get("name"))]
    assert len(sweep_resets) == 1, "W1 must run 1 tamper sweep scrubbing _control_plane and _rf_ci"
    reset_cmd = str(sweep_resets[0]["run"])
    assert 'rm -rf "$HOME/.gitconfig"' in reset_cmd
    assert 'rm -rf "$HOME/.config/git"' in reset_cmd

    cp_checkouts = [
        s
        for s in steps
        if str(s.get("uses") or "").startswith("actions/checkout@")
        and (s.get("with") or {}).get("path") == "_control_plane"
    ]
    rf_checkouts = [
        s
        for s in steps
        if str(s.get("uses") or "").startswith("actions/checkout@")
        and (s.get("with") or {}).get("path") == "_rf_ci"
    ]
    assert len(cp_checkouts) == 2, "W1 must have 1 initial + 1 sweep _control_plane checkout"
    assert len(rf_checkouts) == 2, "W1 must have 1 initial + 1 sweep _rf_ci checkout"
    for cp in cp_checkouts:
        assert (cp.get("with") or {}).get("ref") == (
            "${{ github.event.repository.default_branch || github.ref_name }}"
        )

    setup_steps = [
        s for s in steps if str(s.get("uses") or "") == "./_rf_ci/.github/actions/setup-rf-ci"
    ]
    assert len(setup_steps) == 2, "W1 must have 1 initial + 1 sweep setup-rf-ci step"
    assert (setup_steps[0].get("with") or {}).get("python-version") == "3.11"
    reinstall_with = setup_steps[1].get("with") or {}
    assert reinstall_with.get("source-dir") == "_rf_ci"
    assert reinstall_with.get("force-reinstall") == "true"
    assert "python-version" not in reinstall_with, (
        "W1 tamper-sweep reinstall must omit python-version"
    )


def test_tracker_intake_poll_conversion_invariants() -> None:
    """REC-93 / 81d: poller-specific caller→reusable expectations — `schedule` +
    `workflow_dispatch` triggers and `tracker-intake-poll` concurrency on
    caller, `github.sha` `control-plane-ref` (schedule-safe), 2-scope
    permissions parity (`contents: read` + `pull-requests: read` per REC-87),
    all 5 secrets optional (preserving the documented no-op contract; no
    HITL/Tailscale/LLM/Langfuse secrets), no `run-agent`, and `setup-rf-ci`
    install."""
    caller_path = WORKFLOWS_DIR / "tracker-intake-poll.yml"
    reusable_path = WORKFLOWS_DIR / CONVERTED_WORKFLOWS["tracker-intake-poll.yml"]
    caller = _load_yaml_if_available(caller_path)
    reusable = _load_yaml_if_available(reusable_path)
    (caller_job,) = caller["jobs"].values()
    reusable_job = _rf_ci_job(reusable)
    steps = _iter_steps_from_parsed(reusable)

    # Caller pins control-plane-ref to github.sha (safe on schedule where
    # github.event.repository.default_branch is empty).
    caller_with = caller_job.get("with") or {}
    assert caller_with.get("control-plane-ref") == "${{ github.sha }}"

    # 2-scope permissions parity on both sides (REC-87).
    expected_perms = {
        "contents": "read",
        "pull-requests": "read",
    }
    assert reusable_job.get("permissions") == expected_perms
    assert caller_job.get("permissions") == expected_perms

    # Secret requirements: all 5 optional (no-op contract); no HITL/Tailscale/
    # LLM/Langfuse secrets.
    wc = (reusable[True] if True in reusable else reusable["on"])["workflow_call"]
    wc_secrets = wc.get("secrets") or {}
    expected_secrets = {
        "WORKER_APP_PRIVATE_KEY": False,
        "LINEAR_API_KEY": False,
        "JIRA_EMAIL": False,
        "JIRA_API_TOKEN": False,
        "CONTROL_PLANE_TOKEN": False,
    }
    assert {name: spec["required"] for name, spec in wc_secrets.items()} == expected_secrets

    # No run-agent, exactly 1 setup-rf-ci step with python-version: 3.11.
    assert not any(str(s.get("uses") or "").endswith("run-agent") for s in steps), (
        "Poller must not invoke run-agent"
    )
    setup_steps = [
        s for s in steps if str(s.get("uses") or "") == "./_rf_ci/.github/actions/setup-rf-ci"
    ]
    assert len(setup_steps) == 1, "Poller must have exactly 1 setup-rf-ci step"
    assert (setup_steps[0].get("with") or {}).get("python-version") == "3.11"


def test_reusable_workflows_are_workflow_call_and_referenced() -> None:
    """REC-92 / 81c regression guard: every `reusable-*.yml` is reachable — it
    declares `on: workflow_call` and is actually invoked by a workflow, so no
    converted caller can silently orphan its logic file."""
    reusable_files = sorted(WORKFLOWS_DIR.glob(REUSABLE_WORKFLOW_GLOB))
    assert reusable_files, "expected at least one reusable-*.yml workflow"

    referenced: set[str] = set()
    for wf_path in sorted(WORKFLOWS_DIR.glob("*.yml")):
        doc = _load_yaml_if_available(wf_path)
        for job in ((doc or {}).get("jobs") or {}).values():
            if not isinstance(job, dict):
                continue
            uses = str(job.get("uses") or "")
            if uses.startswith("./.github/workflows/"):
                referenced.add(Path(uses).name)

    for reusable_path in reusable_files:
        doc = _load_yaml_if_available(reusable_path)
        on = doc[True] if True in doc else doc["on"]
        assert "workflow_call" in on, f"{reusable_path.name} must declare on: workflow_call"
        assert reusable_path.name in referenced, (
            f"{reusable_path.name} is not called by any workflow"
        )


def _steps_by_reusable_workflow() -> dict[str, list[dict[str, Any]]]:
    paths = sorted(WORKFLOWS_DIR.glob(REUSABLE_WORKFLOW_GLOB))
    return {path.name: _reusable_steps(path.name) for path in paths}


def _run_in_workspace(run: str, tmp_path: Path) -> list[str]:
    workspace, link, outside = (tmp_path / name for name in ("ws", "link", "outside"))
    names = ["json.py", ".opencode/plugins/x.ts", "_pr_worktree/a", "_worktree/a", "_rf_ci/a"]
    for name in [*names, "go/mod/x/a", ".cache/x/a", "../outside/a", "../.gitconfig/a"]:
        (workspace / name).parent.mkdir(parents=True, exist_ok=True)
        (workspace / name).write_text("", encoding="utf-8")
    (workspace / "link").symlink_to(outside)
    # As in the Go module cache, and folders that not even their owner may open.
    closed = {"go/mod/x": 0o555, "go/mod": 0o555, ".cache/x": 0, ".cache": 0, "../outside": 0o555}
    for name, mode in closed.items():
        (workspace / name).chmod(mode)
    link.symlink_to(workspace)
    env = {**os.environ, "GITHUB_WORKSPACE": str(link), "HOME": str(tmp_path)}
    subprocess.run(["bash", "-e", "-c", run], cwd=workspace, env=env, check=True)
    assert (outside / "a").exists() and outside.stat().st_mode & 0o777 == 0o555
    outside.chmod(0o755)
    link.unlink()
    return sorted(path.name for path in workspace.iterdir())


def test_reusable_workflows_start_with_an_empty_workspace(tmp_path: Path) -> None:
    """Files of earlier jobs, such as a `json.py` of a PR, would run with the job's tokens."""
    for name, steps in _steps_by_reusable_workflow().items():
        assert steps[0].keys() == {"name", "run"}, f"{name}: always, and before anything else"
        assert _run_in_workspace(steps[0]["run"], tmp_path) == [], name


def test_reusable_workflows_delete_nothing_if_the_workspace_has_a_mount(tmp_path: Path) -> None:
    """`rm` would delete the files behind the mount, and then fail."""
    workspace, mounts, link = (tmp_path / name for name in ("w s", "mountinfo", "link"))
    workspace.mkdir()
    link.symlink_to(workspace)
    env = {**os.environ, "GITHUB_WORKSPACE": str(link)}
    line = "36 35 98:0 {} {} rw,noatime master:1 - ext3 /dev/root rw\n"
    # The workspace itself may be a mount, and a folder in it may be mounted elsewhere.
    pairs = [("/", workspace), (workspace / "a", "/elsewhere"), ("/", f"{workspace}-2/a")]
    harmless = "".join(line.format(*(str(p).replace(" ", r"\040") for p in x)) for x in pairs)
    path = str(workspace / "b/cache").replace(" ", r"\040")
    for name, steps in _steps_by_reusable_workflow().items():
        run = steps[0]["run"]
        assert run.count("/proc/self/mountinfo") == 1, name
        command = ["bash", "-e", "-c", run.replace("/proc/self/mountinfo", str(mounts))]
        (workspace / "a").touch()

        mounts.write_text(harmless + line.format("/", path))
        result = subprocess.run(command, env=env, capture_output=True, text=True)
        assert result.returncode != 0 and f"::error::{path} is a mount" in result.stdout, name
        assert (workspace / "a").exists(), name

        mounts.write_text(harmless)
        subprocess.run(command, env=env, check=True)
        assert not (workspace / "a").exists(), name


def test_reusable_workflows_stop_if_they_cannot_find_out_the_real_workspace(
    tmp_path: Path,
) -> None:
    (tmp_path / "ws").mkdir()
    (tmp_path / "ws/a").touch()
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin/realpath").write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    (tmp_path / "bin/realpath").chmod(0o755)
    path = f"{tmp_path}/bin:{os.environ['PATH']}"
    env = {**os.environ, "GITHUB_WORKSPACE": str(tmp_path / "ws"), "PATH": path}
    for name, steps in _steps_by_reusable_workflow().items():
        command = ["bash", "-e", "-c", steps[0]["run"]]
        result = subprocess.run(command, env=env, capture_output=True, text=True)
        assert result.returncode != 0 and "is a mount" not in result.stdout, name
        assert (tmp_path / "ws/a").exists(), name


@pytest.mark.skipif(os.geteuid() == 0, reason="root can open every folder")
def test_cleanups_delete_what_they_can_despite_a_folder_of_another_user(tmp_path: Path) -> None:
    """Such as the data folder of a database container in the worktree."""
    workspace, chmod = tmp_path / "ws", tmp_path / "bin/chmod"
    chmod.parent.mkdir()
    chmod.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    chmod.chmod(0o755)
    path = f"{chmod.parent}:{os.environ['PATH']}"
    env = {**os.environ, "GITHUB_WORKSPACE": str(workspace), "HOME": str(tmp_path), "PATH": path}
    cleanups = 0
    for name, steps in _steps_by_reusable_workflow().items():
        for run in (step["run"] for step in steps if "-exec rm -rf" in str(step.get("run"))):
            cleanups += 1
            kept = re.findall(r"! -name (\S+)", run)
            worktree = kept[0] if kept else "_pr_worktree"
            for folder in (worktree, "_rf_ci"):
                foreign = workspace / folder / "db"
                foreign.mkdir(parents=True)
                (foreign / "data").touch()
                for other in ("_control_plane", worktree):
                    (workspace / other).mkdir(exist_ok=True)
                foreign.chmod(0)

                result = subprocess.run(["bash", "-e", "-c", run], env=env, capture_output=True)

                foreign.chmod(0o700)
                left = {path.name for path in workspace.iterdir()}
                assert left == {folder, *kept} and (foreign / "data").exists(), name
                # If the folder had to go, this is an error.
                assert (result.returncode == 0) == (folder in kept), name
                shutil.rmtree(workspace)
    assert cleanups == 12


def test_reusable_workflows_keep_python_from_loading_modules_of_the_runner() -> None:
    for name, steps in _steps_by_reusable_workflow().items():
        (job,) = _load_yaml_if_available(WORKFLOWS_DIR / name)["jobs"].values()
        assert job["env"]["PYTHONNOUSERSITE"] == "1", name
        for step in steps:
            code = re.sub(r"^\s*#.*$", "", str(step.get("run", "")), flags=re.M)
            assert not re.search(r"\bpython3?\b(?! -I )", code), f"{name}: {step['name']}"


def test_tamper_sweeps_leave_at_most_the_worktree_in_the_workspace(tmp_path: Path) -> None:
    sweeps = 0
    for name, steps in _steps_by_reusable_workflow().items():
        worktrees = {
            step["with"]["working-directory"]
            for step in steps
            if str(step.get("uses")).endswith("/run-agent")
        }
        for step in steps:
            if "tamper sweep" in str(step.get("name")):
                sweeps += 1
                left = _run_in_workspace(step["run"], tmp_path)
                kept = set() if name == "reusable-pr-auto-review.yml" else worktrees
                assert set(left) == kept, f"{name}: {step['name']}"
                assert not (tmp_path / ".gitconfig").exists()
    assert sweeps == 5


def _workflow_on(doc: Any) -> Any:
    """The `on:` block of a parsed workflow (PyYAML resolves `on` as True)."""
    return doc[True] if True in doc else doc["on"]


def _example_template_doc(template_set: str, caller_name: str) -> Any:
    path = EXAMPLES_CALLER_DIR / template_set / caller_name
    assert path.is_file(), f"missing consumer caller template: {path}"
    return _load_yaml_if_available(path)


def _caller_contract(job: Any) -> dict[str, Any]:
    """The caller-owned contract of a thin-caller job.

    Everything except the cross-repo delegation itself: `uses:` is replaced by
    the upstream reusable workflow, and the two control-plane `with:` inputs
    carry the pinned upstream SHA — both are template-specific. Every other
    `with:` input (e.g. `issue_id`, `pr_number`, `dry_run`) is part of the
    public contract and must stay in lockstep with the dogfood caller.
    """
    contract = {key: value for key, value in job.items() if key not in ("uses", "with")}
    with_inputs = {
        key: value
        for key, value in (job.get("with") or {}).items()
        if key not in ("control-plane-repository", "control-plane-ref")
    }
    if with_inputs:
        contract["with"] = with_inputs
    return contract


def test_consumer_caller_template_sets_exist_and_parse() -> None:
    """REC-94 / 81e: `examples/caller-workflows/` ships exactly the full set
    (all 7 converted workflows), the standalone-review set (W2–W6) and the
    review-only set (W2, W4, W6), each a parseable single-job caller template
    with no inline steps, plus a README."""
    assert (EXAMPLES_CALLER_DIR / "README.md").is_file()
    assert {p.name for p in EXAMPLES_CALLER_DIR.iterdir() if p.is_dir()} == set(TEMPLATE_SETS)
    for template_set, names in TEMPLATE_SETS.items():
        template_dir = EXAMPLES_CALLER_DIR / template_set
        assert {p.name for p in template_dir.glob("*.yml")} == set(names)
        for name in names:
            doc = _example_template_doc(template_set, name)
            assert isinstance(doc, dict)
            jobs = doc.get("jobs") or {}
            assert len(jobs) == 1, f"{template_set}/{name} must be a single-job caller"
            (job,) = jobs.values()
            assert "steps" not in job, f"{template_set}/{name} must not inline steps"


def test_consumer_caller_templates_pin_upstream_reusable_workflows() -> None:
    """REC-94 / 81e: every template calls the UPSTREAM reusable workflow at a
    40-hex commit SHA and pins `control-plane-ref` to the SAME SHA — never
    `github.sha`/`github.event.repository.default_branch`, which resolve against
    the consumer's repository, not the upstream foundry. Secrets are passed
    explicitly (never `secrets: inherit`) and match the reusable workflow's
    declared `workflow_call` secrets exactly, covering every required one
    (`review-only/` leaves out the Worker App key). All
    templates additionally pin the SAME upstream SHA: a template set is one
    coherent release, and a per-file drift would silently mix revisions."""
    sha_re = re.compile(r"^[0-9a-f]{40}$")
    pinned_shas: dict[str, str] = {}
    for template_set, names in TEMPLATE_SETS.items():
        for name in names:
            doc = _example_template_doc(template_set, name)
            reusable = _load_yaml_if_available(WORKFLOWS_DIR / CONVERTED_WORKFLOWS[name])
            wc = _workflow_on(reusable)["workflow_call"]
            wc_secrets = wc.get("secrets") or {}

            (job,) = doc["jobs"].values()
            uses = str(job["uses"])
            prefix = UPSTREAM_WORKFLOWS_BASE + CONVERTED_WORKFLOWS[name] + "@"
            assert uses.startswith(prefix), f"{template_set}/{name}: {uses}"
            sha = uses[len(prefix) :]
            assert sha_re.fullmatch(sha), (
                f"{template_set}/{name}: `uses:` ref must be a pinned 40-hex SHA, got {sha}"
            )
            pinned_shas[f"{template_set}/{name}"] = sha

            caller_with = job.get("with") or {}
            # GitHub does not start a run that passes an unknown input or omits a required one.
            wc_inputs = wc["inputs"]
            assert set(caller_with) <= set(wc_inputs), f"{template_set}/{name}: inputs"
            assert {i for i, spec in wc_inputs.items() if spec["required"]} <= set(caller_with)
            assert caller_with.get("control-plane-repository") == UPSTREAM_REPO_SLUG
            assert caller_with.get("control-plane-ref") == sha, (
                f"{template_set}/{name}: control-plane-ref must equal the "
                "`uses:` ref SHA (Dependabot bumps do not update it automatically)"
            )

            # Workflow-level downgrade cap + explicit secrets (no inherit).
            assert (doc.get("permissions") or {}).get("contents") == "read"
            job_secrets = job.get("secrets") or {}
            assert "inherit" not in str(job_secrets)
            unused = REVIEW_ONLY_UNUSED_SECRETS if template_set == "review-only" else frozenset()
            assert set(job_secrets) == set(wc_secrets) - unused, f"{template_set}/{name}: secrets"
            for secret_name, value in job_secrets.items():
                assert value == f"${{{{ secrets.{secret_name} }}}}"
            # GitHub does not start a run that omits a required secret either.
            assert {s for s, spec in wc_secrets.items() if spec["required"]} <= set(job_secrets)

    assert len(set(pinned_shas.values())) == 1, (
        f"all templates must pin the same upstream SHA, got: {pinned_shas}"
    )


def test_consumer_caller_templates_mirror_dogfood_caller_contracts() -> None:
    """REC-94 / 81e drift guard: every template keeps the dogfood caller's
    public contract byte-for-byte — workflow `name`, `on:` triggers,
    workflow-level `permissions:`/`concurrency:`, job key, and the whole
    caller-owned job contract (`name`, `if:` gate, `permissions:`,
    `concurrency:`, explicit secret set) — differing ONLY in `uses:`/`with:`
    (cross-repo delegation instead of the same-repo `./` path). In
    `review-only/`, W2 also starts reviews itself, and no file passes the
    secrets that set does not have."""
    for template_set, names in TEMPLATE_SETS.items():
        for name in names:
            dogfood = _load_yaml_if_available(WORKFLOWS_DIR / name)
            doc = _example_template_doc(template_set, name)
            if template_set == "review-only":
                (d_job,) = dogfood["jobs"].values()
                for secret in REVIEW_ONLY_UNUSED_SECRETS:
                    d_job["secrets"].pop(secret, None)
                if name == "pr-auto-review.yml":
                    # `test_auto_start_gate` covers these three.
                    (e_job,) = doc["jobs"].values()
                    d_job["if"] = e_job["if"]
                    d_job["with"]["auto-start"] = e_job["with"]["auto-start"]
                    trigger = _workflow_on(dogfood)["pull_request_target"]
                    trigger["types"] = _workflow_on(doc)["pull_request_target"]["types"]

            if name == "ci-review-gate.yml":
                # REC-136 and REC-138: the reusable workflow of v0.4.1, which the examples pin,
                # loses runs without `cancel-in-progress`, and skips `ready_for_review`. Such a
                # run would only cancel a CI fix.
                (e_job,) = doc["jobs"].values()
                (d_job,) = dogfood["jobs"].values()
                del _workflow_on(dogfood)["pull_request"]
                d_job["if"] = (
                    "github.event.workflow_run.event == 'pull_request' && "
                    "github.event.workflow_run.head_repository.full_name == github.repository"
                )
                cancel = e_job["concurrency"]["cancel-in-progress"]
                group = "ci-review-gate-${{ github.event.workflow_run.head_branch }}"
                d_job["concurrency"] = {"group": group, "cancel-in-progress": cancel}

            assert doc.get("name") == dogfood.get("name")
            assert _workflow_on(doc) == _workflow_on(dogfood)
            assert doc.get("permissions") == dogfood.get("permissions")
            assert doc.get("concurrency") == dogfood.get("concurrency")

            assert list(doc["jobs"]) == list(dogfood["jobs"]), f"{template_set}/{name}: job keys"
            (e_job,) = doc["jobs"].values()
            (d_job,) = dogfood["jobs"].values()
            assert _caller_contract(e_job) == _caller_contract(d_job), (
                f"{template_set}/{name}: caller-owned job contract drifted from "
                f"the dogfood caller {name}"
            )
            assert e_job["uses"] != d_job["uses"]


def _missing_permissions(caller: Any, reusable: Any) -> list[str]:
    """Permissions a job of `reusable` requests and the single job of `caller` lacks."""
    levels = {"none": 0, "read": 1, "write": 2}

    def of(doc: Any, job: Any) -> dict[str, str]:
        permissions = job.get("permissions", doc.get("permissions"))
        # Without a block, the repository settings decide.
        assert isinstance(permissions, dict), "permissions must be listed one by one"
        return permissions

    (caller_job,) = caller["jobs"].values()
    granted = of(caller, caller_job)
    return [
        f"{scope}: {level}"
        for job in reusable["jobs"].values()
        for scope, level in of(reusable, job).items()
        if levels[granted.get(scope, "none")] < levels[level]
    ]


@pytest.mark.parametrize("name", CONVERTED_WORKFLOWS)
def test_callers_grant_every_permission_their_reusable_workflow_requests(name: str) -> None:
    """GitHub does not start a run whose caller grants less (REC-122)."""
    reusable = _load_yaml_if_available(WORKFLOWS_DIR / CONVERTED_WORKFLOWS[name])
    paths = [WORKFLOWS_DIR / name, *sorted(EXAMPLES_CALLER_DIR.glob(f"*/{name}"))]
    assert len(paths) == 1 + sum(name in names for names in TEMPLATE_SETS.values())
    for path in paths:
        caller = _load_yaml_if_available(path)
        missing = _missing_permissions(caller, reusable)
        assert not missing, f"{path.relative_to(REPO_ROOT)} must grant {missing}"


def test_missing_permissions_are_found() -> None:
    def workflow(job: dict[str, Any], **top: Any) -> dict[str, Any]:
        return {**top, "jobs": {"job": job}}

    reusable = workflow({"permissions": {"actions": "read", "issues": "write"}})
    top = {"actions": "read", "issues": "write"}
    assert _missing_permissions(workflow({}, permissions=top), reusable) == []
    assert _missing_permissions(workflow({"permissions": {"issues": "read"}}), reusable) == [
        "actions: read",
        "issues: write",
    ]
    # A job's own block replaces the one of the workflow.
    job = {"permissions": {"issues": "write"}}
    assert _missing_permissions(workflow(job, permissions=top), reusable) == ["actions: read"]
    more = workflow({"permissions": {"actions": "write", "issues": "write", "checks": "read"}})
    assert _missing_permissions(more, reusable) == []


def test_check_evaluations_use_a_token_that_reads_workflow_runs() -> None:
    """In private repositories, `rf-ci` needs `actions: read` to tell workflows apart (REC-122)."""
    evaluations: dict[str, int] = {}
    for caller_name, reusable_name in CONVERTED_WORKFLOWS.items():
        for job in _load_yaml_if_available(WORKFLOWS_DIR / reusable_name)["jobs"].values():
            for step in job["steps"]:
                if not re.search(r"evaluate-checks|decide-noop-round", str(step.get("run"))):
                    continue
                evaluations[caller_name] = evaluations.get(caller_name, 0) + 1
                assert step["env"]["GH_TOKEN"] == "${{ secrets.GITHUB_TOKEN }}", step["name"]
                assert job["permissions"]["actions"] == "read", reusable_name
    assert evaluations == {
        "pr-auto-review.yml": 1,
        "address-feedback.yml": 1,
        "pr-approved.yml": 2,
        "ci-review-gate.yml": 2,
    }


def test_only_the_ci_fix_agent_gets_a_token_that_reads_ci_logs() -> None:
    """docs/threat-model.md, "What `actions: read` Exposes"."""
    agents = [
        (caller_name, step["with"].get("permission-actions"))
        for caller_name, reusable_name in CONVERTED_WORKFLOWS.items()
        for step in _iter_steps_from_parsed(_load_yaml_if_available(WORKFLOWS_DIR / reusable_name))
        if str(step.get("uses")).endswith("/run-agent")
    ]
    assert {name for name, _ in agents} == {
        "issue-to-pr.yml",
        "pr-auto-review.yml",
        "address-feedback.yml",
        "ci-review-gate.yml",
    }
    assert [agent for agent in agents if agent[1]] == [("ci-review-gate.yml", "read")]
    # `run-agent` hands the agent its App token under both names, never the job's token.
    action = _load_yaml_if_available(REPO_ROOT / ".github" / "actions" / "run-agent" / "action.yml")
    (runtime,) = [s for s in action["runs"]["steps"] if s["name"] == "Execute agent runtime"]
    for name in ("GH_TOKEN", "GITHUB_TOKEN"):
        assert runtime["env"][name] == "${{ steps.app-token.outputs.token }}"


def test_w1_claims_issue_before_worker() -> None:
    """PR 3b cross-workflow invariant: W1 removes the ready label (claim)
    BEFORE the worker, so the scheduled poller cannot re-dispatch an in-flight
    issue and cancel-restart the running worker via the concurrency group."""
    w1 = _load_yaml_if_available(_resolve_workflow_logic(WORKFLOWS_DIR / "issue-to-pr.yml"))
    steps = _iter_steps_from_parsed(w1)

    claim = next(s for s in steps if s.get("id") == "claim")
    worker = next(s for s in steps if s.get("id") == "worker")
    steps_list = list(steps)
    assert steps_list.index(claim) < steps_list.index(worker), (
        "The claim step must run before the worker so the issue leaves the "
        "intake pool for the whole worker window"
    )

    claim_run = str(claim["run"])
    # Claim REMOVES the ready label (never re-applies it) — unconditional:
    # intake stays active regardless of mirror_pr_lifecycle (REC-79).
    assert '--remove "$READY_LABEL"' in claim_run
    assert '--add "$READY_LABEL"' not in claim_run
    # Claim also mirrors the in-progress state through the backend-agnostic
    # `tracker_state_in_progress` output (empty config = no-op) — but only
    # when mirror_pr_lifecycle=true (REC-79: routine lifecycle transitions
    # are delegated to the native tracker integrations by default).
    assert '--state "$STATE_IN_PROGRESS"' in claim_run
    assert 'if [ "$MIRROR_PR_LIFECYCLE" = "true" ]; then' in claim_run
    # The state move sits inside the mirror gate, while the label removal
    # stays outside it (unconditional intake).
    assert claim_run.index('if [ "$MIRROR_PR_LIFECYCLE" = "true" ]; then') < claim_run.index(
        '--state "$STATE_IN_PROGRESS"'
    )
    # Claim re-verifies the same guard the worker consumes, and the guard's
    # env wiring carries the tracker credentials (adapter contract).
    claim_if = str(claim.get("if") or "")
    assert "steps.idempotency.outputs.skip != 'true'" in claim_if
    assert "GH_TOKEN" in (claim.get("env") or {})
    assert "LINEAR_API_KEY" in (claim.get("env") or {})
    # REC-58: the Jira credential pair rides the same trusted claim step,
    # and the state mirror consumes the backend-agnostic output (never the
    # linear-specific one).
    assert "JIRA_EMAIL" in (claim.get("env") or {})
    assert "JIRA_API_TOKEN" in (claim.get("env") or {})
    claim_env = claim.get("env") or {}
    assert (
        claim_env.get("STATE_IN_PROGRESS") == "${{ steps.cfg.outputs.tracker_state_in_progress }}"
    )
    assert claim_env.get("MIRROR_PR_LIFECYCLE") == (
        "${{ steps.cfg.outputs.tracker_mirror_pr_lifecycle }}"
    )
    assert "TRACKER_BACKEND" not in claim_env, (
        "The claim step must not branch on the backend in shell (REC-58)"
    )

    # The mirror step keeps its post-PR removal (idempotent no-op after claim)
    # and still never re-applies the ready label — and the ai-pr label add
    # stays UNCONDITIONAL: `tracker-list-ready` and the W6 orphan sweep key
    # on it (REC-79's critical coupling), so it sits outside the gate.
    mirror = next(s for s in steps if s.get("id") == "mirror")
    mirror_run = str(mirror["run"])
    assert '--remove "$READY_LABEL"' in mirror_run
    assert '--add "$AI_PR_LABEL"' in mirror_run
    assert (mirror.get("env") or {}).get("AI_PR_LABEL") == "${{ steps.cfg.outputs.label_ai_pr }}"
    # REC-58: the mirror's review-state env consumes the backend-agnostic
    # output (pinned symmetrically with the claim step's in-progress state).
    assert (mirror.get("env") or {}).get("STATE_IN_REVIEW") == (
        "${{ steps.cfg.outputs.tracker_state_in_review }}"
    )
    assert (mirror.get("env") or {}).get("MIRROR_PR_LIFECYCLE") == (
        "${{ steps.cfg.outputs.tracker_mirror_pr_lifecycle }}"
    )
    # REC-79: the review-state transition AND the "W1 opened PR" handoff
    # comment are both gated on mirror_pr_lifecycle (routine lifecycle
    # mirroring is delegated to the native integrations by default), while
    # the ai-pr + ready_for_work label mutations stay unconditional.
    assert 'if [ "$MIRROR_PR_LIFECYCLE" = "true" ]; then' in mirror_run
    state_gate_idx = mirror_run.index('if [ "$MIRROR_PR_LIFECYCLE" = "true" ]; then')
    assert '--state "$STATE_IN_REVIEW"' in mirror_run
    assert mirror_run.index('--state "$STATE_IN_REVIEW"') > state_gate_idx
    assert (
        'rf_ci tracker-label --repo "$GH_REPO" --issue "$ISSUE_ID" --remove "$READY_LABEL"'
        in (mirror_run[:state_gate_idx])
    )
    comment_gate_idx = mirror_run.rindex('if [ "$MIRROR_PR_LIFECYCLE" = "true" ]; then')
    assert '--body "W1 opened PR' in mirror_run
    assert mirror_run.index('--body "W1 opened PR') > comment_gate_idx
    assert mirror_run.index('--add "$AI_PR_LABEL"') < comment_gate_idx

    # A claim failure must escalate: the label is already gone and the worker
    # is skipped (`steps.worker.outcome == 'skipped'`), so the escalation
    # step must also fire on the claim outcome or the issue strands silently.
    escalate = next(
        s for s in steps if "Notify human on worker failure" in str(s.get("name") or "")
    )
    escalate_if = str(escalate.get("if") or "")
    assert "steps.claim.outcome == 'failure'" in escalate_if
    assert "steps.worker.outcome == 'failure'" in escalate_if
    # And its body branch covers the claim-failure wording.
    assert "CLAIM_OUTCOME" in str(escalate.get("run") or "")


def test_w1_failure_paths_escalate_needs_human_state() -> None:
    """REC-79 needs-human parity: all three W1 failure paths (protected-path
    safety net, PR-ensure escalation, worker/claim failure notification) wire
    `STATE_NEEDS_HUMAN` from `steps.cfg.outputs.tracker_state_needs_human`
    and transition the issue via `tracker-set-state` — best-effort (`|| true`)
    so a misconfigured state name never aborts before hitl-notify. Needs-human
    escalations are NEVER gated by `mirror_pr_lifecycle`."""
    w1 = _load_yaml_if_available(_resolve_workflow_logic(WORKFLOWS_DIR / "issue-to-pr.yml"))
    steps = _iter_steps_from_parsed(w1)

    failure_paths = {
        s.get("id") or str(s.get("name") or ""): s
        for s in steps
        if "Notify human" in str(s.get("name") or "") or s.get("id") in ("safety-net", "pr-ensure")
    }
    assert set(failure_paths) == {"safety-net", "pr-ensure", "Notify human on worker failure"}

    for path_id, step in failure_paths.items():
        env = step.get("env") or {}
        run = str(step.get("run") or "")
        assert (
            env.get("STATE_NEEDS_HUMAN") == "${{ steps.cfg.outputs.tracker_state_needs_human }}"
        ), (
            f"{path_id}: STATE_NEEDS_HUMAN must come from the backend-agnostic "
            "tracker_state_needs_human output"
        )
        assert env.get("NEEDS_HUMAN_LABEL"), f"{path_id}: needs-human label must stay wired"
        assert '--add "$NEEDS_HUMAN_LABEL"' in run, f"{path_id}: needs-human label escalation"
        assert '--state "$STATE_NEEDS_HUMAN"' in run, (
            f"{path_id}: the needs-human state transition must be wired (parity with "
            "the W2–W5/W6 escalation mirroring)"
        )
        assert '--state "$STATE_NEEDS_HUMAN" >/dev/null || true' in run, (
            f"{path_id}: the state transition must be best-effort so a misconfigured "
            "state name never aborts before hitl-notify"
        )
        # The escalation steps are unconditional mutations — they must not be
        # gated behind a mirror_pr_lifecycle check.
        assert "MIRROR_PR_LIFECYCLE" not in run, (
            f"{path_id}: needs-human escalation must not be gated by mirror_pr_lifecycle"
        )

    # pr-ensure's step-level GH_TOKEN is the Worker App token, so its tracker
    # escalations carry the workflow token prefix (non-recursive GitHub-backend
    # escalation, same as its tracker-comment/tracker-label calls).
    pr_ensure_run = str(failure_paths["pr-ensure"].get("run") or "")
    assert 'GH_TOKEN="$WORKFLOW_GH_TOKEN" rf-ci --config "$RF_CI_CONFIG" tracker-set-state' in (
        pr_ensure_run
    )
    # The other two paths' step GH_TOKEN is already secrets.GITHUB_TOKEN
    # (non-recursive), so they never need the workflow-token prefix.
    for path_id in ("safety-net", "Notify human on worker failure"):
        run = str(failure_paths[path_id].get("run") or "")
        assert 'GH_TOKEN="$WORKFLOW_GH_TOKEN"' not in run, (
            f"{path_id}: tracker-set-state must not re-prefix GH_TOKEN (the step's "
            "env already holds the non-recursive secrets.GITHUB_TOKEN)"
        )


def test_app_token_mints_never_request_none_permissions() -> None:
    """The installation-token API only accepts 'read'/'write'/'admin'; passing
    'none' fails the create-github-app-token step (observed live on run
    46290649008, where the bad value skipped the Tailscale join downstream).
    create-github-app-token drops empty-string permission inputs, so the safe
    'do not request this permission' encoding is ''."""
    mint_uses = "actions/create-github-app-token@"

    # 1. No composite action may default a permission-* input to 'none': the
    #    default flows straight into the mint step.
    for action_path in ACTIONS_DIR.glob("*/action.yml"):
        parsed = _load_yaml_if_available(action_path)
        for name, spec in (parsed.get("inputs") or {}).items():
            if not str(name).startswith("permission-"):
                continue
            assert str(spec.get("default") or "") != "none", (
                f"{action_path}: input {name} defaults to 'none', which the "
                "installation-token API rejects — default to '' instead"
            )

    # 2. No mint step (composite or workflow) may map a permission-* input to
    #     the literal 'none'. Conditional expressions that neutralize an
    #     incoming 'none' (== 'none' && '' || ...) are fine.
    workflow_paths = list(WORKFLOWS_DIR.glob("*.yml"))
    for path in (*ACTIONS_DIR.glob("*/action.yml"), *workflow_paths):
        parsed = _load_yaml_if_available(path)
        for step in _iter_steps_from_parsed(parsed):
            if not str(step.get("uses") or "").startswith(mint_uses):
                continue
            with_cfg = step.get("with") or {}
            for key, value in with_cfg.items():
                if not str(key).startswith("permission-"):
                    continue
                assert str(value).strip("'\"") != "none", (
                    f"{path.name}: step {step.get('name')!r} passes {key}={value!r}; "
                    "'none' is rejected by the installation-token API — use '' instead"
                )


def test_w2_conflicting_pr_retrigger_invariants() -> None:
    """REC-88 + REC-92 / 81c-2: W2 must still fire while a PR is CONFLICTING
    (pull_request_target `labeled` trigger — plain `pull_request` events die on
    the missing refs/pull/<N>/merge ref), must escalate an unmergeable PR
    explicitly and BEFORE the 35-minute CI wait, and must accept a deterministic
    manual re-trigger via workflow_dispatch with fail-closed context derivation.

    Split cleanly between the thin caller (triggers, zizmor ignore, `if:`,
    `concurrency:`, `with.pr_number`) and the reusable workflow
    (`workflow_call.inputs.pr_number`, defense-in-depth `if:`, `ctx`,
    `mergeable`, `wait-ci`, `_pr_worktree`, CONFLICTING escalation)."""
    caller_path = WORKFLOWS_DIR / "pr-auto-review.yml"
    reusable_path = _resolve_workflow_logic(caller_path)
    caller = _load_yaml_if_available(caller_path)
    reusable = _load_yaml_if_available(reusable_path)
    caller_on = caller[True] if True in caller else caller["on"]

    # 1. Trigger switch on the thin caller: pull_request_target only (never
    #    plain pull_request), same single `labeled` type, plus manual dispatch.
    assert set(caller_on) == {"pull_request_target", "workflow_dispatch"}, (
        f"W2 triggers changed: {sorted(caller_on)}"
    )
    assert caller_on["pull_request_target"]["types"] == ["labeled"]
    dispatch_input = caller_on["workflow_dispatch"]["inputs"]["pr_number"]
    assert dispatch_input["required"] is True
    assert str(dispatch_input["type"]) == "string"

    # 2. The dangerous trigger must be declared intentional on the caller so
    #    ci.yml's `zizmor --offline --min-severity medium` gate stays green.
    assert "# zizmor: ignore[dangerous-triggers]" in caller_path.read_text(encoding="utf-8")

    # 3. Event-aware job gate on BOTH caller (avoids unnecessary reusable
    #    dispatch) and reusable (defense-in-depth for external consumers).
    #    Concurrency and `with.pr_number` forwarding live on the caller.
    caller_job = caller["jobs"]["review"]
    reusable_job = reusable["jobs"]["review"]
    for label, job in (("caller", caller_job), ("reusable", reusable_job)):
        job_if = str(job["if"])
        assert "workflow_dispatch" in job_if, f"W2 {label} job gate must be event-aware"
        assert "github.event.pull_request.head.repo.full_name == github.repository" in job_if
        assert "github.event.label.name == 'ai-review-requested'" in job_if

    assert "inputs.pr_number || github.run_id" in str(caller_job["concurrency"]["group"])
    assert (caller_job.get("with") or {}).get("pr_number") == "${{ inputs.pr_number || '' }}"

    reusable_on = reusable[True] if True in reusable else reusable["on"]
    reusable_pr_input = reusable_on["workflow_call"]["inputs"]["pr_number"]
    assert str(reusable_pr_input["type"]) == "string"
    assert reusable_pr_input["required"] is False
    assert reusable_pr_input["default"] == ""

    # 4. Event-agnostic context derivation inside the reusable workflow:
    #    canonical numeric validation of the dispatch input, API-sourced head
    #    SHA, and same-repo + open-PR gates re-applied fail-closed (no eval).
    steps = _iter_steps_from_parsed(reusable)
    ctx = next(s for s in steps if s.get("id") == "ctx")
    ctx_run = str(ctx["run"])
    assert "eval " not in ctx_run, "ctx step must not use shell eval on API-derived values"
    assert '[[ "$PR_NUMBER" =~ ^[1-9][0-9]*$ ]]' in ctx_run, (
        "pr_number input must be validated fail-closed before any API call"
    )
    assert 'gh api "repos/${GH_REPO}/pulls/${PR_NUMBER}"' in ctx_run, (
        "PR identity must be derived from the API, never from (null) dispatch event fields"
    )
    assert "head_repo != gh_repo" in ctx_run, (
        "same-repo fork gate must re-apply under workflow_dispatch"
    )
    assert 'pr_state != "open"' in ctx_run, (
        "non-open PRs must be rejected fail-closed under workflow_dispatch"
    )

    # 5. Downstream steps source PR identity from the resolved context —
    #    never from the event payload (null under workflow_dispatch). The ctx
    #    step itself is the single legitimate event consumer (input selection).
    for step in steps:
        if step.get("id") == "ctx":
            continue
        env = step.get("env") or {}
        for key in ("PR_NUMBER", "PR_URL"):
            value = str(env.get(key) or "")
            if value:
                assert value.startswith("${{ steps.ctx.outputs."), (
                    f"{step.get('name')!r}: {key} must come from the ctx step, got {value!r}"
                )

    # 6. The CONFLICTING guard runs BEFORE the CI wait, and _pr_worktree is
    #    checked out AFTER mergeable + wait-ci at steps.preflight.outputs.head_sha
    #    (eliminating SHA skew and skipping worktree checkouts on conflicts).
    ids = [s.get("id") for s in steps]
    assert ids.index("mergeable") < ids.index("wait-ci"), (
        "mergeable detection must run before wait-ci"
    )
    worktree_idx = next(
        i
        for i, s in enumerate(steps)
        if isinstance(s.get("with"), dict) and s["with"].get("path") == "_pr_worktree"
    )
    assert ids.index("mergeable") < worktree_idx, (
        "_pr_worktree checkout must run after mergeable detection"
    )
    assert steps[worktree_idx]["with"]["ref"] == "${{ steps.preflight.outputs.head_sha }}"
    mergeable = next(s for s in steps if s.get("id") == "mergeable")
    mergeable_run = str(mergeable["run"])
    assert 'get("mergeable")' in mergeable_run and "mergeable_state" in mergeable_run, (
        "the guard must read the PR's mergeability verdict"
    )
    assert "sleep 10" in mergeable_run, (
        "UNKNOWN mergeable state must be polled with a bounded retry"
    )
    assert mergeable_run.count("sleep 10") == 1 and "for attempt in 1 2 3 4 5" in mergeable_run, (
        "the UNKNOWN retry must stay bounded (5 attempts)"
    )
    assert "::warning::" in mergeable_run, (
        "unresolved mergeable state must emit a warning when skipping the guard"
    )

    # 7. Explicit CONFLICTING escalation (Option A): needs-human label +
    #    re-arm instructions + tracker mirror + HITL notify.
    escalate = next(s for s in steps if "conflicts with the base branch" in str(s.get("run") or ""))
    escalate_run = str(escalate["run"])
    assert escalate_run.index("gh pr comment") < escalate_run.index(
        '-f "labels[]=${{ steps.cfg.outputs.label_needs_human }}"'
    ), "the re-arm instructions must reach the PR before needs-human is applied"
    assert "--outcome needs-human" in escalate_run
    assert "hitl-notify" in escalate_run
    escalate_env = escalate.get("env") or {}
    assert "RF_CI_HITL_BACKEND" in escalate_env


def test_public_oss_hygiene_in_github_opencode_and_gitleaks() -> None:
    scan_paths: list[Path] = []
    for directory in (GITHUB_DIR, OPENCODE_DIR):
        scan_paths.extend(p for p in directory.rglob("*") if p.is_file())
    scan_paths.append(REPO_ROOT / ".gitleaks.toml")

    for path in sorted(scan_paths):
        rel = path.relative_to(REPO_ROOT)
        text = path.read_text(encoding="utf-8")

        assert HOME_PATH_RE.search(text) is None, f"Hardcoded workstation home path in {rel}"
        assert SECRET_TOKEN_RE.search(text) is None, f"Potential secret token literal in {rel}"

        for match in RFC1918_IP_RE.finditer(text):
            ip = match.group(0)
            after = text[match.end() : match.end() + 3]
            if ip in DOCUMENTED_CIDR_BASES and after.startswith("/"):
                continue
            pytest.fail(f"Hardcoded RFC1918 private IP {ip!r} found in {rel}")


def test_workflow_hardening_invariants() -> None:
    # W1 must use authenticated gh api for branch existence, never unauthenticated git ls-remote.
    w1_text = _resolve_workflow_logic(WORKFLOWS_DIR / "issue-to-pr.yml").read_text(encoding="utf-8")
    assert "git ls-remote" not in w1_text
    assert 'gh api "repos/${GH_REPO}/git/ref/heads/${TARGET_BRANCH}"' in w1_text

    # W2 must escalate when preflight detects workflow-changes.
    w2_text = _resolve_workflow_logic(WORKFLOWS_DIR / "pr-auto-review.yml").read_text(
        encoding="utf-8"
    )
    assert "steps.preflight.outputs.escalate == 'true'" in w2_text

    # W4 must dismiss stale approvals using REVIEWER_TOKEN before/alongside label cleanup.
    w4_text = _resolve_workflow_logic(WORKFLOWS_DIR / "pr-approved.yml").read_text(encoding="utf-8")
    assert "Stale bot approval auto-dismissed" in w4_text
    assert 'GH_TOKEN="$REVIEWER_TOKEN" gh api' in w4_text

    # Every workflow step calling rf-ci hitl-notify or watchdog-scan must pass RF_CI_HITL_BACKEND,
    # and no gh pr/issue comment --body "..." may embed literal \n escapes.
    for wf_path in sorted(WORKFLOWS_DIR.glob("*.yml")):
        text = wf_path.read_text(encoding="utf-8")
        assert LITERAL_BACKSLASH_N_IN_BODY_RE.search(text) is None, (
            f"Literal \\n inside double-quoted gh comment --body in {wf_path.name}"
        )
        parsed = _load_yaml_if_available(wf_path)
        if parsed is not None:
            for step in _iter_steps_from_parsed(parsed):
                run_cmd = str(step.get("run") or "")
                if "hitl-notify" in run_cmd or "watchdog-scan" in run_cmd:
                    step_env = step.get("env") or {}
                    assert isinstance(step_env, dict)
                    assert "RF_CI_HITL_BACKEND" in step_env, (
                        f"Step {step.get('name')!r} in {wf_path.name} missing RF_CI_HITL_BACKEND env"
                    )


def test_slack_hitl_credentials_wired_in_composite_action_and_workflows() -> None:
    """The `slack` HITL backend must be plumbed end-to-end: the composite action
    exposes slack-bot-token / slack-channel-id inputs mapped to SLACK_BOT_TOKEN /
    SLACK_CHANNEL_ID (never referencing secrets.* inside the action), and every
    workflow that wires Telegram HITL secrets also wires the Slack ones."""
    action_text = (ACTIONS_DIR / "run-agent" / "action.yml").read_text(encoding="utf-8")
    assert "slack-bot-token:" in action_text
    assert "slack-channel-id:" in action_text
    assert "SLACK_BOT_TOKEN: ${{ inputs.slack-bot-token }}" in action_text
    assert "SLACK_CHANNEL_ID: ${{ inputs.slack-channel-id }}" in action_text
    assert "secrets.SLACK_BOT_TOKEN" not in action_text, (
        "Composite actions must receive secrets via inputs from callers"
    )
    # Defense-in-depth: the agent step must strip HITL credentials the effective
    # backend does not use, so a Slack-for-watchdog-only repo never hands
    # chat:write + channels:history to every agent run (and vice versa).
    assert "EFFECTIVE_BACKEND" in action_text
    assert "unset SLACK_BOT_TOKEN SLACK_CHANNEL_ID" in action_text
    assert "unset SLACK_BOT_TOKEN SLACK_CHANNEL_ID TELEGRAM_BOT_TOKEN TELEGRAM_CHAT_ID" in (
        action_text
    )

    for wf_path in sorted(WORKFLOWS_DIR.glob("*.yml")):
        text = wf_path.read_text(encoding="utf-8")
        if "secrets.TELEGRAM_BOT_TOKEN" not in text:
            continue
        assert "secrets.SLACK_BOT_TOKEN" in text, (
            f"{wf_path.name} wires Telegram HITL secrets but not SLACK_BOT_TOKEN"
        )
        assert "secrets.SLACK_CHANNEL_ID" in text, (
            f"{wf_path.name} wires Telegram HITL secrets but not SLACK_CHANNEL_ID"
        )
        # Any run-agent invocation that forwards Telegram HITL inputs must also
        # forward the Slack inputs alongside them (empty-string defaults when
        # unused).
        parsed = _load_yaml_if_available(wf_path)
        for step in _iter_steps_from_parsed(parsed):
            if str(step.get("uses") or "").endswith("run-agent"):
                step_with = step.get("with") or {}
                if "telegram-bot-token" not in step_with:
                    continue
                assert step_with.get("slack-bot-token") == "${{ secrets.SLACK_BOT_TOKEN }}", (
                    f"{wf_path.name} invokes run-agent with telegram-bot-token without slack-bot-token input"
                )
                assert step_with.get("slack-channel-id") == "${{ secrets.SLACK_CHANNEL_ID }}", (
                    f"{wf_path.name} invokes run-agent with telegram-bot-token without slack-channel-id input"
                )


def test_tailscale_join_is_optional_sha_pinned_and_secret_isolated() -> None:
    """REC-46: optional Tailscale connectivity for GitHub-hosted runners.

    The composite action itself stays free of secrets.*/vars.* contexts (the
    caller workflows pass the OAuth credentials via inputs), the join is gated
    on non-empty OAuth inputs, happens AFTER the setup hook (setup code must
    not get tailnet access) but BEFORE the agent step, the teardown deregisters
    the ephemeral node whenever a join was attempted (including failed agent
    runs) but is skipped when the join itself was skipped, and the agent
    runtime environment never sees the OAuth secret.
    """
    action_path = ACTIONS_DIR / "run-agent" / "action.yml"
    action_text = action_path.read_text(encoding="utf-8")
    parsed = _load_yaml_if_available(action_path)
    steps = _iter_steps_from_parsed(parsed)

    # 1. The three optional inputs exist with empty-string defaults, so OSS
    #    callers that configure nothing get a complete no-op.
    inputs = parsed["inputs"]
    for name in ("tailscale-oauth-client-id", "tailscale-oauth-secret", "tailscale-tags"):
        assert name in inputs, f"run-agent action missing optional input {name}"
        assert inputs[name]["default"] == "", f"{name} must default to an empty string"

    # 2. The join step is gated on non-empty OAuth inputs at step level and
    #    SHA-pinned (never a mutable tag). The gate is asserted as the exact
    #    expression: mutating `&&` into `||` (join on EITHER input — half-
    #    configured callers would fail mid-action, not skip cleanly) must fail.
    join_step = next(s for s in steps if s.get("name") == "Join Tailscale network")
    assert str(join_step.get("if") or "") == (
        "${{ inputs.tailscale-oauth-client-id != '' && inputs.tailscale-oauth-secret != '' }}"
    ), join_step.get("if")
    join_uses = str(join_step.get("uses") or "")
    assert join_uses.startswith("tailscale/github-action@"), join_uses
    assert SHA_PIN_RE.match(join_uses), (
        f"tailscale/github-action must be pinned to a 40-char SHA, got: {join_uses}"
    )

    # 2b. The join step's inputs are mapped exactly — no swapped or extra
    #     bindings (e.g. oauth-secret ↔ tags must not pass).
    join_with = join_step.get("with") or {}
    assert join_with == {
        "oauth-client-id": "${{ inputs.tailscale-oauth-client-id }}",
        "oauth-secret": "${{ inputs.tailscale-oauth-secret }}",
        "tags": "${{ inputs.tailscale-tags }}",
    }, join_with

    # 3. Ordering: setup hook → Tailscale join → agent step → teardown.
    step_names = [str(s.get("name") or "") for s in steps]
    setup_idx = step_names.index("Run caller setup hook")
    join_idx = step_names.index("Join Tailscale network")
    agent_idx = step_names.index("Execute agent runtime")
    teardown_idx = step_names.index("Tailscale teardown")
    assert setup_idx < join_idx < agent_idx < teardown_idx, step_names

    # 4. Teardown runs whenever a join was ATTEMPTED (join success or join
    #    failure — hence always()), but never when the join was skipped
    #    (OAuth inputs unset): unconditional teardown would log persistent
    #    self-hosted hosts out of their long-lived tailscale sessions. The
    #    expression is asserted exactly: dropping `always()` would skip
    #    teardown when the AGENT fails after a successful join (orphaned
    #    device), while mutating `!= 'skipped'` to `!= 'success'` would skip
    #    teardown after a failed join. The join step id must be referenced so
    #    the condition is anchored to the actual join step.
    teardown_step = steps[teardown_idx]
    assert teardown_step.get("if") == (
        "${{ always() && steps.tailscale-join.outcome != 'skipped' }}"
    ), teardown_step.get("if")
    join_step_id = str(join_step.get("id") or "")
    assert join_step_id == "tailscale-join", join_step_id
    assert "steps.tailscale-join" in str(teardown_step.get("if") or "")
    assert "always()" in str(teardown_step.get("if") or "")
    assert "sudo tailscale logout || true" in str(teardown_step.get("run") or "")

    # 5. Secret isolation: the OAuth secret never reaches the agent runtime
    #    environment — the composite action never references the secret's env
    #    name outside the join step's inputs.
    agent_step = steps[agent_idx]
    assert "tailscale" not in str(agent_step.get("env") or {}).lower()
    assert "TAILSCALE_OAUTH_SECRET" not in action_text

    # 6. The caller workflows (or their reusable logic targets) pass all three
    #    inputs into every run-agent invocation (W1, W2 ×2, W3, W5).
    for wf_name in (
        "issue-to-pr.yml",
        "pr-auto-review.yml",
        "address-feedback.yml",
        "ci-review-gate.yml",
    ):
        wf_path = _resolve_workflow_logic(WORKFLOWS_DIR / wf_name)
        wf_parsed = _load_yaml_if_available(wf_path)
        call_sites = [
            s
            for s in _iter_steps_from_parsed(wf_parsed)
            if str(s.get("uses") or "").endswith("run-agent")
        ]
        assert call_sites, f"{wf_path.name} has no run-agent call site"
        for step in call_sites:
            with_cfg = step.get("with") or {}
            # Exact expressions per input: the OAuth client-id is secret-class
            # (matches the upstream action's documented handling — NOT vars.*),
            # tags are plain configuration.
            assert (
                with_cfg["tailscale-oauth-client-id"] == "${{ secrets.TAILSCALE_OAUTH_CLIENT_ID }}"
            ), wf_path.name
            assert with_cfg["tailscale-oauth-secret"] == "${{ secrets.TAILSCALE_OAUTH_SECRET }}", (
                wf_path.name
            )
            assert with_cfg["tailscale-tags"] == "${{ vars.TAILSCALE_TAGS || '' }}", wf_path.name

    # 7. No RFC1918 private IPs are committed in the action or these workflows.
    scan_wf_paths = []
    for n in (
        "issue-to-pr.yml",
        "pr-auto-review.yml",
        "address-feedback.yml",
        "ci-review-gate.yml",
    ):
        caller = WORKFLOWS_DIR / n
        scan_wf_paths.append(caller)
        logic = _resolve_workflow_logic(caller)
        if logic != caller:
            scan_wf_paths.append(logic)
    for path in (action_path, *scan_wf_paths):
        text = path.read_text(encoding="utf-8")
        for match in RFC1918_IP_RE.finditer(text):
            ip = match.group(0)
            after = text[match.end() : match.end() + 3]
            if ip in DOCUMENTED_CIDR_BASES and after.startswith("/"):
                continue
            pytest.fail(f"Hardcoded RFC1918 private IP {ip!r} found in {path}")


def test_zero_dep_smoke_install_covers_tracker_modules() -> None:
    """REC-34 + REC-58: the ci.yml `--no-deps` smoke install must import-probe
    the tracker seam (`tracker.py` + `linear.py` + `jira.py`). Defense-in-
    depth: `rf-ci`'s module-scope imports (`cli.py`) already load all three
    modules today, but this explicit probe keeps the zero-dep guarantee
    pinned even if those imports ever become lazy."""
    ci = _load_yaml_if_available(WORKFLOWS_DIR / "ci.yml")
    smoke_steps = [s for s in _iter_steps_from_parsed(ci) if "--no-deps" in str(s.get("run") or "")]
    assert len(smoke_steps) == 1, "Expected exactly one zero-deps smoke-test step in ci.yml"
    run = str(smoke_steps[0]["run"])
    assert "pip install --no-cache-dir --no-deps ." in run
    assert (
        "import recursion_foundry_ci.tracker, recursion_foundry_ci.linear, "
        "recursion_foundry_ci.jira" in run
    ), "The --no-deps smoke step must import-probe all three tracker modules"
    # `rf-ci` does not import these modules, so only the probe covers them.
    assert "recursion_foundry_ci.discovery" in run
    assert "recursion_foundry_ci.app_manifest" in run


def test_w4_ai_approved_uses_worker_app_label_token() -> None:
    """REC-87 (Findings 1 & 2): W4 must stamp `ai-approved` with a Worker App
    token scoped with both `permission-issues: write` and
    `permission-pull-requests: write` so downstream merge policies listening on
    `pull_request: [labeled]` actually fire (GitHub suppresses `GITHUB_TOKEN`
    events and rejects issues-only App tokens with HTTP 403 on PRs). Label
    removals and comments stay on `GITHUB_TOKEN` (non-triggering by design)."""
    w4 = _load_yaml_if_available(_resolve_workflow_logic(WORKFLOWS_DIR / "pr-approved.yml"))
    steps = list(_iter_steps_from_parsed(w4))

    label_token = next(s for s in steps if s.get("id") == "label-token")
    assert "create-github-app-token" in str(label_token.get("uses") or "")
    mint_with = label_token.get("with") or {}
    assert mint_with.get("client-id") == "${{ vars.WORKER_APP_CLIENT_ID }}"
    assert mint_with.get("private-key") == "${{ secrets.WORKER_APP_PRIVATE_KEY }}"
    assert mint_with.get("permission-issues") == "write"
    assert mint_with.get("permission-pull-requests") == "write", (
        "App-token PR label writes require permission-pull-requests: write in addition to issues: write"
    )
    # Must mint for both the stale-approval path AND the fresh CI-green
    # ai-approved path (while staying gated on bot reviewer + preflight).
    mint_if = str(label_token.get("if") or "")
    assert "steps.cfg.outputs.is_bot_reviewer == 'true'" in mint_if
    assert "steps.preflight.outputs.proceed == 'true'" in mint_if
    assert (
        "approval_fresh != 'true'" not in mint_if
        or "steps.ci.outputs.all_green == 'true'" in mint_if
    )

    apply_step = next(s for s in steps if "Apply ai-approved label" in str(s.get("name") or ""))
    apply_env = apply_step.get("env") or {}
    assert apply_env.get("GH_TOKEN") == "${{ secrets.GITHUB_TOKEN }}"
    assert (
        apply_env.get("LABEL_TOKEN")
        == "${{ steps.label-token.outputs.token || secrets.GITHUB_TOKEN }}"
    )

    apply_run = str(apply_step.get("run") or "")
    # POST of ai-approved MUST use LABEL_TOKEN; DELETE and comment stay on GITHUB_TOKEN.
    post_lines = [
        line.strip()
        for line in apply_run.splitlines()
        if "label_approved" in line and "--method POST" in line
    ]
    assert len(post_lines) == 1, f"Expected one ai-approved POST line, got: {post_lines}"
    assert post_lines[0].startswith('GH_TOKEN="$LABEL_TOKEN" gh api '), post_lines[0]

    # Across ALL of pr-approved.yml (both stale-approval cleanup and fresh
    # apply), label removals (--method DELETE) must stay on GITHUB_TOKEN so
    # they never emit triggering `unlabeled` events.
    delete_count = 0
    for step in steps:
        raw_run = str(step.get("run") or "")
        normalized = re.sub(r"\\\n\s*", " ", raw_run)
        for line in normalized.splitlines():
            if "/labels" in line and "--method DELETE" in line:
                delete_count += 1
                assert "LABEL_TOKEN" not in line, (
                    f"Label removal in step {step.get('name')!r} must stay on GITHUB_TOKEN "
                    f"(non-triggering): {line.strip()}"
                )
    assert delete_count >= 4, f"Expected at least 4 label DELETE calls in W4, found {delete_count}"


def test_pr_labeling_app_tokens_request_pull_requests_write() -> None:
    """REC-87 (Finding 2, repo-wide invariant): every GitHub App token minted
    to POST labels onto a pull request must request BOTH
    `permission-issues: write` and `permission-pull-requests: write`. GitHub
    returns HTTP 403 'Resource not accessible by integration' for issues-only
    App tokens when the target issue is a pull request."""
    checked_sites: set[tuple[str, str]] = set()
    for wf_path in sorted(WORKFLOWS_DIR.glob("*.yml")):
        doc = _load_yaml_if_available(wf_path)
        steps = list(_iter_steps_from_parsed(doc))
        mint_by_id: dict[str, dict[str, Any]] = {}
        for step in steps:
            if "create-github-app-token" in str(step.get("uses") or "") and step.get("id"):
                mint_by_id[str(step["id"])] = step

        for step in steps:
            raw_run = str(step.get("run") or "")
            # Join shell line continuations so multi-line `GH_TOKEN="$X" gh api ... \ --method POST`
            # commands are matched on a single logical line.
            run_cmd = re.sub(r"\\\n\s*", " ", raw_run)
            if "/labels" not in run_cmd or "--method POST" not in run_cmd:
                continue
            env = step.get("env") or {}
            # Find any env var wired from a minted app token and used with the label POST.
            for env_name, env_val in env.items():
                val_str = str(env_val)
                match = re.search(r"steps\.([A-Za-z0-9_-]+)\.outputs\.token", val_str)
                if not match:
                    continue
                token_step_id = match.group(1)
                if token_step_id not in mint_by_id:
                    continue
                token_override_re = re.compile(
                    rf"""\bGH_TOKEN=["']?\$\{{?{re.escape(env_name)}\}}?["']?"""
                )
                # Either GH_TOKEN itself is the App token, or the label POST overrides GH_TOKEN="$ENV".
                uses_token_for_post = env_name == "GH_TOKEN" or any(
                    token_override_re.search(line) and "/labels" in line and "--method POST" in line
                    for line in run_cmd.splitlines()
                )
                if not uses_token_for_post:
                    continue
                mint_with = mint_by_id[token_step_id].get("with") or {}
                assert mint_with.get("permission-issues") == "write", (
                    f"{wf_path.name} step {token_step_id!r} must request permission-issues: write"
                )
                assert mint_with.get("permission-pull-requests") == "write", (
                    f"{wf_path.name} step {token_step_id!r} posts PR labels and must request "
                    "permission-pull-requests: write (REC-87)"
                )
                checked_sites.add((wf_path.name, token_step_id))
    expected_sites = {
        (CONVERTED_WORKFLOWS.get(wf_name, wf_name), step_id)
        for wf_name, step_id in (
            ("address-feedback.yml", "recovery-token"),
            ("ci-review-gate.yml", "orchestration-token"),
            ("issue-to-pr.yml", "orchestration-token"),
            ("pr-approved.yml", "label-token"),
            ("pr-auto-review.yml", "retry-token"),
        )
    }
    assert expected_sites.issubset(checked_sites), (
        f"Missing expected PR-labeling App-token sites: {expected_sites - checked_sites}"
    )


def test_deploy_arc_yaml_manifests_parse_cleanly() -> None:
    import yaml  # type: ignore[import-untyped]

    arc_dir = REPO_ROOT / "deploy" / "arc"
    yaml_files = sorted(arc_dir.glob("*.yml")) + sorted(arc_dir.glob("*.yaml"))
    assert yaml_files, "Expected ARC YAML manifests under deploy/arc/"
    for path in yaml_files:
        text = path.read_text(encoding="utf-8")
        assert "\t" not in text, f"Tab indentation found in {path}"
        docs = [d for d in yaml.safe_load_all(text) if d is not None]
        assert docs, f"No YAML documents parsed from {path}"
        for doc in docs:
            assert isinstance(doc, dict), f"Expected mapping document in {path}"


def test_linear_webhook_bridge_ships_safe_defaults() -> None:
    """REC-67: the bridge has no npm dependencies, its example config matches the
    rf-ci defaults and holds no secrets, and CI runs its tests."""
    bridge = REPO_ROOT / "deploy" / "linear-webhook-bridge"
    assert not list(bridge.glob("package*.json"))
    source = (bridge / "src" / "index.mjs").read_text(encoding="utf-8")
    assert not re.search(r"^import\b|\bimport\(|\brequire\(", source, re.MULTILINE)

    example = tomllib.loads((bridge / "wrangler.toml.example").read_text(encoding="utf-8"))
    labels, linear = LabelsConfig(), LinearConfig()
    env = example["vars"]
    assert env["READY_LABEL"] == labels.ready_for_work
    assert env["BLOCKING_LABELS"].split(",") == [
        labels.needs_human,
        labels.workflow_changes,
        labels.ai_pr,
        *labels.container_labels,
    ]
    assert env["ALLOWED_STATE_TYPES"].split(",") == list(linear.intake_allowed_state_types)
    assert not {"LINEAR_WEBHOOK_SECRET", "GITHUB_APP_PRIVATE_KEY"} & set(env)

    ci = _load_yaml_if_available(WORKFLOWS_DIR / "ci.yml")
    assert any(
        step.get("run") == "node --test"
        and step.get("working-directory") == "deploy/linear-webhook-bridge"
        for step in ci["jobs"]["guardrails-lint"]["steps"]
    )


# ---------------------------------------------------------------------------
# PRs admitted by [pr_admission] (REC-102)
# ---------------------------------------------------------------------------


SAFETY_NET = "Safety net — scan live PR files for protected-path violations"
REQUEST_REVIEW = "Request automated review when required checks are green"


def _eval_if(expression: str, values: dict[str, Any], *, cancelled: bool = False) -> bool:
    """Evaluate the subset of GitHub `if:` expressions used by W2-W5.

    Unknown contexts are empty strings, as on GitHub.
    """

    def lookup(match: re.Match[str]) -> str:
        return f"value({match.group(0)!r})"

    code = []
    # Odd parts are string literals and must stay untouched.
    for i, part in enumerate(re.split(r"('[^']*')", " ".join(expression.split()))):
        if i % 2 == 0:
            part = re.sub(r"\b(?:github|steps|inputs|env|vars)\.[\w.*-]+", lookup, part)
            part = part.replace("&&", " and ").replace("||", " or ")
            part = re.sub(r"!(?!=)", " not ", part)
        code.append(part)
    scope = {
        "__builtins__": {},
        "value": lambda name: values.get(name, ""),
        "contains": lambda items, item: item in items,
        "format": lambda fmt, *args: fmt.format(*args),
        "fromJSON": json.loads,
        "always": lambda: True,
        "cancelled": lambda: cancelled,
        "failure": lambda: False,
    }
    return bool(eval("".join(code), scope))


def _reusable_steps(name: str) -> list[dict[str, Any]]:
    return _iter_steps_from_parsed(_load_yaml_if_available(WORKFLOWS_DIR / name))


@pytest.mark.parametrize("worker", ["acme-worker[bot]", None])
def test_review_prompt_names_both_bots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, worker: str | None
) -> None:
    """Without them, the reviewer has to look them up. A review-only setup sets no worker."""
    config, output = tmp_path / "config.toml", tmp_path / "output"
    text = '[checks]\nrequired = ["Tests"]\n[bots]\nreviewer_login = "acme-reviewer[bot]"\n'
    config.write_text(text + (f'worker_login = "{worker}"\n' if worker else ""), encoding="utf-8")
    args = ["--config", str(config), "--github-output", str(output), "validate-config"]
    assert run_cli(args) == 0
    logins = dict(re.findall(r"^(\w+_login)=(.+)$", output.read_text(encoding="utf-8"), re.M))

    steps = _reusable_steps("reusable-pr-auto-review.yml")
    reviews = [s for s in steps if str(s.get("uses") or "").endswith("run-agent")]
    assert len(reviews) == 2
    for step in reviews:
        for name, value in step["env"].items():
            login = re.fullmatch(r"\$\{\{ steps\.cfg\.outputs\.(\w+_login) \}\}", value)
            monkeypatch.setenv(name, logins[login[1]] if login else "x")
        rendered = tmp_path / "prompt.md"
        args = ["--template", str(REPO_ROOT / step["with"]["prompt-file"])]
        args += ["--allow", step["with"]["prompt-allow-vars"], "--output", str(rendered)]
        args += ["--require", step["with"]["prompt-require-vars"]]
        assert run_cli(["render-prompt", *args]) == 0
        prompt = rendered.read_text(encoding="utf-8")
        assert "Reviewer login: `acme-reviewer[bot]`" in prompt
        assert f"Worker login: `{worker or 'ci-worker[bot]'}`" in prompt


def _steps_that_run(name: str, values: dict[str, Any]) -> set[str]:
    return {
        str(s.get("name"))
        for s in _reusable_steps(name)
        if _eval_if(str(s.get("if") or "always()"), values)
    }


ADMISSION_POLICIES = {
    "label": PrAdmissionConfig(),
    "authors": PrAdmissionConfig(mode="authors", allowed_authors=("claude[bot]",)),
    "same_repo": PrAdmissionConfig(mode="same_repo"),
}


def _preflight_values(
    config: Config, mode: str, *labels: str, author: str = "octocat", draft: bool = False
) -> dict[str, Any]:
    """What a workflow sees after the config, preflight and reviewer steps for this PR."""
    client = FakeGitHubClient()
    repo = {"repo": {"full_name": "org/repo"}}
    client.prs[1] = {
        "number": 1,
        "state": "open",
        "draft": draft,
        "user": {"login": author},
        "labels": [{"name": name} for name in labels],
        "head": {"ref": "feature/x", "sha": "sha-1", **repo},
        "base": {"ref": "main", **repo},
    }
    client.issue_events[1] = [
        {"event": "labeled", "label": {"name": name}, "actor": {"login": "octocat"}}
        for name in labels
    ]
    policy = ADMISSION_POLICIES[mode]
    result = check_pr_preflight(client, "org/repo", 1, replace(config, pr_admission=policy))
    outputs = {
        f"steps.preflight.outputs.{key}": str(value).lower() if isinstance(value, bool) else value
        for key, value in result.to_dict().items()
    }
    return {
        **outputs,
        "steps.preflight.outcome": "success",
        "steps.cfg.outputs.pr_admission_mode": mode,
        "vars.RF_CI_REVIEW_UNLABELED_PRS": "true",
        "steps.cfg.outputs.label_ai_pr": "ai-pr",
        "steps.cfg.outputs.label_review_pending": "ai-review-pending",
        "steps.cfg.outputs.is_bot_reviewer": "true",
        "steps.reviewer-gate.outputs.allowed": "true",
        "github.event.pull_request.labels.*.name": list(labels),
    }


def _caller_and_reusable_ifs(name: str) -> list[str]:
    docs = [
        _load_yaml_if_available(WORKFLOWS_DIR / name),
        _load_yaml_if_available(WORKFLOWS_DIR / CONVERTED_WORKFLOWS[name]),
        *(_example_template_doc(s, name) for s, names in TEMPLATE_SETS.items() if name in names),
    ]
    return [str(job["if"]) for doc in docs for job in doc["jobs"].values()]


@pytest.mark.parametrize(
    ("name", "event"),
    [
        ("pr-auto-review.yml", {"github.event.label.name": "ai-review-requested"}),
        ("address-feedback.yml", {"github.event.review.state": "changes_requested"}),
        ("pr-approved.yml", {"github.event.review.state": "approved"}),
    ],
)
def test_job_gates_for_prs_without_ai_pr(name: str, event: dict[str, str]) -> None:
    """W3 and W4 run the PR's own workflow files with secrets, so an admin must opt in."""
    values: dict[str, Any] = {
        "github.repository": "org/repo",
        "github.event.action": "labeled" if name == "pr-auto-review.yml" else "submitted",
        "github.event.pull_request.head.repo.full_name": "org/repo",
        "github.event.pull_request.labels.*.name": [],
        "github.event.pull_request.user.login": "octocat",
        "vars.RF_CI_REVIEW_UNLABELED_PRS": "true",
        **event,
    }
    labelled = {**values, "github.event.pull_request.labels.*.name": ["ai-pr"]}
    fork = {**values, "github.event.pull_request.head.repo.full_name": "attacker/repo"}
    other_event = {**values, **dict.fromkeys(event, "something-else")}
    for expression in _caller_and_reusable_ifs(name):
        assert _eval_if(expression, values)
        assert not _eval_if(expression, fork)
        assert not _eval_if(
            expression, {**fork, **{k: labelled[k] for k in labelled if "labels" in k}}
        )
        assert not _eval_if(expression, other_event)
        # W2 runs the default branch's workflow and lets preflight decide.
        from_pr = name != "pr-auto-review.yml"
        not_enabled = {"vars.RF_CI_REVIEW_UNLABELED_PRS": ""}
        assert _eval_if(expression, {**values, **not_enabled}) is not from_pr
        assert _eval_if(expression, {**labelled, **not_enabled})
        for bot in DEPENDENCY_BOT_LOGINS:
            author = {"github.event.pull_request.user.login": bot}
            assert _eval_if(expression, {**values, **author}) is not from_pr
            assert _eval_if(expression, {**labelled, **author})


def test_w5_gate_for_drafts_that_are_marked_ready() -> None:
    """REC-138. Like W3, this event runs the PR's own workflow file with secrets."""
    ready: dict[str, Any] = {
        "github.repository": "org/repo",
        "github.event.action": "ready_for_review",
        "github.event.pull_request.head.repo.full_name": "org/repo",
        "github.event.pull_request.labels.*.name": ["ai-pr"],
        "github.event.pull_request.user.login": "octocat",
    }
    unlabelled = {**ready, "github.event.pull_request.labels.*.name": ["bug"]}
    opted_in = {**unlabelled, "vars.RF_CI_REVIEW_UNLABELED_PRS": "true"}
    fork = {"github.event.pull_request.head.repo.full_name": "attacker/repo"}
    ci: dict[str, Any] = {
        "github.repository": "org/repo",
        "github.event.action": "completed",
        "github.event.workflow_run.event": "pull_request",
        "github.event.workflow_run.head_repository.full_name": "org/repo",
    }
    names = ("ci-review-gate.yml", "reusable-ci-review-gate.yml")
    for name in names:
        (job,) = _load_yaml_if_available(WORKFLOWS_DIR / name)["jobs"].values()

        def starts(
            values: dict[str, Any], expression: str = str(job["if"]), **changes: str
        ) -> bool:
            return _eval_if(expression, values | changes)

        assert starts(ready) and starts(opted_in) and not starts(unlabelled)
        assert not starts({**ready, **fork}) and not starts({**opted_in, **fork})
        for bot in DEPENDENCY_BOT_LOGINS:
            author = {"github.event.pull_request.user.login": bot}
            assert not starts({**opted_in, **author}) and starts({**ready, **author})
        for action in ("opened", "synchronize", "reopened", "labeled", "converted_to_draft"):
            assert not starts({**ready, "github.event.action": action})
        # The end of CI, as before. `[pr_admission]` decides about the label.
        assert starts(ci)
        assert not starts({**ci, "github.event.workflow_run.event": "push"})
        other = {"github.event.workflow_run.head_repository.full_name": "attacker/repo"}
        assert not starts({**ci, **other})


@pytest.mark.parametrize(
    ("event", "expected"),
    [
        (
            {
                "action": "completed",
                "workflow_run": {
                    "pull_requests": [{"number": 5}],
                    "head_sha": "sha-1",
                    "html_url": "https://github.com/run/1",
                    "workflow_id": 7,
                    "run_attempt": 2,
                },
            },
            ["false", "5", "sha-1", "https://github.com/run/1", "7", "2"],
        ),
        (
            {"action": "ready_for_review", "pull_request": {"number": 5, "head": {"sha": "x"}}},
            ["false", "5", "", "", "", ""],
        ),
        ({"action": "completed", "workflow_run": {"pull_requests": []}}, ["true"]),
    ],
)
def test_w5_reads_the_pr_from_either_event(
    tmp_path: Path, event: dict[str, Any], expected: list[str]
) -> None:
    (step,) = [s for s in _reusable_steps("reusable-ci-review-gate.yml") if s.get("id") == "pr"]
    (tmp_path / "event").write_text(json.dumps(event), encoding="utf-8")
    env = {
        "PATH": os.environ["PATH"],
        "GITHUB_EVENT_PATH": str(tmp_path / "event"),
        "GITHUB_OUTPUT": str(tmp_path / "out"),
    }
    subprocess.run(["bash", "-c", step["run"]], env=env, check=True)
    lines = (tmp_path / "out").read_text(encoding="utf-8").splitlines()
    names = ["skip", "pr_number", "run_sha", "run_url", "workflow_id", "run_attempt"]
    assert lines == [f"{k}={v}" for k, v in zip(names, expected, strict=False)]


def test_require_ai_pr_flag_is_gone() -> None:
    for path in WORKFLOWS_DIR.glob("*.yml"):
        assert "--require-ai-pr" not in path.read_text(encoding="utf-8"), path.name


def test_w2_refuses_a_mode_that_w3_and_w4_would_ignore(sample_config: Config) -> None:
    step = "Require the opt-in variable for modes that admit unlabeled PRs"
    names = [s.get("name") for s in _reusable_steps("reusable-pr-auto-review.yml")]
    assert names.index(step) < names.index("Consume trigger label")
    for mode in ADMISSION_POLICIES:
        values = _preflight_values(sample_config, mode, "ai-pr")
        assert step not in _steps_that_run("reusable-pr-auto-review.yml", values)
        values["vars.RF_CI_REVIEW_UNLABELED_PRS"] = ""
        ran = _steps_that_run("reusable-pr-auto-review.yml", values)
        assert (step in ran) is (mode != "label")


@pytest.mark.parametrize(
    "name",
    ["reusable-address-feedback.yml", "reusable-pr-approved.yml", "reusable-ci-review-gate.yml"],
)
@pytest.mark.parametrize("engine", ["current", "452cbcf", "v0.4.0", "f273e0f", "v0.2.1"])
def test_preflight_step_rejects_an_older_engine(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], name: str, engine: str
) -> None:
    """Otherwise W3 and W5 would silently stop fixing, and W4 would not enforce admission.

    The examples pinned f273e0f before v0.3.0. It has no `--after-ci-fix`, which argparse
    reports with exit code 2, as if the scan had found changes. W3 does not need it. W5 needs
    `--run-attempt`.
    """
    usage = "--pr PR"
    if engine == "current":
        for command in ("scan-protected-paths", "decide-ci-gate"):
            assert run_cli([command, "--help"]) == 0
        usage = capsys.readouterr().out
    elif engine == "v0.4.0":
        usage = "--after-ci-fix --run-sha"
    elif engine == "452cbcf":
        usage = "--after-ci-fix --run-sha --workflow-id --job-status"
    engine_output = "proceed=true" if engine == "v0.2.1" else "admitted=false\\nfixes_allowed=false"
    (step,) = [s for s in _reusable_steps(name) if s.get("id") == "preflight"]
    output = tmp_path / "out"
    stub = tmp_path / "rf-ci"
    stub.write_text(
        f'#!/bin/bash\nif [ "$2" = "--help" ]; then echo "$USAGE"; exit; fi\n'
        f'echo -e "{engine_output}" >> "{output}"\n',
        encoding="utf-8",
    )
    stub.chmod(0o755)
    env = {
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "RF_CI_CONFIG": "cfg",
        "GH_REPO": "org/repo",
        "PR_NUMBER": "1",
        "GITHUB_OUTPUT": str(output),
        "USAGE": usage,
    }
    result = subprocess.run(["bash", "-c", step["run"]], env=env, capture_output=True, text=True)
    accepted = (
        engine
        in {
            "reusable-address-feedback.yml": ("current", "452cbcf", "v0.4.0", "f273e0f"),
            "reusable-pr-approved.yml": ("current", "452cbcf", "v0.4.0"),
            "reusable-ci-review-gate.yml": ("current",),
        }[name]
    )
    assert (result.returncode == 0) is accepted
    assert ("set control-plane-ref" in result.stderr) is (result.returncode != 0)


@pytest.mark.parametrize(("fixes_allowed", "head"), [("true", "sha-1"), ("false", "sha-2")])
def test_w5_gate_step_passes_on_what_it_knows(
    tmp_path: Path, fixes_allowed: str, head: str
) -> None:
    """Without the first flag, re-running CI would review a review-only commit again."""
    (step,) = [
        s for s in _reusable_steps("reusable-ci-review-gate.yml") if s.get("id") == "gate-state"
    ]
    values = {
        "steps.preflight.outputs.fixes_allowed": fixes_allowed,
        "steps.preflight.outputs.head_sha": head,
        "steps.pr.outputs.run_sha": "sha-1",
        "steps.pr.outputs.run_url": "https://github.com/org/repo/actions/runs/1",
        "steps.pr.outputs.workflow_id": "7",
        "steps.pr.outputs.run_attempt": "1",
    }
    env = {
        key: values.get(str(expr).removeprefix("${{ ").removesuffix(" }}"), "x")
        for key, expr in step["env"].items()
    }
    log = tmp_path / "log"
    stub = tmp_path / "rf-ci"
    stub.write_text(f'#!/bin/bash\necho "$*" > "{log}"\n', encoding="utf-8")
    stub.chmod(0o755)
    env |= {
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "RF_CI_CONFIG": "cfg",
        "GITHUB_OUTPUT": str(tmp_path / "out"),
        "GITHUB_SERVER_URL": "https://github.com",
        "GH_REPO": "org/repo",
    }
    subprocess.run(["bash", "-c", step["run"]], env=env, check=True, capture_output=True)
    call = log.read_text(encoding="utf-8")
    assert f"--preflight-fixes-allowed {fixes_allowed}" in call
    assert "--run-sha sha-1 --workflow-id 7 --run-attempt 1" in call
    # REC-136: the agent and people must not be sent to the CI run of an older commit.
    url = {
        "sha-1": "https://github.com/org/repo/actions/runs/1",
        "sha-2": "https://github.com/org/repo/commit/sha-2/checks",
    }[head]
    assert (tmp_path / "out").read_text(encoding="utf-8") == f"run_url={url}\n"
    used = [
        s["env"]["RUN_URL"]
        for s in _reusable_steps("reusable-ci-review-gate.yml")
        if "RUN_URL" in (s.get("env") or {}) and s is not step and s.get("id") != "gate-state"
    ]
    assert used == ["${{ steps.gate-state.outputs.run_url }}"] * 4


def test_w2_red_ci_comment_promises_fixes_only_where_they_happen(tmp_path: Path) -> None:
    (step,) = [
        s
        for s in _reusable_steps("reusable-pr-auto-review.yml")
        if s.get("name") == "Handle non-green CI wait failure"
    ]
    assert step["env"]["FIXES_ALLOWED"] == "${{ steps.preflight.outputs.fixes_allowed }}"
    log = tmp_path / "log"
    stub = tmp_path / "gh"
    stub.write_text(f'#!/bin/bash\necho "$*" >> "{log}"\n', encoding="utf-8")
    stub.chmod(0o755)
    script = re.sub(r"\$\{\{ steps\.cfg\.outputs\.(\w+) \}\}", r"\1", step["run"])

    def calls(fixes_allowed: str) -> str:
        log.unlink(missing_ok=True)
        env = {
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "GH_REPO": "org/repo",
            "PR_NUMBER": "1",
            "FIXES_ALLOWED": fixes_allowed,
            "HAS_WORKER_APP": "true",
        }
        subprocess.run(["bash", "-c", script], env=env, check=True, capture_output=True)
        return log.read_text(encoding="utf-8")

    assert "will attempt remediation" in calls("true")
    assert "does not push fixes to this PR" in calls("false")
    # The label event tells W5 and W6 that a review is owed; the label must not stay.
    add = "issues/1/labels --method POST -f labels[]=label_review_pending"
    remove = "label_review_pending --method DELETE"
    assert -1 < calls("false").find(add) < calls("false").find(remove)
    assert add not in calls("true") and remove in calls("true")


def test_w2_requests_a_review_after_a_push_without_reporting_a_failure(tmp_path: Path) -> None:
    """REC-116: only a dead review leaves a budget marker and fails the run."""
    (step,) = [
        s
        for s in _reusable_steps("reusable-pr-auto-review.yml")
        if s.get("name") == "Verify final verdict and execute Tier 2 recovery"
    ]
    script = re.sub(r"\$\{\{ steps\.cfg\.outputs\.(\w+) \}\}", r"\1", step["run"])
    log = tmp_path / "log"

    def run(reason: str, marker: str) -> tuple[int, str]:
        log.unlink(missing_ok=True)
        decision = {"action": "retrigger", "reason": reason, "marker": marker}
        decision |= {"next_attempt": 1, "max_retries": 2}
        for name, body in (
            ("gh", f'echo "$GH_TOKEN: $*" >> "{log}"'),
            ("rf-ci", f"echo '{json.dumps(decision)}'"),
        ):
            stub = tmp_path / name
            stub.write_text(f"#!/bin/bash\n{body}\n", encoding="utf-8")
            stub.chmod(0o755)
        env = dict.fromkeys(step["env"], "x") | {
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "RF_CI_CONFIG": "cfg",
            "GH_REPO": "org/repo",
            "GH_TOKEN": "default",
            "RETRY_TOKEN": "app",
            "HAS_WORKER_APP": "true",
        }
        result = subprocess.run(["bash", "-c", script], env=env, check=False, capture_output=True)
        return result.returncode, log.read_text(encoding="utf-8")

    # GITHUB_TOKEN label events start no workflow, so this needs the app token.
    request = "app: api repos/org/repo/issues/x/labels --method POST -f labels[]="
    request += "label_review_requested"
    code, calls = run("head_moved", "")
    assert code == 0 and request in calls
    assert "New commits were pushed" in calls and "no verdict" not in calls
    code, calls = run("retrigger_whole_run", "<!-- ai-review-attempt -->")
    assert code == 1 and request in calls
    assert "<!-- ai-review-attempt -->" in calls and "(attempt 1/2)" in calls


ADMITTED_PRS = [
    pytest.param("label", ("ai-pr",), "octocat", True, id="label"),
    pytest.param("authors", (), "claude[bot]", True, id="authors"),
    pytest.param("same_repo", (), "octocat", False, id="same_repo-human"),
    pytest.param("same_repo", ("ai-pr",), "octocat", True, id="same_repo-opted-in"),
]


@pytest.mark.parametrize(("mode", "labels", "author", "fixes"), ADMITTED_PRS)
def test_admitted_pr_is_reviewed_and_approved_in_every_mode(
    sample_config: Config, mode: str, labels: tuple[str, ...], author: str, fixes: bool
) -> None:
    values = _preflight_values(sample_config, mode, *labels, author=author)
    green = {
        "steps.gate-state.outputs.process_ci": "true",
        "steps.ci.outputs.all_green": "true",
        "steps.wait-ci.outcome": "success",
        "steps.safety-net.outcome": "success",
        "steps.review-state.outputs.approval_fresh": "true",
    }
    w5 = _steps_that_run("reusable-ci-review-gate.yml", {**values, **green})
    request, explain = REQUEST_REVIEW, "Explain why this commit gets no second review"
    assert request in w5 and explain not in w5
    for verdict in ("already_approved", "awaiting_fix"):
        reviewed = {**values, **green, f"steps.gate-state.outputs.{verdict}": "true"}
        w5 = _steps_that_run("reusable-ci-review-gate.yml", reviewed)
        assert request not in w5 and explain in w5
    green["steps.gate-state.outputs.awaiting_fix"] = "true"
    green["steps.ci.outputs.all_green"] = "false"
    assert explain not in _steps_that_run("reusable-ci-review-gate.yml", {**values, **green})
    green["steps.ci.outputs.all_green"] = "true"
    w2 = _steps_that_run("reusable-pr-auto-review.yml", {**values, **green})
    assert {"Consume trigger label", "Mark review in progress"} <= w2
    w4 = _steps_that_run("reusable-pr-approved.yml", {**values, **green})
    assert "Apply ai-approved label when fresh and CI-green" in w4
    assert "Handle blocked or escalated preflight" not in w4


@pytest.mark.parametrize(("mode", "labels", "author", "fixes"), ADMITTED_PRS)
def test_w3_worker_only_touches_prs_that_opted_in(
    sample_config: Config, mode: str, labels: tuple[str, ...], author: str, fixes: bool
) -> None:
    values = _preflight_values(sample_config, mode, *labels, author=author)
    name = "reusable-address-feedback.yml"
    values |= {
        "github.event.review.user.login": "ci-reviewer[bot]",
        "steps.cfg.outputs.reviewer_login": "ci-reviewer[bot]",
        "steps.head-before.outcome": "success",
        "steps.worker.outcome": "success",
        "steps.safety-net.outcome": "success",
    }
    notice = "Leave review-only PR to its author"
    names = [str(s.get("name")) for s in _reusable_steps(name)]
    after_notice = set(names[names.index(notice) + 1 :])
    ran = _steps_that_run(name, values)
    assert "Clear pending review state" in ran
    assert (notice in ran) is not fixes
    if fixes:
        assert {
            "Checkout PR branch into isolated worktree",
            "Run worker agent to address feedback",
            "Reset control plane and rf-ci to origin state (post-agent tamper sweep)",
            "Safety net — scan live PR files for protected-path violations",
            "Decide no-op bot review round recovery",
        } <= ran
    else:
        assert not ran & after_notice

    # The round limit bounds the loop whoever pushes the fixes.
    values["steps.review-state.outputs.round_limit_reached"] = "true"
    ran = _steps_that_run(name, values)
    assert "Escalate if bot review round limit reached" in ran
    assert not ran & after_notice


@pytest.mark.parametrize(("mode", "labels", "author", "fixes"), ADMITTED_PRS)
def test_w5_worker_only_touches_prs_that_opted_in(
    sample_config: Config,
    tmp_path: Path,
    mode: str,
    labels: tuple[str, ...],
    author: str,
    fixes: bool,
) -> None:
    """Runs the real budget script; its outputs switch every later worker step."""
    values = _preflight_values(sample_config, mode, *labels, author=author)
    name = "reusable-ci-review-gate.yml"
    (budget,) = [s for s in _reusable_steps(name) if s.get("id") == "budget"]
    red = {
        "steps.gate-state.outputs.process_ci": "true",
        "steps.ci.outputs.all_green": "false",
        "steps.ci.outputs.any_failed": "true",
    }
    assert _eval_if(budget["if"], {**values, **red})
    allowed_expr = budget["env"]["FIXES_ALLOWED"].removeprefix("${{ ").removesuffix(" }}")

    log = tmp_path / "log"
    for tool in ("gh", "rf-ci"):
        stub = tmp_path / tool
        stub.write_text(f'#!/bin/bash\necho "{tool} $*" >> "{log}"\n', encoding="utf-8")
        stub.chmod(0o755)
    script = re.sub(r"\$\{\{ steps\.cfg\.outputs\.(\w+) \}\}", r"\1", budget["run"])
    env = {
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "GH_REPO": "org/repo",
        "PR_NUMBER": "1",
        "RF_CI_CONFIG": "cfg",
        "GITHUB_OUTPUT": "out",
        "FIXES_ALLOWED": values[allowed_expr],
    }
    subprocess.run(["bash", "-c", script], env=env, check=True, capture_output=True)
    calls = log.read_text(encoding="utf-8")
    assert "label_review_requested --method DELETE" in calls
    assert "label_review_pending --method DELETE" in calls
    assert ("decide-ci-budget" in calls) is fixes

    # With no budget outputs, nothing after the budget step may act on the PR.
    names = [s.get("name") for s in _reusable_steps(name)]
    after_budget = set(names[names.index(budget["name"]) + 1 :])
    assert not _steps_that_run(name, {**values, **red}) & after_budget
    ran = _steps_that_run(name, {**values, **red, "steps.budget.outputs.run_fix": "true"})
    assert "Run worker agent to fix failing CI" in ran


def test_w5_only_fixes_a_check_that_failed(sample_config: Config) -> None:
    name = "reusable-ci-review-gate.yml"
    names = [str(s.get("name")) for s in _reusable_steps(name)]
    evaluate = names.index("Evaluate required CI checks at head SHA")
    values = _preflight_values(sample_config, "label", "ai-pr")
    values["steps.gate-state.outputs.process_ci"] = "true"
    values["steps.safety-net.outcome"] = "success"

    def ran(all_green: str, any_failed: str) -> set[str]:
        ci = {
            "steps.ci.outputs.all_green": all_green,
            "steps.ci.outputs.any_failed": any_failed,
        }
        return _steps_that_run(name, {**values, **ci}) & set(names[evaluate + 1 :])

    explain = "Explain why unfinished checks get no CI fix"
    assert ran("false", "false") == {explain}
    assert ran("false", "true") == {"Decide CI remediation budget when a check failed"}
    assert ran("true", "false") == {SAFETY_NET, REQUEST_REVIEW}


def test_w5_requests_no_review_before_the_safety_net_passed(sample_config: Config) -> None:
    name = "reusable-ci-review-gate.yml"
    names = [s.get("name") for s in _reusable_steps(name)]
    assert names.index(SAFETY_NET) < names.index(REQUEST_REVIEW)
    values = {
        **_preflight_values(sample_config, "label", "ai-pr"),
        "steps.gate-state.outputs.process_ci": "true",
        "steps.ci.outputs.all_green": "true",
    }
    for outcome in ("failure", "cancelled", "skipped", ""):
        ran = _steps_that_run(name, {**values, "steps.safety-net.outcome": outcome})
        assert SAFETY_NET in ran and REQUEST_REVIEW not in ran
    # A review that something else requested does not make the scan unnecessary.
    values["steps.safety-net.outcome"] = "success"
    for label in ("has_pending", "has_requested"):
        ran = _steps_that_run(name, {**values, f"steps.gate-state.outputs.{label}": "true"})
        assert SAFETY_NET in ran and REQUEST_REVIEW not in ran
    # The scan's own `run_fix` switch comes from the budget step.
    (step,) = [s for s in _reusable_steps(name) if s.get("id") == "safety-net"]
    assert step["env"]["RUN_FIX"] == "${{ steps.budget.outputs.run_fix }}"
    # The flag only counts if github-actions[bot] posted it.
    assert step["env"]["GH_TOKEN"] == "${{ secrets.GITHUB_TOKEN }}"
    assert "continue-on-error" not in step


class _FakePr:
    """PR #1 for a step's real script: real `rf-ci` decisions, and a `gh` that keeps state."""

    def __init__(self, tmp_path: Path) -> None:
        self.dir = tmp_path
        self.comments: list[dict[str, Any]] = []
        # None makes the files request fail.
        self.files: list[str] | None = ["src/app.py"]
        self.failing = ""
        self.labels: list[str] = []
        self.clock = 0

    def comment(self, body: str, author: str = "github-actions[bot]") -> None:
        self.clock += 1
        self.comments.append(
            {
                "body": body,
                "user": {"login": author},
                "created_at": f"2026-12-29T03:00:{self.clock:02}Z",
            }
        )

    def run(self, workflow: str, name: str, **env: str) -> tuple[bool, list[str]]:
        """Returns whether the step passed, and what it did to the PR, in order."""
        (step,) = [s for s in _reusable_steps(workflow) if s.get("name") == name]
        script = re.sub(
            r"\$\{\{ steps\.cfg\.outputs\.(\w+) \}\}", lambda m: LABELS[m.group(1)], step["run"]
        )
        log = self.dir / "log"
        log.write_text("", encoding="utf-8")
        files = None if self.files is None else [{"filename": f} for f in self.files]
        payload = {"head": {"sha": "sha-1"}, "labels": [{"name": n} for n in self.labels]}
        stubs = {
            "rf-ci": f"""
import sys
sys.path[:0] = [{str(REPO_ROOT)!r}, {str(REPO_ROOT / "src")!r}]
from recursion_foundry_ci.cli import run_cli
from tests.conftest import FakeGitHubClient
command = sys.argv[5 if sys.argv[3] == "--github-output" else 3]
if command == "scan-protected-paths":
    client = FakeGitHubClient(comments={{1: {self.comments!r}}})
    if {files!r} is not None:
        client.pr_files[1] = {files!r}
    sys.exit(run_cli(sys.argv[1:], client=client))
if command != "evaluate-checks":
    print(command, file=open({str(log)!r}, "a"))
""",
            "gh": f"""
import json, subprocess, sys
args = " ".join(sys.argv[1:])
if "--jq" in args:
    print("read-pr", file=open({str(log)!r}, "a"))
    subprocess.run(["jq", "-r", sys.argv[-1]], input={json.dumps(payload)!r}, text=True, check=True)
elif "/labels --method POST" in args:
    if {self.failing!r} == "label":
        sys.exit(1)
    print("label", args.rsplit("labels[]=", 1)[1], file=open({str(log)!r}, "a"))
elif args.startswith("pr comment"):
    body = sys.stdin.read() if "--body-file -" in args else sys.argv[-1]
    print("comment", json.dumps(body), file=open({str(log)!r}, "a"))
""",
        }
        for tool, text in stubs.items():
            (self.dir / tool).write_text(f"#!{sys.executable}{text}", encoding="utf-8")
            (self.dir / tool).chmod(0o755)
        full_env = {
            **{key: key.lower() for key in step["env"]},
            "PATH": f"{self.dir}:{os.environ['PATH']}",
            "RF_CI_CONFIG": str(REPO_ROOT / ".agentic-ci.toml"),
            "GH_REPO": "org/repo",
            "GITHUB_OUTPUT": str(self.dir / "out"),
            "PR_NUMBER": "1",
            **env,
        }
        result = subprocess.run(
            ["bash", "-c", script], env=full_env, capture_output=True, text=True
        )
        actions = []
        for line in log.read_text(encoding="utf-8").splitlines():
            kind, _, rest = line.partition(" ")
            if kind == "comment":
                self.comment(json.loads(rest))
            if kind == "label":
                self.labels.append(rest)
            actions.append(line if kind == "label" else kind)
        return result.returncode == 0, actions

    def w5_scan(self, run_fix: str = "") -> tuple[bool, list[str]]:
        return self.run("reusable-ci-review-gate.yml", SAFETY_NET, RUN_FIX=run_fix)


FLAGGED = ["label needs-human", "comment", "tracker-mirror-outcome", "hitl-notify"]


def test_w5_scans_a_fix_whose_own_run_was_cancelled(tmp_path: Path) -> None:
    """REC-126: the worker's commit turned green first, and the next run cancelled its run."""
    pr = _FakePr(tmp_path)
    pr.comment(f"{MARKER_TEST_FIX_ATTEMPT}\nStarting automated CI remediation")
    pr.files = ["src/app.py", ".opencode/agents/worker.md"]
    assert pr.w5_scan() == (False, FLAGGED)
    text = pr.comments[-1]["body"]
    assert (
        "during CI remediation:\n```\n.opencode/agents/worker.md\n```\nMarked `needs-human`" in text
    )
    # Somebody looked and removed needs-human: every later green CI run goes on.
    assert pr.w5_scan() == (True, [])
    assert pr.w5_scan() == (True, [])
    # The next fix may have changed more.
    pr.comment(f"{MARKER_TEST_FIX_ATTEMPT}\nStarting automated CI remediation")
    assert pr.w5_scan() == (False, FLAGGED)
    assert pr.w5_scan() == (True, [])


def test_w5_keeps_scanning_after_a_clean_scan(tmp_path: Path) -> None:
    pr = _FakePr(tmp_path)
    pr.comment(MARKER_TEST_FIX_ATTEMPT)
    assert pr.w5_scan() == (True, [])
    pr.files = [".agentic-ci.toml"]
    assert pr.w5_scan() == (False, FLAGGED)


def test_w5_scan_fails_closed(tmp_path: Path) -> None:
    pr = _FakePr(tmp_path)
    pr.comment(MARKER_TEST_FIX_ATTEMPT)
    pr.files = None
    assert pr.w5_scan() == (False, [])
    # Without the label, no comment may claim that a person was asked.
    pr.files, pr.failing = [".agentic-ci.toml"], "label"
    assert pr.w5_scan() == (False, [])
    pr.failing = ""
    assert pr.w5_scan() == (False, FLAGGED)


def test_w5_does_not_scan_a_pr_without_a_fix(tmp_path: Path) -> None:
    pr = _FakePr(tmp_path)
    # Listing the files would fail.
    pr.files = None
    assert pr.w5_scan() == (True, [])
    # The run that made the fix scans, whatever the comments say.
    pr.files = [".github/workflows/ci.yml"]
    assert pr.w5_scan() == (True, [])
    assert pr.w5_scan(run_fix="true") == (False, FLAGGED)


def test_w5_does_not_rely_on_a_flag_from_w3(tmp_path: Path) -> None:
    """W3 can flag the PR while a W5 worker is running, which may push more after that."""
    pr = _FakePr(tmp_path)
    pr.comment(MARKER_TEST_FIX_ATTEMPT)
    pr.files = [".opencode/agents/worker.md"]
    passed, actions = pr.run("reusable-address-feedback.yml", SAFETY_NET)
    assert not passed and "label needs-human" in actions
    assert pr.w5_scan() == (False, FLAGGED)
    assert pr.w5_scan() == (True, [])


def test_w4_does_not_approve_an_unscanned_ci_fix(tmp_path: Path) -> None:
    pr = _FakePr(tmp_path)

    def approve() -> tuple[bool, list[str]]:
        name = "Apply ai-approved label when fresh and CI-green"
        return pr.run("reusable-pr-approved.yml", name, REVIEW_COMMIT_ID="sha-1")

    # The PR is read after the scan: a commit pushed in between must not be approved.
    approved = (True, ["read-pr", "label ai-approved", "comment", "tracker-mirror-outcome"])
    pr.files = [".opencode/agents/worker.md"]
    assert approve() == approved
    pr.comment(MARKER_TEST_FIX_ATTEMPT)
    assert approve() == (False, ["comment"])
    assert "W5 has worked on this PR" in pr.comments[-1]["body"]
    # A failed scan says nothing about W5. The job's failure step comments.
    pr.files = None
    assert approve() == (False, [])
    pr.files = ["src/app.py"]
    assert approve() == approved
    pr.files = [".opencode/agents/worker.md"]
    # W5 can flag the PR after W4's preflight.
    assert pr.w5_scan() == (False, FLAGGED)
    assert approve() == (False, ["read-pr"])
    pr.labels.remove("needs-human")
    # GitHub keeps the name of a label that existed in another case.
    pr.labels.append("Needs-Human")
    assert approve() == (False, ["read-pr"])
    pr.labels.remove("Needs-Human")
    assert approve() == approved


def _checks_json(all_green: bool, any_failed: bool) -> str:
    return json.dumps({"all_green": all_green, "any_failed": any_failed})


@pytest.mark.parametrize(
    ("checks", "exit_code", "pr", "gh_exit_code", "actions", "succeeds"),
    [
        pytest.param(_checks_json(True, False), 0, {}, 0, [], True, id="green"),
        pytest.param(_checks_json(False, True), 1, {}, 0, [], True, id="red"),
        pytest.param(_checks_json(False, False), 1, {}, 0, ["wait"], True, id="unfinished"),
        pytest.param("", 2, {}, 0, [], False, id="outage"),
        # The run for an older commit does the work of the one it may have replaced, unless
        # its workflow has yet to end for the head.
        pytest.param(
            _checks_json(False, False), 1, {"run": "old"}, 0, ["wait"], True, id="outdated-run"
        ),
        pytest.param(
            _checks_json(False, False),
            1,
            {"run": "old", "ci": "in_progress"},
            0,
            [],
            True,
            id="outdated-run-too-early",
        ),
        pytest.param(_checks_json(False, False), 1, {"labels": []}, 0, [], True, id="not-admitted"),
        pytest.param(
            _checks_json(False, False),
            1,
            {"labels": ["ai-pr", "ai-approved"], "approved": "old"},
            0,
            ["clear", "wait"],
            True,
            id="stale-approval",
        ),
        pytest.param(
            _checks_json(False, False),
            1,
            {"labels": ["ai-pr", "ai-approved"], "approved": "sha-1"},
            0,
            [],
            True,
            id="valid-approval",
        ),
        pytest.param(
            _checks_json(False, False),
            1,
            {"labels": ["ai-pr", "ai-approved", "needs-human"], "approved": "old"},
            0,
            [],
            True,
            id="needs-human",
        ),
        # A draft that is marked ready: no CI run started W5. The approval is of exactly the
        # head, although a wrong clock dates the commit later.
        pytest.param(
            _checks_json(False, False),
            1,
            {
                "labels": ["ai-pr", "ai-approved"],
                "approved": "sha-1",
                "at": "2026-10-01T00:30:00Z",
                "run": "",
                "workflow": "",
                "attempt": "",
            },
            0,
            [],
            True,
            id="ready-and-approved",
        ),
        # The same, but a first CI run of the head ended after its review.
        pytest.param(
            _checks_json(False, False),
            1,
            {
                "labels": ["ai-pr", "ai-approved"],
                "approved": "sha-1",
                "at": "2026-10-01T00:30:00Z",
                "run": "sha-1",
            },
            0,
            [],
            True,
            id="late-ci-and-approved",
        ),
        # The label must not stay on during the wait. The clearing step tries again.
        pytest.param(
            _checks_json(False, False),
            1,
            {"labels": ["ai-pr", "ai-approved"], "approved": "old"},
            1,
            ["clear"],
            False,
            id="label-not-cleared",
        ),
    ],
)
def test_w5_waits_for_unfinished_checks_before_it_reads_the_pr(
    tmp_path: Path,
    checks: str,
    exit_code: int,
    pr: dict[str, Any],
    gh_exit_code: int,
    actions: list[str],
    succeeds: bool,
) -> None:
    steps = _reusable_steps("reusable-ci-review-gate.yml")
    names = [str(s.get("name")) for s in steps]
    step = steps[names.index("Wait for required checks that are still running")]
    # The head and labels may change during the wait, so everything else comes after it.
    ids = [s.get("id") for s in steps]
    assert ids.index("pr") < steps.index(step) < ids.index("preflight") < ids.index("ci")
    assert not _eval_if(step["if"], {"steps.pr.outputs.skip": "true"})
    assert _eval_if(step["if"], {"steps.pr.outputs.skip": "false"})
    # An API error or a long poll timeout must not skip the steps below.
    assert step["continue-on-error"] is True
    preflight_env = steps[ids.index("preflight")]["env"]
    assert step["env"] == {
        **preflight_env,
        "RUN_SHA": "${{ steps.pr.outputs.run_sha }}",
        "WORKFLOW_ID": "${{ steps.pr.outputs.workflow_id }}",
        "RUN_ATTEMPT": "${{ steps.pr.outputs.run_attempt }}",
        "LABEL_APPROVED": "${{ steps.cfg.outputs.label_approved }}",
    }

    # The checks and `gh` are stubs. The preflight and the gate decision are the real ones.
    reviewer = load_config(REPO_ROOT / ".agentic-ci.toml").bots.reviewer_login
    review = {
        "id": 1,
        "user": {"login": reviewer},
        "state": "APPROVED",
        "commit_id": pr.get("approved"),
        "submitted_at": pr.get("at", "2026-10-01T02:00:00Z"),
    }
    head = {"ref": "feature/x", "sha": "sha-1", "repo": {"full_name": "org/repo"}}
    ci_run = {"workflow_id": 7, "event": "pull_request", "status": pr.get("ci", "completed")}
    pull = {
        "number": 1,
        "state": "open",
        "user": {"login": "octocat"},
        "labels": [{"name": name} for name in pr.get("labels", ["ai-pr"])],
        "head": head,
        "base": {"ref": "main", "repo": {"full_name": "org/repo"}},
    }
    log = tmp_path / "log"
    stubs = {
        "rf-ci": f"""#!{sys.executable}
import sys
sys.path[:0] = [{str(REPO_ROOT)!r}, {str(REPO_ROOT / "src")!r}]
from recursion_foundry_ci.cli import run_cli
from tests.conftest import FakeGitHubClient
if "evaluate-checks" in sys.argv:
    print(*sys.argv[1:], file=open({str(log)!r}, "a"))
    print({checks!r})
    sys.exit({exit_code})
client = FakeGitHubClient()
client.prs[1] = {pull!r}
client.reviews[1] = {[review] if "approved" in pr else []!r}
client.commits["sha-1"] = {{"commit": {{"committer": {{"date": "2026-10-01T01:00:00Z"}}}}}}
client.workflow_runs_by_sha["sha-1"] = [{ci_run!r}]
sys.exit(run_cli(sys.argv[1:], client=client))
""",
        "gh": f"""#!/bin/bash
if [ "$*" = "api repos/org/repo/pulls/1 --jq .head.sha" ]; then echo sha-1; exit; fi
echo "$*" >> "{log}"
exit {gh_exit_code}
""",
    }
    for name, text in stubs.items():
        (tmp_path / name).write_text(text, encoding="utf-8")
        (tmp_path / name).chmod(0o755)
    config = str(REPO_ROOT / ".agentic-ci.toml")
    env = dict.fromkeys(step["env"], "x") | {
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "RF_CI_CONFIG": config,
        "GH_REPO": "org/repo",
        "PR_NUMBER": "1",
        "RUN_SHA": pr.get("run", "sha-1"),
        "WORKFLOW_ID": pr.get("workflow", "7"),
        "RUN_ATTEMPT": pr.get("attempt", "1"),
        "LABEL_APPROVED": "ai-approved",
    }
    result = subprocess.run(["bash", "-c", step["run"]], env=env, capture_output=True, text=True)
    assert (result.returncode == 0) is succeeds, result.stderr
    evaluate = f"--config {config} evaluate-checks --repo org/repo --ref sha-1"
    calls = {
        "clear": "api repos/org/repo/issues/1/labels/ai-approved --method DELETE",
        "wait": f"{evaluate} --wait --pr 1",
    }
    assert log.read_text(encoding="utf-8").splitlines() == [
        evaluate,
        *(calls[action] for action in actions),
    ]


def test_w5_job_has_time_for_the_wait_and_the_worker() -> None:
    (job,) = _load_yaml_if_available(WORKFLOWS_DIR / "reusable-ci-review-gate.yml")["jobs"].values()
    steps = {s.get("name"): s for s in job["steps"]}
    wait = steps["Wait for required checks that are still running"]["timeout-minutes"]
    worker = steps["Run worker agent to fix failing CI"]["timeout-minutes"]
    # The step limit must not cut off the default poll timeout.
    assert wait * 60 > ChecksConfig().poll_timeout_seconds
    assert job["timeout-minutes"] >= wait + worker + 30


@pytest.mark.parametrize(
    ("mode", "labels", "draft"),
    [
        ("label", ("ai-review-requested", "ai-review-pending"), False),
        ("same_repo", ("ai-review-requested",), True),
        ("same_repo", ("ai-review-requested", "needs-human"), False),
        ("same_repo", ("ai-review-requested", "ai-approved"), False),
    ],
)
def test_rejected_pr_keeps_no_review_label(
    sample_config: Config, mode: str, labels: tuple[str, ...], draft: bool
) -> None:
    values = _preflight_values(sample_config, mode, *labels, draft=draft)
    assert values["steps.preflight.outputs.proceed"] == "false"
    ran = _steps_that_run("reusable-pr-auto-review.yml", values)
    assert "Consume trigger label" in ran
    assert not {"Mark review in progress", "Escalate when PR conflicts with base branch"} & ran
    assert "Clear pending review state" in _steps_that_run("reusable-address-feedback.yml", values)
    # A failed preflight says nothing about the PR.
    crashed = {"steps.preflight.outcome": "failure", "steps.reviewer-gate.outputs.allowed": "true"}
    assert "Consume trigger label" not in _steps_that_run("reusable-pr-auto-review.yml", crashed)
    assert "Clear pending review state" not in _steps_that_run(
        "reusable-address-feedback.yml", crashed
    )


@pytest.mark.parametrize(
    ("mode", "event_labels", "live_labels", "draft", "dismissed"),
    [
        # Never in the loop: someone used the reviewer App directly.
        ("label", (), (), False, False),
        ("same_repo", (), (), True, False),
        # Left the loop during the review.
        ("label", ("ai-pr", "ai-review-pending"), (), False, True),
        ("label", ("ai-pr",), (), False, True),
        ("same_repo", ("ai-review-pending",), (), True, True),
        ("same_repo", (), ("needs-human",), False, True),
    ],
)
def test_w4_dismisses_only_approvals_from_the_loop(
    sample_config: Config,
    mode: str,
    event_labels: tuple[str, ...],
    live_labels: tuple[str, ...],
    draft: bool,
    dismissed: bool,
) -> None:
    values = _preflight_values(sample_config, mode, *live_labels, draft=draft)
    values["github.event.pull_request.labels.*.name"] = list(event_labels)
    ran = _steps_that_run("reusable-pr-approved.yml", values)
    assert ("Handle blocked or escalated preflight" in ran) is dismissed
    assert "Apply ai-approved label when fresh and CI-green" not in ran


@pytest.mark.parametrize("dry_run", [False, True])
def test_w6_summary_lists_flagged_and_already_explained_prs(tmp_path: Path, dry_run: bool) -> None:
    (scan,) = [
        s for s in _reusable_steps("reusable-ai-review-watchdog.yml") if s.get("id") == "scan"
    ]
    script = scan["run"].split("<<'PY'\n", 1)[1].rsplit("PY", 1)[0]

    def summary(flagged: list[int], quiet: list[int]) -> str:
        candidates = [{"pr_number": n, "stuck": True, "should_notify": True} for n in flagged]
        candidates += [{"pr_number": n, "stuck": True, "should_notify": False} for n in quiet]
        candidates.append(
            {"pr_number": 98, "stuck": False, "reason": "waiting_for_author"},
        )
        candidates.append({"pr_number": 97, "stuck": False, "reason": "waiting_without_w3"})
        candidates.append({"pr_number": 99, "stuck": False, "reason": "latest_verdict:APPROVED"})
        report = {
            "dry_run": dry_run,
            "scanned": len(candidates),
            "flagged_prs": flagged,
            "candidates": candidates,
        }
        return subprocess.run(
            [sys.executable, "-c", script, json.dumps(report)],
            check=True,
            capture_output=True,
            text=True,
        ).stdout

    nothing = "No PR matched the stuck signature"
    flag, add = ("Would flag", "Would re-add") if dry_run else ("Flagged", "Re-added")
    text = summary([1], [2, 3])
    assert "- PRs checked: 6\n" in text
    assert "- Waiting for their author: #98, #97\n" in text
    assert f"- {flag}: #1\n" in text
    assert f"- {add} the needs-human label" in text and "): #2, #3\n" in text
    assert nothing not in text
    assert nothing not in summary([], [2])
    assert nothing in summary([], [])


# ---------------------------------------------------------------------------
# Review-only install: W2, W4 and W6 with only the Reviewer App (REC-110)
# ---------------------------------------------------------------------------

LABELS = {
    "label_review_requested": "ai-review-requested",
    "label_review_pending": "ai-review-pending",
    "label_approved": "ai-approved",
    "label_needs_human": "needs-human",
}


def _run_step(
    tmp_path: Path, workflow: str, name: str, rf_ci: str = "{}", code: int = 0, **env: str
) -> list[str]:
    """Run a step's real script; `rf-ci` prints `rf_ci`. Returns the `gh` and `rf-ci` calls."""
    (step,) = [s for s in _reusable_steps(workflow) if s.get("name") == name]
    script = re.sub(
        r"\$\{\{ steps\.cfg\.outputs\.(\w+) \}\}", lambda m: LABELS[m.group(1)], step["run"]
    )
    log = tmp_path / "log"
    log.write_text("", encoding="utf-8")
    (tmp_path / "rf-ci.out").write_text(rf_ci, encoding="utf-8")
    for tool, body in (
        # The live head, for the check just before ai-approved is added.
        ("gh", 'case "$*" in *".head.sha"*) echo sha-1;; esac'),
        ("rf-ci", f'cat "{tmp_path}/rf-ci.out"'),
    ):
        stub = tmp_path / tool
        stub.write_text(
            f'#!/bin/bash\nprintf "%s\\0" "$GH_TOKEN {tool} $*" >> "{log}"\n{body}\n',
            encoding="utf-8",
        )
        stub.chmod(0o755)
    full_env = {
        **{key: key.lower() for key in step["env"]},
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "RF_CI_CONFIG": "cfg",
        "GH_REPO": "org/repo",
        "GITHUB_OUTPUT": str(tmp_path / "out"),
        "GH_TOKEN": "github",
        "PR_NUMBER": "1",
        **env,
    }
    result = subprocess.run(["bash", "-c", script], env=full_env, capture_output=True, text=True)
    assert result.returncode == code, result.stderr
    return log.read_text(encoding="utf-8").split("\0")[:-1]


def _comments(calls: list[str]) -> str:
    return "\n".join(c for c in calls if " gh pr comment " in c)


def _added(calls: list[str]) -> list[str]:
    """`<token> <label>` for every label added."""
    return [
        f"{c.split()[0]} {c.rsplit('labels[]=', 1)[1]}"
        for c in calls
        if "/labels --method POST" in c
    ]


def _removed(calls: list[str]) -> set[str]:
    return {c.split("/labels/")[1].split()[0] for c in calls if "--method DELETE" in c}


@pytest.mark.parametrize("name", ["reusable-pr-auto-review.yml", "reusable-pr-approved.yml"])
def test_worker_app_detection_reads_only_the_key(name: str) -> None:
    doc = _load_yaml_if_available(WORKFLOWS_DIR / name)
    assert _rf_ci_job(doc)["env"]["HAS_WORKER_APP"] == "${{ secrets.WORKER_APP_PRIVATE_KEY != '' }}"
    secrets = (doc[True] if True in doc else doc["on"])["workflow_call"]["secrets"]
    assert [k for k, v in secrets.items() if v["required"]] == ["REVIEWER_APP_PRIVATE_KEY"]


@pytest.mark.parametrize("has_app", ["true", "false"])
@pytest.mark.parametrize("fresh", ["true", "false"])
def test_app_tokens_are_minted_only_with_a_worker_app(
    sample_config: Config, has_app: str, fresh: str
) -> None:
    values = {
        **_preflight_values(sample_config, "label", "ai-pr"),
        "env.HAS_WORKER_APP": has_app,
        "steps.review-state.outputs.approval_fresh": fresh,
        "steps.ci.outputs.all_green": "true",
        "steps.wait-ci.outcome": "success",
        "steps.tier1.outputs.action": "escalate",
    }
    w4 = _steps_that_run("reusable-pr-approved.yml", values)
    w2 = _steps_that_run("reusable-pr-auto-review.yml", values)
    assert ("Mint scoped label token for triggering label writes" in w4) is (has_app == "true")
    assert ("Mint scoped retry token for Tier 2 label re-trigger" in w2) is (has_app == "true")
    assert ("Clear outdated ai-approved label (no Worker App)" in w2) is (has_app != "true")
    # The reviewer token, which dismisses outdated approvals, is always needed.
    assert "Mint scoped reviewer token for approval verification and dismissal" in w4
    assert ("Apply ai-approved label when fresh and CI-green" in w4) is (fresh == "true")
    assert ("Handle stale approval (head moved since review)" in w4) is (fresh != "true")


@pytest.mark.parametrize(("minted", "used"), [("worker", "worker"), ("", "github")])
def test_w4_adds_ai_approved_with_the_best_token_available(
    tmp_path: Path, minted: str, used: str
) -> None:
    name = "Apply ai-approved label when fresh and CI-green"
    (step,) = [s for s in _reusable_steps("reusable-pr-approved.yml") if s.get("name") == name]
    tokens = {"steps.label-token.outputs.token": minted, "secrets.GITHUB_TOKEN": "github"}
    options = step["env"]["LABEL_TOKEN"].removeprefix("${{ ").removesuffix(" }}").split(" || ")
    label_token = next(tokens[o] for o in options if tokens[o])
    calls = _run_step(
        tmp_path,
        "reusable-pr-approved.yml",
        name,
        LABEL_TOKEN=label_token,
        REVIEW_COMMIT_ID="sha-1",
    )
    assert _added(calls) == [f"{used} ai-approved"]


def test_w4_outdated_approval_without_worker_app(tmp_path: Path) -> None:
    def run(has_app: str, green: str) -> list[str]:
        return _run_step(
            tmp_path,
            "reusable-pr-approved.yml",
            "Handle stale approval (head moved since review)",
            HAS_WORKER_APP=has_app,
            ALL_GREEN=green,
        )

    for green in ("true", "false"):
        calls = run("false", green)
        assert any(c.startswith("reviewer_token gh api") and "/dismissals" in c for c in calls)
        assert _removed(calls) == {"ai-review-pending", "ai-review-requested", "ai-approved"}
        # Not needs-human either: the push may have started a review already.
        assert _added(calls) == []
        text = _comments(calls)
        assert "older commit" in text and "add `ai-review-requested`" in text and "W5" not in text

        with_app = run("true", green)
        assert "Automated reviewer approved an older commit. Dismissing stale" in _comments(
            with_app
        )
        assert "W5 will re-request review" in _comments(with_app) or green == "true"
        assert _added(with_app) == (["label_token ai-review-requested"] if green == "true" else [])


@pytest.mark.parametrize(
    ("name", "worker_text"),
    [
        ("Auto-dismiss bot approval on job failure", "W5 will re-request review after the next"),
        ("Reject approval when CI is not green", "ci_details"),
    ],
)
def test_w4_says_how_to_get_a_new_review_without_w5(
    tmp_path: Path, name: str, worker_text: str
) -> None:
    def text(has_app: str) -> str:
        return _comments(
            _run_step(tmp_path, "reusable-pr-approved.yml", name, HAS_WORKER_APP=has_app)
        )

    assert "`ai-review-requested`" in text("false") and "W5" not in text("false")
    assert worker_text in text("true") and "ai-review-requested" not in text("true")


FINAL_STEP = "Verify final verdict and execute Tier 2 recovery"


def _decision(**changes: Any) -> str:
    options: dict[str, Any] = {
        "has_verdict": False,
        "primary_exit_code": 0,
        "in_job_retry_attempted": True,
        "comments": [],
        "max_retries": 2,
        "retry_token_available": False,
    }
    return json.dumps(decide_no_verdict_recovery(**{**options, **changes}).to_dict())


def test_w2_escalates_a_dead_review_without_worker_app(tmp_path: Path) -> None:
    def run(has_app: str, token: str, code: int, **changes: Any) -> list[str]:
        decision = _decision(has_worker_app=has_app == "true", **changes)
        env = {"HAS_WORKER_APP": has_app, "RETRY_TOKEN": token, "HEAD_SHA": "sha-1"}
        env["AGENT_ERROR"] = ""
        return _run_step(tmp_path, "reusable-pr-auto-review.yml", FINAL_STEP, decision, code, **env)

    calls = run("false", "", 1)
    assert any("decide-no-verdict" in c and "--no-worker-app" in c for c in calls)
    assert _added(calls) == ["github needs-human"]
    assert any("hitl-notify" in c for c in calls)
    assert any("tracker-mirror-outcome" in c and "--outcome needs-human" in c for c in calls)
    assert "<!-- ai-review-escalated -->" in _comments(calls)
    assert "add `ai-review-requested`" in _comments(calls)
    # No automatic whole-run retry happened.
    assert not any("retries" in c for c in calls)

    # With the App, the texts still name the used-up budget.
    spent = [{"body": "<!-- ai-review-attempt -->", "user": {"login": "github-actions[bot]"}}] * 2
    calls = run("true", "app", 1, comments=spent)
    assert not any("--no-worker-app" in c for c in calls)
    assert _added(calls) == ["github needs-human"]
    assert (
        "no verdict for `sha-1` after 2 retries. Please take over review manually.\n\nRun:"
        in _comments(calls)
    )
    assert sum("no verdict after 2 retries" in c for c in calls) == 2
    # The key is set but no token could be minted.
    calls = run("true", "", 1)
    assert _added(calls) == [] and _comments(calls) == ""


NO_MODEL = "No model is set. Set `AGENT_MODEL` to `litellm/<model>`."


@pytest.mark.parametrize("has_app", ["true", "false"])
def test_w2_escalates_a_missing_model_at_once(tmp_path: Path, has_app: str) -> None:
    """Another run would fail the same way, and use up a retry."""
    calls = _run_step(
        tmp_path,
        "reusable-pr-auto-review.yml",
        FINAL_STEP,
        # What `rf-ci` decides for --no-worker-app.
        _decision(has_worker_app=False, primary_exit_code=1),
        code=1,
        HAS_WORKER_APP=has_app,
        RETRY_TOKEN="app",
        HEAD_SHA="sha-1",
        AGENT_ERROR=NO_MODEL,
    )
    assert any("decide-no-verdict" in c and "--no-worker-app" in c for c in calls)
    assert _added(calls) == ["github needs-human"]
    assert f"no verdict for `sha-1`. {NO_MODEL} Please review it yourself." in _comments(calls)
    assert "add `ai-review-requested`" in _comments(calls)
    assert "ai-review-attempt" not in _comments(calls)


@pytest.mark.parametrize(
    ("workflow", "name", "rf_ci", "before", "after"),
    [
        (
            "reusable-issue-to-pr.yml",
            "Notify human on worker failure",
            "{}",
            "(run: run_url). ",
            "Marked `needs-human`.",
        ),
        (
            "reusable-address-feedback.yml",
            "Notify human on worker failure",
            "{}",
            "(run: run_url). ",
            "Marked `needs-human`.",
        ),
        (
            "reusable-ci-review-gate.yml",
            "Escalate when CI remediation failed or pushed no commits",
            '{"escalate": true, "already_escalated": false, "marker": "m"}',
            "on this attempt. ",
            "Please take over",
        ),
    ],
)
def test_worker_failures_name_a_missing_model(
    tmp_path: Path, workflow: str, name: str, rf_ci: str, before: str, after: str
) -> None:
    for error, text in ((NO_MODEL, f"{NO_MODEL} "), ("", "")):
        calls = _run_step(tmp_path, workflow, name, rf_ci, AGENT_ERROR=error)
        assert any(f"{before}{text}{after}" in c for c in calls if "comment" in c)


@pytest.mark.parametrize(
    ("workflow", "agent", "name"),
    [
        ("reusable-pr-auto-review.yml", "reviewer", FINAL_STEP),
        ("reusable-issue-to-pr.yml", "worker", "Notify human on worker failure"),
        ("reusable-address-feedback.yml", "worker", "Notify human on worker failure"),
        (
            "reusable-ci-review-gate.yml",
            "worker",
            "Escalate when CI remediation failed or pushed no commits",
        ),
    ],
)
def test_escalations_read_the_error_of_the_agent_step(workflow: str, agent: str, name: str) -> None:
    steps = _reusable_steps(workflow)
    (escalate,) = [s for s in steps if s.get("name") == name]
    assert escalate["env"]["AGENT_ERROR"] == f"${{{{ steps.{agent}.outputs.error }}}}"
    (run,) = [s for s in steps if s.get("id") == agent]
    assert run["uses"].endswith("/run-agent")


def test_w2_push_during_review_without_worker_app_is_no_failure(tmp_path: Path) -> None:
    decision = _decision(has_worker_app=False, head_moved=True)
    env = {"HAS_WORKER_APP": "false", "RETRY_TOKEN": "", "HEAD_SHA": "sha-old"}
    calls = _run_step(tmp_path, "reusable-pr-auto-review.yml", FINAL_STEP, decision, **env)
    assert _added(calls) == [] and _removed(calls) == {"ai-review-pending"}
    assert "New commits were pushed" in _comments(calls)
    assert "add `ai-review-requested`" in _comments(calls)
    # A PR that left the loop needs no advice.
    decision = _decision(has_worker_app=False, blocked_by="not_open")
    calls = _run_step(tmp_path, "reusable-pr-auto-review.yml", FINAL_STEP, decision, **env)
    assert _comments(calls) == ""


@pytest.mark.parametrize("fixes_allowed", ["true", "false"])
def test_w2_red_ci_without_worker_app_leaves_a_trace_and_no_promise(
    tmp_path: Path, fixes_allowed: str
) -> None:
    calls = _run_step(
        tmp_path,
        "reusable-pr-auto-review.yml",
        "Handle non-green CI wait failure",
        HAS_WORKER_APP="false",
        FIXES_ALLOWED=fixes_allowed,
    )
    # W6 reads the label event; the label itself must not stay.
    assert _added(calls) == ["github ai-review-pending"]
    assert _removed(calls) == {"ai-review-pending"}
    assert "--method DELETE" in calls[1] and "W5" not in _comments(calls)
    assert "add `ai-review-requested`" in _comments(calls)


@pytest.mark.parametrize("stale", [True, False])
def test_w2_reviews_commits_pushed_after_an_approval_without_w5(
    tmp_path: Path, sample_config: Config, stale: bool
) -> None:
    """W2's preflight rejects a PR with ai-approved, and nothing else would remove it."""
    clear = "Clear outdated ai-approved label (no Worker App)"
    names = [s.get("name") for s in _reusable_steps("reusable-pr-auto-review.yml")]
    preflight = "Live-API PR preflight guard (fork & terminal-label gate)"
    assert names.index("Validate trusted config") < names.index(clear) < names.index(preflight)
    values = _preflight_values(sample_config, "label", "ai-pr", "ai-approved")
    assert values["steps.preflight.outputs.proceed"] == "false"

    state = json.dumps({"approved_label_stale": stale})
    calls = _run_step(tmp_path, "reusable-pr-auto-review.yml", clear, state)
    assert "--check-stale-approved" in calls[0]
    assert _removed(calls) == ({"ai-approved"} if stale else set())


@pytest.mark.parametrize("has_app", ["true", "false"])
def test_w2_tells_both_decisions_about_a_missing_worker_app(tmp_path: Path, has_app: str) -> None:
    """Otherwise Tier 1 pays for a second review after W4 dismissed the first one."""
    calls = _run_step(
        tmp_path,
        "reusable-pr-auto-review.yml",
        "Evaluate Tier 1 no-verdict recovery decision",
        HAS_WORKER_APP=has_app,
    )
    (call,) = calls
    assert "--after-review-id baseline_review_id" in call
    assert ("--no-worker-app" in call) is (has_app == "false")


def test_w2_stays_quiet_when_w4_dismissed_the_verdict(tmp_path: Path) -> None:
    decision = _decision(has_worker_app=False, blocked_by="verdict_dismissed")
    env = {"HAS_WORKER_APP": "false", "RETRY_TOKEN": "", "HEAD_SHA": "sha-1"}
    calls = _run_step(tmp_path, "reusable-pr-auto-review.yml", FINAL_STEP, decision, **env)
    assert _added(calls) == [] and _comments(calls) == ""


ROUND_LIMIT_STEP = "Stop automatic reviews at the round limit (no Worker App)"


def test_w2_caps_only_automatic_reviews(tmp_path: Path, sample_config: Config) -> None:
    steps = _reusable_steps("reusable-pr-auto-review.yml")
    names = [s.get("name") for s in steps]
    conflict = names.index("Escalate when PR conflicts with base branch")
    assert conflict < names.index(ROUND_LIMIT_STEP) < names.index("Wait for required CI checks")

    def capped(event: str = "pull_request_target", label: str = "", **changes: str) -> bool:
        values = {
            **_preflight_values(sample_config, "label", "ai-pr"),
            "env.HAS_WORKER_APP": "false",
            "github.event_name": event,
            "github.event.label.name": label,
            "steps.rounds.outputs.round_limit_reached": "true",
            **{key.replace("__", "."): value for key, value in changes.items()},
        }
        return ROUND_LIMIT_STEP in _steps_that_run("reusable-pr-auto-review.yml", values)

    assert capped()  # opened, pushed to, ...
    assert capped(label="ai-pr")
    assert not capped(label="ai-review-requested")
    assert not capped(event="workflow_dispatch")
    assert not capped(env__HAS_WORKER_APP="true")
    assert not capped(steps__rounds__outputs__round_limit_reached="false")
    assert not capped(steps__preflight__outputs__proceed="false")

    # The outputs that the condition reads.
    (state,) = [s for s in steps if s.get("id") == "rounds"]
    calls = _run_step(
        tmp_path,
        "reusable-pr-auto-review.yml",
        str(state["name"]),
        json.dumps({"approved_label_stale": False}),
    )
    assert f"--github-output {tmp_path / 'out'} review-state" in calls[0]


def test_w2_round_limit_hands_the_pr_to_a_human(tmp_path: Path) -> None:
    calls = _run_step(tmp_path, "reusable-pr-auto-review.yml", ROUND_LIMIT_STEP, code=1, ROUNDS="7")
    assert _added(calls) == ["github needs-human"]
    text = _comments(calls)
    assert "requested changes 7 times" in text
    assert "remove `needs-human` (from the linked issue too" in text
    assert "then add `ai-review-requested`" in text
    assert any("hitl-notify PR #1 escalated after 7 bot review rounds" in c for c in calls)
    assert any("tracker-mirror-outcome" in c and "--outcome needs-human" in c for c in calls)


def test_auto_start_gate() -> None:
    """The reusable gate, and the gate of the `review-only/` caller, which must agree with it."""
    reusable = _load_yaml_if_available(WORKFLOWS_DIR / "reusable-pr-auto-review.yml")
    gate = str(_rf_ci_job(reusable)["if"])
    caller = _example_template_doc("review-only", "pr-auto-review.yml")
    (caller_job,) = caller["jobs"].values()
    assert caller_job["with"]["auto-start"] is True
    auto_input = _workflow_on(reusable)["workflow_call"]["inputs"]["auto-start"]
    assert (auto_input["type"], auto_input["default"]) == ("boolean", False)

    def starts(action: str, *labels: str, added: str = "", auto: bool = True, **extra: str) -> bool:
        values: dict[str, Any] = {
            "inputs.auto-start": auto,
            "github.repository": "org/repo",
            "github.event_name": "pull_request_target",
            "github.event.action": action,
            "github.event.label.name": added,
            "github.event.pull_request.head.repo.full_name": extra.get("head", "org/repo"),
            "github.event.pull_request.labels.*.name": list(labels),
            "github.event.pull_request.user.login": extra.get("author", "octocat"),
            "vars.RF_CI_REVIEW_UNLABELED_PRS": extra.get("var", ""),
        }
        result = _eval_if(gate, values)
        if auto:
            assert _eval_if(str(caller_job["if"]), values) is result
        return result

    actions = _workflow_on(caller)["pull_request_target"]["types"]
    automatic = [a for a in actions if a != "labeled"]
    assert sorted(automatic) == ["opened", "ready_for_review", "reopened", "synchronize"]
    for action in automatic:
        assert starts(action, "ai-pr")
        assert not starts(action, "ai-pr", auto=False)
        assert not starts(action, "ai-pr", head="attacker/repo", var="true")
        assert not starts(action)
        assert starts(action, var="true")
        for bot in DEPENDENCY_BOT_LOGINS:
            assert not starts(action, var="true", author=bot)
            assert starts(action, "ai-pr", author=bot)
    # `gh pr create --label ai-pr` adds the label in a second event.
    assert starts("labeled", "ai-pr", added="ai-pr")
    assert not starts("labeled", "ai-pr", added="ai-pr", auto=False)
    # Any other label must not restart, or cancel, a review.
    assert not starts("labeled", "ai-pr", "bug", added="bug", var="true")
    # A person's request works with or without auto-start, as before.
    for auto in (True, False):
        assert starts("labeled", added="ai-review-requested", auto=auto)
        assert not starts("labeled", added="ai-review-requested", auto=auto, head="attacker/repo")
    # Only a listed action counts, whatever else a caller subscribes to.
    values = {
        "inputs.auto-start": True,
        "github.repository": "org/repo",
        "github.event.pull_request.head.repo.full_name": "org/repo",
        "github.event.action": "closed",
        "github.event.pull_request.labels.*.name": ["ai-pr"],
    }
    assert not _eval_if(gate, values)


def test_dogfood_and_example_callers_do_not_auto_start() -> None:
    for doc in (
        _load_yaml_if_available(WORKFLOWS_DIR / "pr-auto-review.yml"),
        _example_template_doc("full", "pr-auto-review.yml"),
        _example_template_doc("standalone-review", "pr-auto-review.yml"),
    ):
        (job,) = doc["jobs"].values()
        assert "auto-start" not in job["with"]
        assert _workflow_on(doc)["pull_request_target"]["types"] == ["labeled"]


@pytest.mark.parametrize(("mode", "labels", "author", "fixes"), ADMITTED_PRS)
def test_review_only_set_covers_every_admitted_pr(
    sample_config: Config, mode: str, labels: tuple[str, ...], author: str, fixes: bool
) -> None:
    """Without W5, a PR that `[pr_admission]` admits but a job gate skips would just sit there."""
    values = {
        **_preflight_values(sample_config, mode, *labels, author=author),
        "vars.RF_CI_REVIEW_UNLABELED_PRS": "" if mode == "label" else "true",
        "github.repository": "org/repo",
        "github.event.pull_request.head.repo.full_name": "org/repo",
        "github.event.pull_request.user.login": author,
    }
    assert values["steps.preflight.outputs.proceed"] == "true"
    for name, event in (
        ("pr-auto-review.yml", {"github.event.action": "opened"}),
        ("pr-auto-review.yml", {"github.event.action": "synchronize"}),
        ("pr-approved.yml", {"github.event.review.state": "approved"}),
    ):
        (job,) = _example_template_doc("review-only", name)["jobs"].values()
        assert _eval_if(str(job["if"]), {**values, **event}), f"{name}: {event}"


def _code_block(path: str, heading: str, start: str, end: str) -> str:
    section = (REPO_ROOT / path).read_text(encoding="utf-8").split(f"\n{heading}\n", 1)[1]
    return section.split(start, 1)[1].split(end, 1)[0]


def test_documented_actions_policy_allows_what_w2_listens_to() -> None:
    """An event missing from the policy would no longer start W2."""
    heading = "### Allow `pull_request_target`"
    policy = json.loads(_code_block("docs/architecture.md", heading, "<<'JSON'\n", "\nJSON\n"))
    assert policy["conditions"]["workflow_path"]["include"] == [
        ".github/workflows/pr-auto-review.yml"
    ]
    (rule,) = policy["rules"]
    for template_set in TEMPLATE_SETS:
        doc = _example_template_doc(template_set, "pr-auto-review.yml")
        assert set(rule["parameters"]["allowed_events"]) == set(_workflow_on(doc))


def test_readme_config_is_valid() -> None:
    block = _code_block("README.md", "### 3. Configure and Validate", "```toml\n", "```")
    config = parse_config(tomllib.loads(block))
    assert config.checks.required
    # The defaults this section relies on: only labelled PRs, and no tracker.
    assert (config.pr_admission.mode, config.tracker.backend) == ("label", "github")

    heading = "### Review PRs Without a Label"
    admission = _code_block("README.md", heading, "```toml\n", "```")
    authors = admission.replace('mode = "same_repo"', "").replace("# mode", "mode")
    authors = authors.replace("# allowed_authors", "allowed_authors")
    for text, mode in ((admission, "same_repo"), (authors, "authors")):
        assert parse_config(tomllib.loads(f"{block}\n{text}")).pr_admission.mode == mode


# ---------------------------------------------------------------------------
# CI fixes that were stopped (REC-136; see also test_w5_sequences.py)
# ---------------------------------------------------------------------------


POST_RUN = "Escalate when CI remediation failed or pushed no commits"


@pytest.mark.parametrize(
    ("reason", "why"),
    [
        ("job_cancelled", "because its run was cancelled. The first 2 such attempts"),
        ("superseded", "because someone else pushed. W5 looks at the new commit"),
        ("checks_green", "because the required checks are green now. If no review starts, add the"),
    ],
)
def test_w5_says_that_a_stopped_fix_does_not_count(tmp_path: Path, reason: str, why: str) -> None:
    decision = {"escalate": False, "interrupted": True, "reason": reason, "max_retries": 2}
    decision |= {"already_escalated": False, "marker": MARKER_TEST_FIX_INTERRUPTED}
    calls = _run_step(
        tmp_path,
        "reusable-ci-review-gate.yml",
        POST_RUN,
        json.dumps(decision),
        WORKER_OUTCOME="cancelled",
        JOB_STATUS="cancelled",
    )
    assert "--worker-outcome cancelled --job-status cancelled" in calls[0]
    # Nobody has to take over.
    assert len(calls) == 2
    assert f"--body {MARKER_TEST_FIX_INTERRUPTED}\nThis CI fix ended before" in calls[1]
    assert why in calls[1]
    assert _added(calls) == []


def test_w5_post_run_step_leaves_no_mark_after_progress(tmp_path: Path) -> None:
    decision = {"escalate": False, "interrupted": False, "reason": "x", "marker": ""}
    calls = _run_step(tmp_path, "reusable-ci-review-gate.yml", POST_RUN, json.dumps(decision))
    assert len(calls) == 1


def test_w5_post_run_step_also_runs_after_a_cancellation() -> None:
    (step,) = [
        s for s in _reusable_steps("reusable-ci-review-gate.yml") if s.get("name") == POST_RUN
    ]
    assert step["env"]["JOB_STATUS"] == "${{ job.status }}"
    assert step["env"]["GH_TOKEN"] == "${{ secrets.GITHUB_TOKEN }}"
    fixing = {
        "steps.gate-state.outputs.process_ci": "true",
        "steps.ci.outputs.all_green": "false",
        "steps.budget.outputs.run_fix": "true",
    }
    started = {**fixing, "steps.attempt.outcome": "success"}
    assert _eval_if(step["if"], started) and _eval_if(step["if"], started, cancelled=True)
    # Without an attempt, there is nothing to give back.
    assert _eval_if(step["if"], fixing) and not _eval_if(step["if"], fixing, cancelled=True)
    assert not _eval_if(step["if"], {"steps.attempt.outcome": "success"}, cancelled=True)


def test_w5_worker_stops_when_somebody_else_pushes() -> None:
    steps = _reusable_steps("reusable-ci-review-gate.yml")
    (worker,) = [s for s in steps if s.get("id") == "worker"]
    assert worker["with"]["stop-on-push-to-pr"] == "${{ steps.pr.outputs.pr_number }}"
    assert worker["with"]["head-sha"] == "${{ steps.preflight.outputs.head_sha }}"
    assert worker["with"]["stop-on-green-checks"] == "true"
    prompt = (REPO_ROOT / worker["with"]["prompt-file"]).read_text(encoding="utf-8")
    assert "Do not pull, rebase or force-push" in prompt
    # Nobody else asked for it: a push during a review or a W3 round has rules of its own.
    others = [path for path in WORKFLOWS_DIR.glob("*.yml") if "stop-on-" in path.read_text()]
    assert [path.name for path in others] == ["reusable-ci-review-gate.yml"]


def test_w5_writes_nothing_but_the_comment_after_a_cancellation() -> None:
    """Somebody who cancels a run must not get `needs-human` or a review for it."""
    may_run = []
    for step in _reusable_steps("reusable-ci-review-gate.yml"):
        script, expression = str(step.get("run")), str(step.get("if") or "")
        writes = "gh api" in script or "gh pr" in script or "hitl-notify" in script
        # GitHub adds `success()` to any condition without one of these.
        if not writes or not re.search(r"\b(always|cancelled|failure)\(", expression):
            continue
        names = sorted(set(re.findall(r"steps\.[\w.-]+", expression)))
        states = itertools.product(["true", "false", "success", "cancelled", ""], repeat=len(names))
        if any(
            _eval_if(expression, dict(zip(names, s, strict=True)), cancelled=True) for s in states
        ):
            may_run.append(step["name"])
    # `test_a_cancelled_w5_run_never_escalates` covers what this one decides.
    assert may_run == [POST_RUN]
