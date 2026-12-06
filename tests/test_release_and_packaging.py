"""REC-89: packaged prompt templates, fail-closed prompt resolution, and the release workflow.

Covers:

1. The vendored `.github/prompts/` dogfood mirror stays byte-identical to the
   canonical `src/recursion_foundry_ci/prompt_templates/` package data (the
   two locations can never diverge silently).
2. `resolve_prompt_template()` precedence: caller override (when
   `control_plane_dir` is set, never falling through to CWD) or
   working-directory reference (when `control_plane_dir` is `None`) ->
   bundled default -> fail-closed error.
3. `rf-ci render-prompt --control-plane-dir` resolves bundled defaults when no
   override exists and fails closed when nothing resolves.
4. `release.yml` structural invariants (SHA-pinned actions, checksums,
   smoke-test gate, tag-conditional release, template-injection hygiene).
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from recursion_foundry_ci.prompts import (
    PromptResolutionError,
    bundled_prompt_names,
    read_bundled_prompt,
    render_prompt,
    resolve_prompt_template,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
GITHUB_PROMPTS_DIR = REPO_ROOT / ".github" / "prompts"
CANONICAL_PROMPTS_DIR = REPO_ROOT / "src" / "recursion_foundry_ci" / "prompt_templates"
RELEASE_WF = REPO_ROOT / ".github" / "workflows" / "release.yml"
PYPROJECT = REPO_ROOT / "pyproject.toml"


# ---------------------------------------------------------------------------
# 1. Vendored mirror / canonical package-data drift guard
# ---------------------------------------------------------------------------


def test_canonical_prompt_templates_exist_and_match_bundled_registry() -> None:
    canonical = sorted(p.name for p in CANONICAL_PROMPTS_DIR.glob("*.md"))
    assert canonical == sorted(bundled_prompt_names()), (
        "src/recursion_foundry_ci/prompt_templates/ and the bundled registry "
        "in prompts.py must contain exactly the same prompt set"
    )


@pytest.mark.parametrize("filename", sorted(bundled_prompt_names()))
def test_vendored_github_prompts_are_byte_identical_to_package_data(filename: str) -> None:
    canonical = (CANONICAL_PROMPTS_DIR / filename).read_bytes()
    vendored = GITHUB_PROMPTS_DIR / filename
    assert vendored.is_file(), (
        f".github/prompts/{filename} is the dogfood mirror of the canonical "
        "package data; it must exist and stay byte-identical"
    )
    assert vendored.read_bytes() == canonical, (
        f".github/prompts/{filename} drifted from "
        f"src/recursion_foundry_ci/prompt_templates/{filename} — the packaged "
        "default and the dogfood mirror must never diverge silently. Copy the "
        "canonical file over the mirror (or vice versa) deliberately."
    )


def test_pyproject_ships_prompt_templates_as_package_data() -> None:
    text = PYPROJECT.read_text(encoding="utf-8")
    assert "[tool.setuptools.package-data]" in text
    assert '"prompt_templates/*.md"' in text, (
        "pyproject.toml must ship prompt_templates/*.md inside the wheel so "
        "adopters resolve defaults without copying .github/prompts/"
    )


# ---------------------------------------------------------------------------
# 2. resolve_prompt_template precedence + fail-closed behavior
# ---------------------------------------------------------------------------


def test_read_bundled_prompt_returns_template_text_and_rejects_unknown() -> None:
    text = read_bundled_prompt("w2-review.md")
    assert "Review pull request #${PR_NUMBER}" in text
    with pytest.raises(PromptResolutionError, match="Not a bundled default prompt"):
        read_bundled_prompt("unrelated.md")
    # Traversal-style names are never bundled members, so they are rejected as
    # unknown before any path handling can occur.
    with pytest.raises(PromptResolutionError, match="Not a bundled default prompt"):
        read_bundled_prompt("../pyproject.toml")


def test_resolve_prefers_control_plane_override_over_bundled(tmp_path: Path) -> None:
    override_dir = tmp_path / "control_plane"
    override_dir.mkdir()
    override = override_dir / "w2-review.md"
    override.write_text("OVERRIDE ${PR_NUMBER}", encoding="utf-8")

    resolved = resolve_prompt_template("w2-review.md", control_plane_dir=override_dir)
    assert resolved == override
    assert resolved.read_text(encoding="utf-8") == "OVERRIDE ${PR_NUMBER}"


def test_resolve_falls_back_to_bundled_default_when_no_override(tmp_path: Path) -> None:
    missing_dir = tmp_path / "nonexistent-control-plane"
    resolved = resolve_prompt_template("w1-implement.md", control_plane_dir=missing_dir)
    text = resolved.read_text(encoding="utf-8")
    assert "${ISSUE_ID}" in text, "bundled fallback must be the packaged template"
    assert "prompt_templates" in str(resolved)


def test_resolve_absolute_path_must_exist_fail_closed(tmp_path: Path) -> None:
    absolute = tmp_path / "never-exists.md"
    with pytest.raises(PromptResolutionError, match="Prompt template not found"):
        resolve_prompt_template(absolute, control_plane_dir=tmp_path)


def test_resolve_fail_closed_error_lists_attempted_paths(tmp_path: Path) -> None:
    missing_dir = tmp_path / "nope"
    with pytest.raises(PromptResolutionError) as excinfo:
        resolve_prompt_template("unbundled-name.md", control_plane_dir=missing_dir)
    message = str(excinfo.value)
    assert str(missing_dir / "unbundled-name.md") in message
    assert "not found" in message


def test_resolve_ignores_cwd_when_control_plane_dir_is_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Trust-boundary invariant: when control_plane_dir is supplied and has no
    # override, an untrusted PR worktree in CWD must NEVER hijack prompt
    # resolution — resolution must fall back directly to the bundled default.
    cp = tmp_path / "control_plane"
    cp.mkdir()
    worktree = tmp_path / "pr_worktree"
    (worktree / ".github" / "prompts").mkdir(parents=True)
    untrusted = worktree / ".github" / "prompts" / "w2-review.md"
    untrusted.write_text("UNTRUSTED PR PROMPT ${PR_NUMBER}", encoding="utf-8")

    monkeypatch.chdir(worktree)
    resolved = resolve_prompt_template(".github/prompts/w2-review.md", control_plane_dir=cp)
    assert resolved != untrusted
    assert "prompt_templates" in str(resolved)
    assert "UNTRUSTED PR PROMPT" not in resolved.read_text(encoding="utf-8")


def test_resolve_uses_cwd_when_control_plane_dir_is_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    local = tmp_path / "custom.md"
    local.write_text("LOCAL ${PR_NUMBER}", encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    resolved = resolve_prompt_template("custom.md", control_plane_dir=None)
    assert resolved.resolve() == local.resolve()


@pytest.mark.parametrize("bad_cp", ["", "   "])
def test_resolve_rejects_empty_control_plane_dir(bad_cp: str) -> None:
    with pytest.raises(PromptResolutionError, match="control_plane_dir must not be empty"):
        resolve_prompt_template("w2-review.md", control_plane_dir=bad_cp)


@pytest.mark.parametrize("dot_cp", [".", Path(".")])
def test_resolve_accepts_dot_control_plane_dir(
    dot_cp: str | Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # run-agent's control-plane-dir input defaults to '.'; both "." and Path(".")
    # must remain valid control-plane directories (override when present,
    # bundled fallback otherwise).
    monkeypatch.chdir(tmp_path)
    fallback = resolve_prompt_template("w2-review.md", control_plane_dir=dot_cp)
    assert "prompt_templates" in str(fallback)

    override = tmp_path / "w2-review.md"
    override.write_text("DOT_OVERRIDE ${PR_NUMBER}", encoding="utf-8")
    resolved = resolve_prompt_template("w2-review.md", control_plane_dir=dot_cp)
    assert resolved.resolve() == override.resolve()


def test_resolve_rejects_directory_traversal_overrides(tmp_path: Path) -> None:
    # A control-plane-relative reference pointing outside the control plane
    # (e.g. "../secret.md") must not be honored as an override; it fails closed
    # because only plain relative/absolute files and bundled defaults resolve.
    escapee = tmp_path / "secret.md"
    escapee.write_text("secret", encoding="utf-8")
    cp = tmp_path / "cp"
    cp.mkdir()
    with pytest.raises(PromptResolutionError):
        resolve_prompt_template("../secret.md", control_plane_dir=cp)


# ---------------------------------------------------------------------------
# 3. CLI integration: render-prompt resolves bundled defaults
# ---------------------------------------------------------------------------


def _run_render_prompt(
    *args: str,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "recursion_foundry_ci.cli", "render-prompt", *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_cli_render_prompt_uses_bundled_default_without_override(tmp_path: Path) -> None:
    result = _run_render_prompt(
        "--template",
        "w2-review.md",
        "--control-plane-dir",
        str(tmp_path / "missing"),
        "--allow",
        "PR_NUMBER",
        "--var",
        "PR_NUMBER=7",
    )
    assert result.returncode == 0, result.stderr
    assert "Review pull request #7 in `${REPO}`" in result.stdout


def test_cli_render_prompt_prefers_override_and_fails_closed_when_unresolvable(
    tmp_path: Path,
) -> None:
    override_dir = tmp_path / "cp"
    override_dir.mkdir()
    (override_dir / "w2-review.md").write_text("custom-${PR_NUMBER}", encoding="utf-8")

    result = _run_render_prompt(
        "--template",
        "w2-review.md",
        "--control-plane-dir",
        str(override_dir),
        "--allow",
        "PR_NUMBER",
        "--var",
        "PR_NUMBER=9",
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "custom-9"

    missing = _run_render_prompt(
        "--template",
        "unbundled-thing.md",
        "--control-plane-dir",
        str(tmp_path / "void"),
    )
    assert missing.returncode != 0
    assert "not found" in missing.stderr.lower()


def test_cli_render_prompt_env_fallback_and_flag_precedence(tmp_path: Path) -> None:
    env_cp = tmp_path / "env_cp"
    env_cp.mkdir()
    (env_cp / "w2-review.md").write_text("from-env-${PR_NUMBER}", encoding="utf-8")

    flag_cp = tmp_path / "flag_cp"
    flag_cp.mkdir()
    (flag_cp / "w2-review.md").write_text("from-flag-${PR_NUMBER}", encoding="utf-8")

    base_env = dict(os.environ)
    base_env["RF_CI_CONTROL_PLANE_DIR"] = str(env_cp)

    from_env = _run_render_prompt(
        "--template",
        "w2-review.md",
        "--allow",
        "PR_NUMBER",
        "--var",
        "PR_NUMBER=11",
        env=base_env,
    )
    assert from_env.returncode == 0, from_env.stderr
    assert from_env.stdout.strip() == "from-env-11"

    from_flag = _run_render_prompt(
        "--template",
        "w2-review.md",
        "--control-plane-dir",
        str(flag_cp),
        "--allow",
        "PR_NUMBER",
        "--var",
        "PR_NUMBER=12",
        env=base_env,
    )
    assert from_flag.returncode == 0, from_flag.stderr
    assert from_flag.stdout.strip() == "from-flag-12"


def test_cli_render_prompt_rejects_empty_control_plane_dir_flag(tmp_path: Path) -> None:
    # An explicit empty --control-plane-dir must fail closed rather than
    # silently falling back to CWD (which may be an untrusted PR worktree).
    untrusted = tmp_path / "w2-review.md"
    untrusted.write_text("UNTRUSTED ${PR_NUMBER}", encoding="utf-8")

    result = _run_render_prompt(
        "--template",
        "w2-review.md",
        "--control-plane-dir",
        "",
        "--allow",
        "PR_NUMBER",
        "--var",
        "PR_NUMBER=13",
        cwd=tmp_path,
    )
    assert result.returncode != 0
    assert "control_plane_dir must not be empty" in result.stderr
    assert "UNTRUSTED" not in result.stdout


def test_bundled_default_renders_with_strict_allowlist_semantics() -> None:
    text = read_bundled_prompt("w2-review.md")
    # Append synthetic shell/GraphQL-style tokens to confirm single-pass
    # preservation (mirrors the workflow-suite prompt test).
    augmented = text + "\nPreserve $shell_var, $owner, and ${UNRELATED_TOKEN}.\n"
    rendered = render_prompt(
        augmented,
        values={"PR_NUMBER": "42"},
        allowed_vars=("PR_NUMBER", "HEAD_SHA", "REPO", "REVIEWER_LOGIN", "WORKER_LOGIN"),
    )
    assert "Review pull request #42" in rendered
    # Allowed-but-unprovided variables substitute to empty; unallowed tokens
    # (shell `$var`, GraphQL `$owner`, `${UNRELATED_TOKEN}`) stay verbatim.
    assert "Preserve $shell_var, $owner, and ${UNRELATED_TOKEN}." in rendered
    assert "${PR_NUMBER}" not in rendered


# ---------------------------------------------------------------------------
# 4. release.yml structural invariants
# ---------------------------------------------------------------------------


def test_release_workflow_exists_and_pins_every_action_by_sha() -> None:
    text = RELEASE_WF.read_text(encoding="utf-8")
    uses_lines = [line.strip() for line in text.splitlines() if "uses:" in line and "@" in line]
    assert uses_lines, "release.yml must invoke actions"
    for line in uses_lines:
        # Every action ref is a full 40-hex commit SHA (possibly with a comment).
        after_at = line.split("@", 1)[1].split()[0].strip()
        assert len(after_at) == 40 and all(c in "0123456789abcdef" for c in after_at), (
            f"release.yml action not SHA-pinned: {line!r}"
        )


def test_release_workflow_builds_checksums_and_smoke_tests_the_wheel() -> None:
    text = RELEASE_WF.read_text(encoding="utf-8")
    assert "actions/setup-python@" in text, "release must pin Python via actions/setup-python"
    assert "uv build" in text
    assert "sha256sum" in text and "SHA256SUMS.txt" in text
    assert "--check --strict" in text, "release must verify checksums cover every artifact"
    assert "render-prompt" in text and "control-plane-dir" in text, (
        "release must smoke-test the wheel's bundled-prompt resolution with no "
        "control plane present (the adopter's exact path)"
    )
    assert "--no-deps" in text, "wheel must install with zero third-party dependencies"
    assert "/tmp/opencode" not in text, (
        "release smoke test must not assume /tmp/opencode exists on clean runners"
    )
    assert "RUNNER_TEMP" in text


def test_release_workflow_publishes_only_on_tags_and_never_injects_ref_in_run() -> None:
    text = RELEASE_WF.read_text(encoding="utf-8")
    assert '"v*"' in text and "workflow_dispatch" in text
    # The release step is conditional on a push of a tag ref (so a manual
    # workflow_dispatch against a tag ref stays a build-only dry run).
    release_step = [
        line
        for line in text.splitlines()
        if "github.event_name == 'push' && startsWith(github.ref, 'refs/tags/v')" in line
    ]
    assert release_step, "release creation must be gated on push to refs/tags/v"
    # Template-injection hygiene: github.ref_name reaches `gh release create`
    # only through the GH_REF_NAME env indirection, never inline interpolation.
    assert 'gh release create "$GH_REF_NAME"' in text
    assert "gh release create ${{" not in text
    # Tag-vs-package version guard: prevents publishing a mismatched wheel.
    assert 'TAG_VERSION="${GH_REF_NAME#v}"' in text
    assert 'if [ "$TAG_VERSION" != "$PKG_VERSION" ]' in text


def test_release_workflow_permissions_are_least_privilege() -> None:
    text = RELEASE_WF.read_text(encoding="utf-8")
    assert "contents: read" in text, "top-level permissions default to read"
    # contents: write appears only in the release job (release creation).
    write_lines = [line for line in text.splitlines() if "contents: write" in line]
    assert len(write_lines) == 1, write_lines


def test_release_smoke_test_runs_for_real_when_uv_is_available() -> None:
    """Best-effort local mirror of the release smoke test: build the wheel and
    verify bundled-prompt resolution from a clean venv. Skipped when `uv` is
    unavailable (CI always has it via astral-sh/setup-uv)."""
    uv = shutil.which("uv")
    if uv is None:  # pragma: no cover - local convenience only
        pytest.skip("uv not installed")
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        subprocess.run([uv, "build", "--out-dir", str(tmp / "dist")], cwd=REPO_ROOT, check=True)
        wheels = list((tmp / "dist").glob("*.whl"))
        assert wheels, "uv build produced no wheel"
        venv_dir = tmp / "venv"
        subprocess.run([sys.executable, "-m", "venv", str(venv_dir)], check=True)
        pip = venv_dir / "bin" / "pip"
        rfci = venv_dir / "bin" / "rf-ci"
        subprocess.run([str(pip), "install", "--no-deps", "--quiet", str(wheels[0])], check=True)
        out = tmp / "rendered.md"
        subprocess.run(
            [
                str(rfci),
                "render-prompt",
                "--template",
                "w2-review.md",
                "--control-plane-dir",
                str(tmp / "void"),
                "--allow",
                "PR_NUMBER",
                "--var",
                "PR_NUMBER=5",
                "--output",
                str(out),
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        assert "Review pull request #5" in out.read_text(encoding="utf-8")
