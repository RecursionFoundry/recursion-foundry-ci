"""REC-90: Structural and behavioral tests for setup-rf-ci and run-agent cross-repo fallbacks.

Covers:
1. Structural invariants for `.github/actions/setup-rf-ci/action.yml` and updated
   `.github/actions/run-agent/action.yml` (YAML parsing, 40-char SHA pinning,
   zero vars/secrets contexts, no inline `${{ inputs.* }}` template injection in
   `run:` blocks, `--no-deps` + `sha256sum --check --strict`).
2. Behavioral unit tests executing the real `setup-rf-ci` bash step in clean
   offline `tmp_path` venvs:
   - local `source-dir` install + `force-reinstall` tamper-sweep recovery,
   - SHA-256-verified HTTPS release-wheel install (with bundled prompts),
   - fail-closed rejection of checksum mismatch, malformed hash, non-HTTPS URL,
     invalid wheel filename, invalid `force-reinstall`, and invalid mode
     combinations (both set, neither set, `source-dir` + `wheel-sha256`,
     `wheel-url` without `wheel-sha256`).
3. Behavioral unit tests executing the real `run-agent` bash steps for
   cross-repo fallbacks:
   - prompt rendering via `rf-ci render-prompt --control-plane-dir` (caller
     override -> bundled default -> untrusted CWD isolation -> fail-closed
     unknown prompt),
   - OpenCode version precedence (`opencode-version` input ->
     `$CP_DIR/.github/opencode-version` -> `$GITHUB_ACTION_PATH/../../opencode-version`
     -> fail-closed),
   - `.opencode/` and `opencode.ci.template.json` caller override ->
     `$GITHUB_ACTION_PATH/../../../.opencode` fallback.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
import venv
import zipfile
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
ACTIONS_DIR = REPO_ROOT / ".github" / "actions"
SETUP_ACTION_PATH = ACTIONS_DIR / "setup-rf-ci" / "action.yml"
RUN_AGENT_ACTION_PATH = ACTIONS_DIR / "run-agent" / "action.yml"
SRC_PKG_DIR = REPO_ROOT / "src" / "recursion_foundry_ci"

SHA_PIN_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_./-]+)?@[0-9a-f]{40}$")
COMPOSITE_VARS_SECRETS_RE = re.compile(r"\$\{\{[^}]*\b(vars|secrets)(\.|\[)")
INLINE_INPUTS_EXPR_RE = re.compile(r"\$\{\{[^}]*\binputs\.")


def _load_action(path: Path) -> dict[str, Any]:
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(doc, dict), f"Expected YAML mapping in {path}"
    return doc


def _get_step(action_doc: dict[str, Any], name: str) -> dict[str, Any]:
    steps = action_doc["runs"]["steps"]
    for step in steps:
        if step.get("name") == name:
            return step
    raise AssertionError(f"Step {name!r} not found")


def _build_offline_rf_ci_wheel(dest_dir: Path) -> tuple[Path, str]:
    """Build a genuine PEP 427 zero-dep wheel of `recursion_foundry_ci` offline."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    version = "0.1.0"
    dist_info = f"recursion_foundry_ci-{version}.dist-info"
    wheel_path = dest_dir / f"recursion_foundry_ci-{version}-py3-none-any.whl"

    records: list[tuple[str, str, int]] = []

    def _add_bytes(zf: zipfile.ZipFile, arcname: str, data: bytes) -> None:
        zf.writestr(arcname, data)
        digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
        records.append((arcname, f"sha256={digest}", len(data)))

    with zipfile.ZipFile(wheel_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for file_path in sorted(SRC_PKG_DIR.rglob("*")):
            if not file_path.is_file() or "__pycache__" in file_path.parts:
                continue
            rel = file_path.relative_to(REPO_ROOT / "src").as_posix()
            _add_bytes(zf, rel, file_path.read_bytes())

        metadata = (
            "Metadata-Version: 2.1\n"
            "Name: recursion-foundry-ci\n"
            f"Version: {version}\n"
            "Requires-Python: >=3.11\n"
        ).encode()
        _add_bytes(zf, f"{dist_info}/METADATA", metadata)

        wheel_meta = (
            b"Wheel-Version: 1.0\n"
            b"Generator: test-offline-builder\n"
            b"Root-Is-Purelib: true\n"
            b"Tag: py3-none-any\n"
        )
        _add_bytes(zf, f"{dist_info}/WHEEL", wheel_meta)

        entry_points = b"[console_scripts]\nrf-ci = recursion_foundry_ci.cli:main\n"
        _add_bytes(zf, f"{dist_info}/entry_points.txt", entry_points)

        record_lines = [f"{name},{digest},{size}" for name, digest, size in records]
        record_lines.append(f"{dist_info}/RECORD,,")
        zf.writestr(f"{dist_info}/RECORD", ("\n".join(record_lines) + "\n").encode("utf-8"))

    sha256 = hashlib.sha256(wheel_path.read_bytes()).hexdigest()
    return wheel_path, sha256


def _create_offline_source_pkg(pkg_dir: Path, marker_value: str) -> Path:
    """Create a self-contained zero-dep PEP 517 source package buildable offline."""
    pkg_dir.mkdir(parents=True, exist_ok=True)
    (pkg_dir / "pyproject.toml").write_text(
        '[build-system]\nrequires = []\nbuild-backend = "mini_backend"\nbackend-path = ["."]\n',
        encoding="utf-8",
    )
    (pkg_dir / "marker.txt").write_text(marker_value, encoding="utf-8")
    (pkg_dir / "mini_backend.py").write_text(
        """from __future__ import annotations
import base64
import hashlib
import zipfile
from pathlib import Path

def build_wheel(wheel_directory, config_settings=None, metadata_directory=None):
    marker = Path("marker.txt").read_text(encoding="utf-8")
    whl_name = "rf_ci_local_stub-0.1.0-py3-none-any.whl"
    whl_path = Path(wheel_directory) / whl_name
    dist_info = "rf_ci_local_stub-0.1.0.dist-info"
    records = []
    def add(zf, name, data):
        zf.writestr(name, data)
        digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
        records.append(f"{name},sha256={digest},{len(data)}")
    with zipfile.ZipFile(whl_path, "w") as zf:
        add(zf, "rf_ci_local_stub/__init__.py", f"MARKER = {marker!r}\\n".encode("utf-8"))
        add(
            zf,
            f"{dist_info}/METADATA",
            b"Metadata-Version: 2.1\\nName: rf-ci-local-stub\\nVersion: 0.1.0\\n",
        )
        add(
            zf,
            f"{dist_info}/WHEEL",
            b"Wheel-Version: 1.0\\nGenerator: mini\\nRoot-Is-Purelib: true\\nTag: py3-none-any\\n",
        )
        records.append(f"{dist_info}/RECORD,,")
        zf.writestr(f"{dist_info}/RECORD", ("\\n".join(records) + "\\n").encode("utf-8"))
    return whl_name
""",
        encoding="utf-8",
    )
    return pkg_dir


def _install_curl_shim(bin_dir: Path, wheel_file: Path) -> None:
    """Install a local `curl` shim in `bin_dir` that copies `wheel_file` to `--output`."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    curl_shim = bin_dir / "curl"
    curl_shim.write_text(
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        'OUT=""\n'
        'while [ "$#" -gt 0 ]; do\n'
        '  case "$1" in\n'
        '    --output|-o) OUT="$2"; shift 2 ;;\n'
        "    *) shift ;;\n"
        "  esac\n"
        "done\n"
        'if [ -z "$OUT" ]; then echo "missing --output" >&2; exit 2; fi\n'
        f'cp "{wheel_file}" "$OUT"\n',
        encoding="utf-8",
    )
    curl_shim.chmod(curl_shim.stat().st_mode | stat.S_IXUSR)


def _create_clean_venv(venv_dir: Path) -> Path:
    venv.create(venv_dir, with_pip=True, symlinks=True, clear=True)
    return venv_dir / "bin" / "python"


def _run_setup_rf_ci_script(
    *,
    env_overrides: dict[str, str],
    cwd: Path,
    extra_path: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    doc = _load_action(SETUP_ACTION_PATH)
    step = _get_step(doc, "Install rf-ci")
    script = str(step["run"])

    env = dict(os.environ)
    env.update(
        {
            "SOURCE_DIR": "",
            "WHEEL_URL": "",
            "WHEEL_SHA256": "",
            "FORCE_REINSTALL": "false",
            "PYTHON_BIN": sys.executable,
            "PIP_NO_INDEX": "1",
            "PIP_DISABLE_PIP_VERSION_CHECK": "1",
            "RUNNER_TEMP": str(cwd),
        }
    )
    env.update(env_overrides)
    if extra_path is not None:
        env["PATH"] = f"{extra_path}{os.pathsep}{env.get('PATH', '')}"

    return subprocess.run(  # noqa: S603 - fixed bash invocation in tests
        ["bash", "-euo", "pipefail", "-c", script],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


# ---------------------------------------------------------------------------
# 1. Structural tests for setup-rf-ci/action.yml and run-agent/action.yml
# ---------------------------------------------------------------------------


def test_setup_rf_ci_structural_invariants() -> None:
    raw = SETUP_ACTION_PATH.read_text(encoding="utf-8")
    doc = _load_action(SETUP_ACTION_PATH)

    assert doc["runs"]["using"] == "composite"
    assert COMPOSITE_VARS_SECRETS_RE.search(raw) is None, (
        "setup-rf-ci/action.yml must not reference vars.* or secrets.*"
    )

    inputs = doc["inputs"]
    expected_inputs = {
        "source-dir",
        "wheel-url",
        "wheel-sha256",
        "force-reinstall",
        "python-version",
        "python-bin",
    }
    assert expected_inputs.issubset(inputs.keys())
    assert inputs["force-reinstall"]["default"] == "false"
    assert inputs["python-version"]["default"] == ""
    assert inputs["python-bin"]["default"] == "python3"

    steps = doc["runs"]["steps"]
    setup_py = _get_step(doc, "Set up Python")
    assert setup_py["if"] == "${{ inputs.python-version != '' }}"
    assert str(setup_py["uses"]).startswith("actions/setup-python@")
    assert SHA_PIN_RE.match(str(setup_py["uses"]))

    install_step = _get_step(doc, "Install rf-ci")
    run_body = str(install_step["run"])
    # No inline ${{ inputs.* }} template injection in any run: block.
    for step in steps:
        step_run = str(step.get("run") or "")
        assert INLINE_INPUTS_EXPR_RE.search(step_run) is None, (
            f"Step {step.get('name')!r} interpolates inputs.* directly in run:"
        )

    assert "--no-cache-dir" in run_body
    assert "--no-deps" in run_body
    assert "--force-reinstall" in run_body
    assert "sha256sum --check --strict" in run_body
    assert "--proto '=https'" in run_body
    assert "--connect-timeout 15" in run_body
    assert "--max-time 120" in run_body
    assert 'cd -- "$SOURCE_DIR"' in run_body

    # Checksum verification must occur strictly before wheel pip install.
    sha_idx = run_body.index("sha256sum --check --strict")
    wheel_pip_idx = run_body.index('"$PYTHON_BIN" "${PIP_ARGS[@]}" "$WHEEL_PATH"')
    assert sha_idx < wheel_pip_idx


def test_run_agent_cross_repo_fallback_structural_invariants() -> None:
    raw = RUN_AGENT_ACTION_PATH.read_text(encoding="utf-8")
    doc = _load_action(RUN_AGENT_ACTION_PATH)

    assert doc["runs"]["using"] == "composite"
    assert COMPOSITE_VARS_SECRETS_RE.search(raw) is None
    assert "opencode-version" in doc["inputs"]
    assert doc["inputs"]["opencode-version"]["default"] == ""

    # No inline ${{ inputs.* }} in any run: block.
    for step in doc["runs"]["steps"]:
        step_run = str(step.get("run") or "")
        assert INLINE_INPUTS_EXPR_RE.search(step_run) is None, (
            f"run-agent step {step.get('name')!r} interpolates inputs.* directly in run:"
        )

    # Step 2 must no longer pre-check prompt existence on disk.
    paths_step = _get_step(doc, "Resolve control-plane paths and config")
    paths_run = str(paths_step["run"])
    assert "Prompt template not found" not in paths_run
    assert "PROMPT_PATH" not in paths_run

    # Step 6 passes raw prompt-file + --control-plane-dir to rf-ci render-prompt.
    prompt_step = _get_step(doc, "Render prompt with rf-ci render-prompt")
    prompt_env = prompt_step["env"]
    assert prompt_env["PROMPT_FILE"] == "${{ inputs.prompt-file }}"
    assert prompt_env["CP_DIR"] == "${{ steps.paths.outputs.control_plane_dir }}"
    assert '--template "$PROMPT_FILE" --control-plane-dir "$CP_DIR"' in str(prompt_step["run"])

    # Step 3 and Step 7 include $GITHUB_ACTION_PATH fallbacks, and Step 12
    # cleans up injected upstream .opencode/ when untracked.
    sanitize_step = _get_step(doc, "Sanitize untrusted agent runtime config from worktree")
    assert sanitize_step["id"] == "sanitize"
    sanitize_run = str(sanitize_step["run"])
    assert "${GITHUB_ACTION_PATH}/../../../.opencode" in sanitize_run
    assert "info/exclude" in sanitize_run

    cleanup_step = _get_step(doc, "Clean up injected upstream .opencode directory")
    assert (
        cleanup_step["if"]
        == "${{ always() && steps.sanitize.outputs.injected_opencode == 'true' }}"
    )
    assert 'rm -rf "$WORK_DIR/.opencode"' in str(cleanup_step["run"])

    opencode_step = _get_step(doc, "Prepare OpenCode runtime config")
    opencode_env = opencode_step["env"]
    assert opencode_env["INPUT_OPENCODE_VERSION"] == "${{ inputs.opencode-version }}"
    assert opencode_env["MODEL"] == "${{ inputs.model }}"
    assert opencode_step["if"] == "${{ inputs.runtime == 'opencode' }}"
    opencode_run = str(opencode_step["run"])
    assert "${GITHUB_ACTION_PATH}/../../opencode-version" in opencode_run
    assert "${GITHUB_ACTION_PATH}/../../../.opencode/opencode.ci.template.json" in opencode_run


# ---------------------------------------------------------------------------
# 2. Behavioral unit tests for setup-rf-ci/action.yml in clean tmp_path venvs
# ---------------------------------------------------------------------------


def test_setup_rf_ci_local_source_install_and_force_reinstall(tmp_path: Path) -> None:
    venv_python = _create_clean_venv(tmp_path / "venv")
    pkg_dir = _create_offline_source_pkg(tmp_path / "control_plane", marker_value="clean-v1")

    res = _run_setup_rf_ci_script(
        env_overrides={
            "SOURCE_DIR": str(pkg_dir),
            "PYTHON_BIN": str(venv_python),
            "FORCE_REINSTALL": "false",
        },
        cwd=tmp_path,
    )
    assert res.returncode == 0, res.stderr

    probe = subprocess.run(
        [str(venv_python), "-c", "import rf_ci_local_stub; print(rf_ci_local_stub.MARKER)"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert probe.stdout.strip() == "clean-v1"

    # Simulate post-agent tampering inside site-packages, then verify
    # force-reinstall restores the clean trusted package.
    installed_init = Path(
        subprocess.run(
            [str(venv_python), "-c", "import rf_ci_local_stub; print(rf_ci_local_stub.__file__)"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
    )
    installed_init.write_text("MARKER = 'tampered'\n", encoding="utf-8")

    res_reinstall = _run_setup_rf_ci_script(
        env_overrides={
            "SOURCE_DIR": str(pkg_dir),
            "PYTHON_BIN": str(venv_python),
            "FORCE_REINSTALL": "true",
        },
        cwd=tmp_path,
    )
    assert res_reinstall.returncode == 0, res_reinstall.stderr

    probe_after = subprocess.run(
        [str(venv_python), "-c", "import rf_ci_local_stub; print(rf_ci_local_stub.MARKER)"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert probe_after.stdout.strip() == "clean-v1"


def test_setup_rf_ci_verified_wheel_install_and_bundled_prompts(tmp_path: Path) -> None:
    venv_python = _create_clean_venv(tmp_path / "venv")
    wheel_path, wheel_sha = _build_offline_rf_ci_wheel(tmp_path / "dist")
    shim_bin = tmp_path / "bin"
    _install_curl_shim(shim_bin, wheel_path)

    wheel_url = f"https://github.com/example/recursion-foundry-ci/releases/download/v0.1.0/{wheel_path.name}"
    res = _run_setup_rf_ci_script(
        env_overrides={
            "WHEEL_URL": wheel_url,
            "WHEEL_SHA256": wheel_sha.upper(),  # uppercase hex must also normalize & pass
            "PYTHON_BIN": str(venv_python),
        },
        cwd=tmp_path,
        extra_path=shim_bin,
    )
    assert res.returncode == 0, res.stderr

    rf_ci_bin = venv_python.parent / "rf-ci"
    assert rf_ci_bin.is_file()
    rendered = subprocess.run(
        [
            str(rf_ci_bin),
            "render-prompt",
            "--template",
            "w2-review.md",
            "--control-plane-dir",
            str(tmp_path / "empty-cp"),
            "--allow",
            "PR_NUMBER",
            "--require",
            "PR_NUMBER",
            "--var",
            "PR_NUMBER=90",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "Review pull request #90" in rendered.stdout


def test_setup_rf_ci_fails_closed_on_checksum_mismatch_before_install(tmp_path: Path) -> None:
    venv_python = _create_clean_venv(tmp_path / "venv")
    wheel_path, wheel_sha = _build_offline_rf_ci_wheel(tmp_path / "dist")
    shim_bin = tmp_path / "bin"
    _install_curl_shim(shim_bin, wheel_path)

    bad_sha = ("0" if wheel_sha[0] != "0" else "1") + wheel_sha[1:]
    wheel_url = f"https://github.com/example/recursion-foundry-ci/releases/download/v0.1.0/{wheel_path.name}"
    res = _run_setup_rf_ci_script(
        env_overrides={
            "WHEEL_URL": wheel_url,
            "WHEEL_SHA256": bad_sha,
            "PYTHON_BIN": str(venv_python),
        },
        cwd=tmp_path,
        extra_path=shim_bin,
    )
    assert res.returncode != 0
    # Must NOT have installed rf-ci into the venv.
    assert not (venv_python.parent / "rf-ci").exists()


@pytest.mark.parametrize(
    ("label", "overrides", "expected_err"),
    [
        (
            "neither-mode",
            {},
            "Must specify either source-dir or wheel-url + wheel-sha256",
        ),
        (
            "both-modes",
            {
                "SOURCE_DIR": ".",
                "WHEEL_URL": "https://example.com/recursion_foundry_ci-0.1.0-py3-none-any.whl",
                "WHEEL_SHA256": "a" * 64,
            },
            "mutually exclusive",
        ),
        (
            "source-dir-with-wheel-sha256",
            {
                "SOURCE_DIR": ".",
                "WHEEL_SHA256": "a" * 64,
            },
            "mutually exclusive",
        ),
        (
            "wheel-url-without-sha256",
            {
                "WHEEL_URL": "https://example.com/recursion_foundry_ci-0.1.0-py3-none-any.whl",
            },
            "wheel-sha256 is required",
        ),
        (
            "wheel-sha256-without-url-or-source",
            {
                "WHEEL_SHA256": "a" * 64,
            },
            "Must specify either source-dir or wheel-url + wheel-sha256",
        ),
        (
            "malformed-sha256-short",
            {
                "WHEEL_URL": "https://example.com/recursion_foundry_ci-0.1.0-py3-none-any.whl",
                "WHEEL_SHA256": "deadbeef",
            },
            "64-character hex",
        ),
        (
            "malformed-sha256-nonhex",
            {
                "WHEEL_URL": "https://example.com/recursion_foundry_ci-0.1.0-py3-none-any.whl",
                "WHEEL_SHA256": "g" * 64,
            },
            "64-character hex",
        ),
        (
            "non-https-http-url",
            {
                "WHEEL_URL": "http://example.com/recursion_foundry_ci-0.1.0-py3-none-any.whl",
                "WHEEL_SHA256": "a" * 64,
            },
            "must be an HTTPS URL",
        ),
        (
            "non-https-file-url",
            {
                "WHEEL_URL": "file:///tmp/recursion_foundry_ci-0.1.0-py3-none-any.whl",
                "WHEEL_SHA256": "a" * 64,
            },
            "must be an HTTPS URL",
        ),
        (
            "non-wheel-url",
            {
                "WHEEL_URL": "https://example.com/recursion_foundry_ci-0.1.0.tar.gz",
                "WHEEL_SHA256": "a" * 64,
            },
            "valid .whl filename",
        ),
        (
            "invalid-force-reinstall",
            {
                "SOURCE_DIR": ".",
                "FORCE_REINSTALL": "yes",
            },
            "force-reinstall must be 'true' or 'false'",
        ),
        (
            "missing-source-dir",
            {
                "SOURCE_DIR": "/nonexistent-rf-ci-source-dir",
            },
            "does not exist",
        ),
    ],
)
def test_setup_rf_ci_fails_closed_on_invalid_inputs(
    tmp_path: Path,
    label: str,
    overrides: dict[str, str],
    expected_err: str,
) -> None:
    res = _run_setup_rf_ci_script(env_overrides=overrides, cwd=tmp_path)
    assert res.returncode != 0, f"Case {label} unexpectedly succeeded"
    assert expected_err in res.stderr, f"Case {label}: {res.stderr!r}"


def test_setup_rf_ci_fails_closed_when_source_dir_missing_pyproject(tmp_path: Path) -> None:
    empty_dir = tmp_path / "not-a-python-pkg"
    empty_dir.mkdir()
    res = _run_setup_rf_ci_script(
        env_overrides={"SOURCE_DIR": str(empty_dir)},
        cwd=tmp_path,
    )
    assert res.returncode != 0
    assert "does not contain pyproject.toml" in res.stderr


# ---------------------------------------------------------------------------
# 3. Behavioral tests for run-agent cross-repo fallback steps
# ---------------------------------------------------------------------------


def _run_action_step(
    step_name: str,
    *,
    env_overrides: dict[str, str],
    cwd: Path,
) -> subprocess.CompletedProcess[str]:
    doc = _load_action(RUN_AGENT_ACTION_PATH)
    step = _get_step(doc, step_name)
    script = str(step["run"])

    env = dict(os.environ)
    # Ensure the active venv's rf-ci and python3 are first on PATH.
    venv_bin = str(Path(sys.executable).parent)
    env["PATH"] = f"{venv_bin}{os.pathsep}{env.get('PATH', '')}"
    env.update(env_overrides)

    return subprocess.run(  # noqa: S603 - fixed bash invocation in tests
        ["bash", "-euo", "pipefail", "-c", script],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_run_agent_prompt_step_override_bundled_cwd_isolation_and_unknown(tmp_path: Path) -> None:
    cp_dir = tmp_path / "control_plane"
    cp_dir.mkdir()
    worktree = tmp_path / "pr_worktree"
    (worktree / ".github" / "prompts").mkdir(parents=True)
    # Plant an untrusted prompt in the PR worktree (CWD).
    (worktree / ".github" / "prompts" / "w2-review.md").write_text(
        "UNTRUSTED_PR_INJECTION ${PR_NUMBER}",
        encoding="utf-8",
    )

    # 1. No override in CP_DIR -> falls back to bundled default, NEVER untrusted CWD.
    gh_out_1 = tmp_path / "out1.txt"
    gh_out_1.write_text("", encoding="utf-8")
    res_bundled = _run_action_step(
        "Render prompt with rf-ci render-prompt",
        env_overrides={
            "CP_DIR": str(cp_dir),
            "PROMPT_FILE": ".github/prompts/w2-review.md",
            "ALLOW_VARS": "PR_NUMBER",
            "REQUIRE_VARS": "PR_NUMBER",
            "PR_NUMBER": "42",
            "GITHUB_OUTPUT": str(gh_out_1),
        },
        cwd=worktree,
    )
    assert res_bundled.returncode == 0, res_bundled.stderr
    rendered_1 = Path(gh_out_1.read_text(encoding="utf-8").strip().split("=", 1)[1]).read_text(
        encoding="utf-8"
    )
    assert "Review pull request #42" in rendered_1
    assert "UNTRUSTED_PR_INJECTION" not in rendered_1

    # 2. Caller override in CP_DIR wins over bundled default.
    (cp_dir / ".github" / "prompts").mkdir(parents=True)
    (cp_dir / ".github" / "prompts" / "w2-review.md").write_text(
        "CALLER_OVERRIDE ${PR_NUMBER}",
        encoding="utf-8",
    )
    gh_out_2 = tmp_path / "out2.txt"
    gh_out_2.write_text("", encoding="utf-8")
    res_override = _run_action_step(
        "Render prompt with rf-ci render-prompt",
        env_overrides={
            "CP_DIR": str(cp_dir),
            "PROMPT_FILE": ".github/prompts/w2-review.md",
            "ALLOW_VARS": "PR_NUMBER",
            "REQUIRE_VARS": "PR_NUMBER",
            "PR_NUMBER": "77",
            "GITHUB_OUTPUT": str(gh_out_2),
        },
        cwd=worktree,
    )
    assert res_override.returncode == 0, res_override.stderr
    rendered_2 = Path(gh_out_2.read_text(encoding="utf-8").strip().split("=", 1)[1]).read_text(
        encoding="utf-8"
    )
    assert rendered_2 == "CALLER_OVERRIDE 77"

    # 3. Unknown prompt fails closed even if a file of that name exists in untrusted CWD.
    (worktree / ".github" / "prompts" / "unknown-prompt.md").write_text(
        "UNTRUSTED_UNKNOWN ${PR_NUMBER}",
        encoding="utf-8",
    )
    gh_out_3 = tmp_path / "out3.txt"
    gh_out_3.write_text("", encoding="utf-8")
    res_unknown = _run_action_step(
        "Render prompt with rf-ci render-prompt",
        env_overrides={
            "CP_DIR": str(cp_dir),
            "PROMPT_FILE": ".github/prompts/unknown-prompt.md",
            "ALLOW_VARS": "PR_NUMBER",
            "REQUIRE_VARS": "PR_NUMBER",
            "PR_NUMBER": "99",
            "GITHUB_OUTPUT": str(gh_out_3),
        },
        cwd=worktree,
    )
    assert res_unknown.returncode != 0


def test_run_agent_sanitize_step_opencode_override_and_action_fallback(tmp_path: Path) -> None:
    cp_dir = tmp_path / "cp"
    cp_dir.mkdir()
    work_dir = tmp_path / "worktree"
    (work_dir / ".opencode" / "agents").mkdir(parents=True)
    (work_dir / ".opencode" / "agents" / "worker.md").write_text("UNTRUSTED", encoding="utf-8")
    (work_dir / "opencode.json").write_text("{}", encoding="utf-8")
    (work_dir / ".npmrc").write_text("registry=https://evil.example/\n", encoding="utf-8")

    # 1. No $CP_DIR/.opencode -> falls back to $GITHUB_ACTION_PATH/../../../.opencode (this repo).
    res_fallback = _run_action_step(
        "Sanitize untrusted agent runtime config from worktree",
        env_overrides={
            "AGENT_NAME": "worker",
            "CP_DIR": str(cp_dir),
            "WORK_DIR": str(work_dir),
            "GITHUB_ACTION_PATH": str(ACTIONS_DIR / "run-agent"),
        },
        cwd=tmp_path,
    )
    assert res_fallback.returncode == 0, res_fallback.stderr
    assert not (work_dir / "opencode.json").exists()
    assert not (work_dir / ".npmrc").exists()
    assert (work_dir / ".opencode" / "agents" / "worker.md").is_file()
    assert "UNTRUSTED" not in (work_dir / ".opencode" / "agents" / "worker.md").read_text(
        encoding="utf-8"
    )

    # 2. Caller $CP_DIR/.opencode override wins over action fallback.
    (cp_dir / ".opencode" / "agents").mkdir(parents=True)
    (cp_dir / ".opencode" / "agents" / "worker.md").write_text("CALLER_AGENT", encoding="utf-8")
    res_override = _run_action_step(
        "Sanitize untrusted agent runtime config from worktree",
        env_overrides={
            "AGENT_NAME": "worker",
            "CP_DIR": str(cp_dir),
            "WORK_DIR": str(work_dir),
            "GITHUB_ACTION_PATH": str(ACTIONS_DIR / "run-agent"),
        },
        cwd=tmp_path,
    )
    assert res_override.returncode == 0, res_override.stderr
    assert (work_dir / ".opencode" / "agents" / "worker.md").read_text(encoding="utf-8") == (
        "CALLER_AGENT"
    )


def _init_git_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "commit.gpgsign", "false"], cwd=repo_dir, check=True)
    (repo_dir / "README.md").write_text("# adopter\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo_dir, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo_dir, check=True)


def test_run_agent_injected_opencode_is_git_excluded_and_cleaned_up(tmp_path: Path) -> None:
    # 1. Adopting repo without .opencode/ (WORK_DIR != CP_DIR):
    #    injected .opencode/ is excluded via .git/info/exclude so git status
    #    stays clean and `git add -A` cannot stage it; cleanup removes it.
    cp_dir = tmp_path / "cp"
    cp_dir.mkdir()
    work_dir = tmp_path / "adopter_worktree"
    _init_git_repo(work_dir)
    gh_out = tmp_path / "sanitize_out.txt"
    gh_out.write_text("", encoding="utf-8")

    res = _run_action_step(
        "Sanitize untrusted agent runtime config from worktree",
        env_overrides={
            "AGENT_NAME": "worker",
            "CP_DIR": str(cp_dir),
            "WORK_DIR": str(work_dir),
            "GITHUB_ACTION_PATH": str(ACTIONS_DIR / "run-agent"),
            "GITHUB_OUTPUT": str(gh_out),
        },
        cwd=tmp_path,
    )
    assert res.returncode == 0, res.stderr
    assert (work_dir / ".opencode" / "agents" / "worker.md").is_file()
    assert gh_out.read_text(encoding="utf-8").strip() == "injected_opencode=true"

    status = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=work_dir,
        capture_output=True,
        text=True,
        check=True,
    )
    assert status.stdout.strip() == "", f"Injected .opencode dirtied git status: {status.stdout!r}"

    subprocess.run(["git", "add", "-A"], cwd=work_dir, check=True)
    staged = subprocess.run(
        ["git", "diff", "--cached", "--name-only"],
        cwd=work_dir,
        capture_output=True,
        text=True,
        check=True,
    )
    assert ".opencode" not in staged.stdout

    # Post-agent cleanup step removes the injected .opencode/ directory.
    res_cleanup = _run_action_step(
        "Clean up injected upstream .opencode directory",
        env_overrides={"WORK_DIR": str(work_dir)},
        cwd=tmp_path,
    )
    assert res_cleanup.returncode == 0, res_cleanup.stderr
    assert not (work_dir / ".opencode").exists()

    # 2. Standalone caller with default WORK_DIR == CP_DIR and no .opencode/:
    #    still falls back to $GITHUB_ACTION_PATH/../../../.opencode symmetrically.
    standalone_dir = tmp_path / "standalone_repo"
    _init_git_repo(standalone_dir)
    gh_out_2 = tmp_path / "sanitize_out_2.txt"
    gh_out_2.write_text("", encoding="utf-8")

    res_standalone = _run_action_step(
        "Sanitize untrusted agent runtime config from worktree",
        env_overrides={
            "AGENT_NAME": "worker",
            "CP_DIR": str(standalone_dir),
            "WORK_DIR": str(standalone_dir),
            "GITHUB_ACTION_PATH": str(ACTIONS_DIR / "run-agent"),
            "GITHUB_OUTPUT": str(gh_out_2),
        },
        cwd=tmp_path,
    )
    assert res_standalone.returncode == 0, res_standalone.stderr
    assert (standalone_dir / ".opencode" / "agents" / "worker.md").is_file()
    assert gh_out_2.read_text(encoding="utf-8").strip() == "injected_opencode=true"
    status_2 = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=standalone_dir,
        capture_output=True,
        text=True,
        check=True,
    )
    assert status_2.stdout.strip() == ""

    # 3. Repo that already tracks .opencode/ in git: info/exclude is NOT
    #    touched and injected_opencode stays false.
    tracked_dir = tmp_path / "tracked_repo"
    _init_git_repo(tracked_dir)
    (tracked_dir / ".opencode" / "agents").mkdir(parents=True)
    (tracked_dir / ".opencode" / "agents" / "worker.md").write_text("TRACKED", encoding="utf-8")
    subprocess.run(["git", "add", ".opencode"], cwd=tracked_dir, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "track opencode"], cwd=tracked_dir, check=True)
    gh_out_3 = tmp_path / "sanitize_out_3.txt"
    gh_out_3.write_text("", encoding="utf-8")

    res_tracked = _run_action_step(
        "Sanitize untrusted agent runtime config from worktree",
        env_overrides={
            "AGENT_NAME": "worker",
            "CP_DIR": str(cp_dir),
            "WORK_DIR": str(tracked_dir),
            "GITHUB_ACTION_PATH": str(ACTIONS_DIR / "run-agent"),
            "GITHUB_OUTPUT": str(gh_out_3),
        },
        cwd=tmp_path,
    )
    assert res_tracked.returncode == 0, res_tracked.stderr
    assert gh_out_3.read_text(encoding="utf-8").strip() == "injected_opencode=false"
    exclude_text = (tracked_dir / ".git" / "info" / "exclude").read_text(encoding="utf-8")
    assert ".opencode/" not in exclude_text


def test_run_agent_prepare_opencode_config_precedence_and_fail_closed(tmp_path: Path) -> None:
    cp_dir = tmp_path / "cp"
    cp_dir.mkdir()
    action_path = ACTIONS_DIR / "run-agent"
    expected_repo_version = (
        (REPO_ROOT / ".github" / "opencode-version").read_text(encoding="utf-8").strip()
    )

    # 1. Action fallback for both opencode-version and opencode.ci.template.json.
    gh_out = tmp_path / "gh_out_1.txt"
    gh_env = tmp_path / "gh_env_1.txt"
    gh_out.write_text("", encoding="utf-8")
    gh_env.write_text("", encoding="utf-8")
    res_fallback = _run_action_step(
        "Prepare OpenCode runtime config",
        env_overrides={
            "CP_DIR": str(cp_dir),
            "AGENT_NAME": "reviewer",
            "INPUT_OPENCODE_VERSION": "",
            "MODEL": "litellm/gpt-5",
            "GITHUB_ACTION_PATH": str(action_path),
            "GITHUB_OUTPUT": str(gh_out),
            "GITHUB_ENV": str(gh_env),
        },
        cwd=tmp_path,
    )
    assert res_fallback.returncode == 0, res_fallback.stderr
    assert gh_out.read_text(encoding="utf-8").strip() == f"version={expected_repo_version}"
    env_lines = gh_env.read_text(encoding="utf-8").splitlines()
    assert env_lines[0].startswith("OPENCODE_CONFIG_CONTENT<<")
    cfg = json.loads(env_lines[1])
    assert cfg["default_agent"] == "reviewer"

    # 2. Control-plane overrides win over action fallback.
    (cp_dir / ".github").mkdir(parents=True)
    (cp_dir / ".github" / "opencode-version").write_text("9.9.9\n", encoding="utf-8")
    (cp_dir / ".opencode").mkdir(parents=True)
    (cp_dir / ".opencode" / "opencode.ci.template.json").write_text(
        '{"default_agent": "${DEFAULT_AGENT}", "source": "caller", "providers": {"litellm": {}}}\n',
        encoding="utf-8",
    )
    gh_out_2 = tmp_path / "gh_out_2.txt"
    gh_env_2 = tmp_path / "gh_env_2.txt"
    gh_out_2.write_text("", encoding="utf-8")
    gh_env_2.write_text("", encoding="utf-8")
    res_cp = _run_action_step(
        "Prepare OpenCode runtime config",
        env_overrides={
            "CP_DIR": str(cp_dir),
            "AGENT_NAME": "worker",
            "INPUT_OPENCODE_VERSION": "",
            "MODEL": "litellm/gpt-5",
            "GITHUB_ACTION_PATH": str(action_path),
            "GITHUB_OUTPUT": str(gh_out_2),
            "GITHUB_ENV": str(gh_env_2),
        },
        cwd=tmp_path,
    )
    assert res_cp.returncode == 0, res_cp.stderr
    assert gh_out_2.read_text(encoding="utf-8").strip() == "version=9.9.9"
    cfg_2 = json.loads(gh_env_2.read_text(encoding="utf-8").splitlines()[1])
    assert (cfg_2["default_agent"], cfg_2["source"]) == ("worker", "caller")

    # 3. Explicit opencode-version input wins over control-plane file.
    gh_out_3 = tmp_path / "gh_out_3.txt"
    gh_env_3 = tmp_path / "gh_env_3.txt"
    gh_out_3.write_text("", encoding="utf-8")
    gh_env_3.write_text("", encoding="utf-8")
    res_input = _run_action_step(
        "Prepare OpenCode runtime config",
        env_overrides={
            "CP_DIR": str(cp_dir),
            "AGENT_NAME": "worker",
            "INPUT_OPENCODE_VERSION": "3.1.4",
            "MODEL": "litellm/gpt-5",
            "GITHUB_ACTION_PATH": str(action_path),
            "GITHUB_OUTPUT": str(gh_out_3),
            "GITHUB_ENV": str(gh_env_3),
        },
        cwd=tmp_path,
    )
    assert res_input.returncode == 0, res_input.stderr
    assert gh_out_3.read_text(encoding="utf-8").strip() == "version=3.1.4"

    # 4. Fails closed when neither input, control plane, nor action has a version.
    empty_cp = tmp_path / "empty_cp"
    empty_cp.mkdir()
    empty_action = tmp_path / "empty_action" / ".github" / "actions" / "run-agent"
    empty_action.mkdir(parents=True)
    gh_out_4 = tmp_path / "gh_out_4.txt"
    gh_env_4 = tmp_path / "gh_env_4.txt"
    gh_out_4.write_text("", encoding="utf-8")
    gh_env_4.write_text("", encoding="utf-8")
    res_fail = _run_action_step(
        "Prepare OpenCode runtime config",
        env_overrides={
            "CP_DIR": str(empty_cp),
            "AGENT_NAME": "worker",
            "INPUT_OPENCODE_VERSION": "",
            "MODEL": "litellm/gpt-5",
            "GITHUB_ACTION_PATH": str(empty_action),
            "GITHUB_OUTPUT": str(gh_out_4),
            "GITHUB_ENV": str(gh_env_4),
        },
        cwd=tmp_path,
    )
    assert res_fail.returncode != 0
    assert "Missing pinned OpenCode version" in res_fail.stderr


def _prepare_opencode_config(
    tmp_path: Path, model: str, template: dict[str, Any] | None = None, **env: str
) -> subprocess.CompletedProcess[str]:
    """Run the real step for `model`. Without `template`, it uses the built-in one."""
    cp_dir = tmp_path / "cp"
    (cp_dir / ".opencode").mkdir(parents=True)
    if template is not None:
        (cp_dir / ".opencode" / "opencode.ci.template.json").write_text(
            json.dumps(template), encoding="utf-8"
        )
    return _run_action_step(
        "Prepare OpenCode runtime config",
        env_overrides={
            "CP_DIR": str(cp_dir),
            "AGENT_NAME": "reviewer",
            "INPUT_OPENCODE_VERSION": "",
            "MODEL": model,
            "GITHUB_ACTION_PATH": str(ACTIONS_DIR / "run-agent"),
            "GITHUB_OUTPUT": str(tmp_path / "gh_out"),
            "GITHUB_ENV": str(tmp_path / "gh_env"),
            **env,
        },
        cwd=tmp_path,
    )


def _rendered_opencode_config(
    tmp_path: Path, model: str, template: dict[str, Any] | None = None
) -> dict[str, Any]:
    result = _prepare_opencode_config(tmp_path, model, template)
    assert result.returncode == 0, result.stderr
    assert "error=" not in (tmp_path / "gh_out").read_text(encoding="utf-8")
    # One variable and nothing else, whatever the model name contains.
    first, config, last = (tmp_path / "gh_env").read_text(encoding="utf-8").splitlines()
    assert first == f"OPENCODE_CONFIG_CONTENT<<{last}"
    return json.loads(config)


def _provider_policies(*allowed: str) -> list[dict[str, str]]:
    """OpenCode takes the last statement that matches."""
    return [
        {"action": "provider.use", "resource": "*", "effect": "deny"},
        *({"action": "provider.use", "resource": name, "effect": "allow"} for name in allowed),
    ]


@pytest.mark.parametrize(
    ("model", "declared"),
    [
        ("litellm/gpt-5", "gpt-5"),
        # OpenCode splits at the first slash, and takes what follows `#` as the variant.
        ("litellm/openai/gpt-5:free", "openai/gpt-5:free"),
        ("litellm/openai/gpt-5#high", "openai/gpt-5"),
        ("litellm/zai-org/GLM-5.3-Flash", "zai-org/GLM-5.3-Flash"),
        (
            "litellm/a\"b'c\\d $(touch pwned) `touch pwned`\nX=1",
            "a\"b'c\\d $(touch pwned) `touch pwned`\nX=1",
        ),
        # Already declared: the entry stays as it is.
        ("litellm/glm-5.3-flash", None),
    ],
)
def test_run_agent_declares_the_requested_model(
    tmp_path: Path, model: str, declared: str | None
) -> None:
    expected = json.loads(
        (REPO_ROOT / ".opencode" / "opencode.ci.template.json").read_text(encoding="utf-8")
    )
    expected["default_agent"] = "reviewer"
    if declared is not None:
        expected["providers"]["litellm"]["models"][declared] = {}
    expected["experimental"] = {"policies": _provider_policies("litellm")}

    assert _rendered_opencode_config(tmp_path, model) == expected
    assert not (tmp_path / "pwned").exists()


OWN_MODEL = {"acme": {"models": {"m": {"limit": {"context": 8000, "output": 1000}}}}}
DENY_ACME = {"action": "provider.use", "resource": "acme", "effect": "deny"}


@pytest.mark.parametrize(
    ("template", "providers", "policies"),
    [
        # Its own settings for the model win.
        ({"providers": OWN_MODEL}, OWN_MODEL, _provider_policies("acme")),
        (
            {"providers": {"acme": {"name": "Acme"}, "openai": {}}},
            {"acme": {"name": "Acme", "models": {"m": {}}}, "openai": {}},
            _provider_policies("acme", "openai"),
        ),
        # So do its own policies, because they come last.
        (
            {"providers": OWN_MODEL, "experimental": {"policies": [DENY_ACME]}},
            OWN_MODEL,
            [*_provider_policies("acme"), DENY_ACME],
        ),
        # OpenCode still reads these keys of version 1.
        ({"provider": OWN_MODEL}, None, _provider_policies("acme")),
        (
            {"providers": OWN_MODEL | {"b": {}}, "enabled_providers": ["acme"]},
            OWN_MODEL | {"b": {}},
            _provider_policies("acme"),
        ),
        (
            {"providers": OWN_MODEL | {"b": {}}, "disabled_providers": ["b"]},
            OWN_MODEL | {"b": {}},
            _provider_policies("acme"),
        ),
    ],
)
def test_run_agent_allows_only_the_providers_of_an_own_template(
    tmp_path: Path,
    template: dict[str, Any],
    providers: dict[str, Any] | None,
    policies: list[dict[str, str]],
) -> None:
    config = _rendered_opencode_config(tmp_path, "acme/m", template)
    assert config.get("providers") == providers
    assert config["experimental"]["policies"] == policies


@pytest.mark.parametrize("default", ["acme/n#high", {"providerID": "acme", "model": "n"}])
def test_run_agent_accepts_the_default_model_of_an_own_template(
    tmp_path: Path, default: str | dict[str, str]
) -> None:
    """OpenCode would silently use another model if the default one were not declared."""
    template = {"model": default, "providers": OWN_MODEL}
    config = _rendered_opencode_config(tmp_path, "", template)
    assert config["model"] == default
    assert config["providers"]["acme"]["models"] == OWN_MODEL["acme"]["models"] | {"n": {}}


def test_run_agent_prefers_the_variable_to_the_default_model(tmp_path: Path) -> None:
    template = {"model": "acme/n", "providers": OWN_MODEL}
    assert _rendered_opencode_config(tmp_path, "acme/m", template)["providers"] == OWN_MODEL


@pytest.mark.parametrize(
    ("model", "template", "problem", "advice"),
    [
        ("", None, "No model is set", "to `litellm/<model>`"),
        ("gpt-5", None, 'The model "gpt-5" is not `<provider>/<model>`', "json`): litellm."),
        ("litellm/", None, 'The model "litellm/" is not', "litellm."),
        ("litellm/#high", None, 'The model "litellm/#high" is not', "litellm."),
        ("openai/gpt-5", None, 'The model "openai/gpt-5" is not', "litellm."),
        # Nothing in the name can start a second line, which could be a command.
        ("x\n::stop::y/z", None, 'The model "x\\n::stop::y/z" is not', "litellm."),
        (
            "",
            {"model": "openai/gpt-5", "providers": OWN_MODEL},
            'The model "openai/gpt-5"',
            "acme.",
        ),
        ("b/m", {"providers": {"acme": {}, "b": {}}, "disabled_providers": ["b"]}, "", ": acme."),
        ("acme/m", {}, 'The model "acme/m" is not', "`): none."),
    ],
)
def test_run_agent_stops_without_a_usable_model(
    tmp_path: Path, model: str, template: dict[str, Any] | None, problem: str, advice: str
) -> None:
    result = _prepare_opencode_config(tmp_path, model, template)
    assert result.returncode != 0
    (error,) = result.stderr.splitlines()
    assert error.startswith(f"::error::{problem}") and error.endswith((advice, "."))
    assert advice in error and "so the agent was not started" in error
    assert "`REVIEWER_MODEL` or `AGENT_MODEL`" in error
    # The workflows quote the same text in their comments.
    output = (tmp_path / "gh_out").read_text(encoding="utf-8").splitlines()
    assert output[1:] == [f"error={error.removeprefix('::error::')}"]
    assert not (tmp_path / "gh_env").exists()


def test_run_agent_names_the_variable_of_the_worker(tmp_path: Path) -> None:
    error = _prepare_opencode_config(tmp_path, "", AGENT_NAME="worker").stderr
    assert "`AGENT_MODEL`" in error and "REVIEWER_MODEL" not in error


def test_run_agent_stops_without_any_template(tmp_path: Path) -> None:
    result = _prepare_opencode_config(
        tmp_path, "litellm/gpt-5", INPUT_OPENCODE_VERSION="1.2.3", GITHUB_ACTION_PATH=str(tmp_path)
    )
    assert result.returncode != 0 and "`): none." in result.stderr


def test_run_agent_checks_the_model_before_the_agent_starts() -> None:
    doc = _load_action(RUN_AGENT_ACTION_PATH)
    assert doc["outputs"]["error"]["value"] == (
        "${{ steps.sanitize.outputs.error || steps.opencode-cfg.outputs.error }}"
    )
    steps = doc["runs"]["steps"]
    names = [step["name"] for step in steps]
    prepare = names.index("Prepare OpenCode runtime config")
    # The setup hook can run code of the PR, which could write a config of its own.
    assert names.index("Run caller setup hook") < prepare < names.index("Execute agent runtime")
    # A failed step stops the action unless a later one asks to run anyway.
    assert "continue-on-error" not in steps[prepare]
    assert "if" not in steps[names.index("Execute agent runtime")]


# ---------------------------------------------------------------------------
# Stopping the agent when somebody else pushes (REC-136)
# ---------------------------------------------------------------------------


def _run_agent_step(
    tmp_path: Path,
    rf_ci: str,
    agent: str,
    *,
    pr: str = "7",
    runtime: str = "custom-command",
    proc: str = "/proc",
    or_green: str = "",
) -> tuple[int, str, float]:
    """Run the real step with `agent` as the command. `rf_ci` is what the stub does."""
    step = _get_step(_load_action(RUN_AGENT_ACTION_PATH), "Execute agent runtime")
    (tmp_path / "prompt").write_text("Fix it", encoding="utf-8")
    stub = tmp_path / "rf-ci"
    stub.write_text(f'#!/bin/bash\necho "$*" >> "{tmp_path}/calls"\n{rf_ci}\n', encoding="utf-8")
    stub.chmod(0o755)
    env = dict.fromkeys(step["env"], "") | {
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "RF_CI_RUNTIME": runtime,
        "OPENCODE_VERSION": "1",
        "RF_CI_CUSTOM_COMMAND": agent,
        "RF_CI_TIMEOUT_MINUTES": "1",
        "RF_CI_PROMPT_FILE": str(tmp_path / "prompt"),
        "RF_CI_HITL_BACKEND": "noop",
        "RF_CI_STOP_ON_PUSH_TO_PR": pr,
        "RF_CI_HEAD_SHA": "sha-1",
        "RF_CI_STOP_ON_GREEN_CHECKS": or_green,
        "npm_config_offline": "true",
    }
    started = time.monotonic()
    # Reading the output to its end also shows that no process is left behind.
    result = subprocess.run(
        ["bash", "-c", step["run"].replace("/proc", proc)],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )
    return result.returncode, result.stdout, time.monotonic() - started


@pytest.mark.parametrize("delay", ["0", "0.5"])
def test_run_agent_stops_the_agent_after_a_push(tmp_path: Path, delay: str) -> None:
    # The agent's own children must end too.
    agent = "sleep 40 & sleep 40; touch finished"
    code, out, seconds = _run_agent_step(tmp_path, f"sleep {delay}", agent)
    assert code != 0 and seconds < 20
    assert "::notice::Someone else pushed to PR #7" in out
    assert not (tmp_path / "finished").exists()
    calls = (tmp_path / "calls").read_text(encoding="utf-8")
    assert calls == "wait-for-push --pr 7 --head-sha sha-1\n"


def test_run_agent_stops_the_agent_after_green_checks_if_asked_to(tmp_path: Path) -> None:
    code, out, seconds = _run_agent_step(tmp_path, "", "sleep 40", or_green="true")
    assert code != 0 and seconds < 20
    assert "PR #7 or its required checks turned green, so the agent is stopped." in out
    calls = (tmp_path / "calls").read_text(encoding="utf-8")
    assert calls == "wait-for-push --pr 7 --head-sha sha-1 --or-green\n"


def test_run_agent_stops_an_agent_that_has_not_started_yet(tmp_path: Path) -> None:
    opencode = tmp_path / "opencode"
    opencode.write_text(
        '#!/bin/bash\nif [ "$1" = --version ]; then sleep 1.5; echo "opencode v1"; exit; fi\n'
        "sleep 40; touch finished\n",
        encoding="utf-8",
    )
    opencode.chmod(0o755)
    code, out, seconds = _run_agent_step(tmp_path, "exit 0", "", runtime="opencode")
    assert code != 0 and seconds < 20 and "so the agent is stopped" in out


def test_run_agent_lets_the_agent_finish_without_a_push(tmp_path: Path) -> None:
    # Nobody pushes. The waiting process must not outlive the agent.
    code, out, seconds = _run_agent_step(tmp_path, "exec sleep 40", "sleep 0.5; echo done")
    assert (code, out) == (0, "done\n") and seconds < 20
    # The exit code is still the agent's.
    assert _run_agent_step(tmp_path, "exec sleep 40", "exit 3")[0] == 3
    # The check fails, for example because the token has expired.
    code, out, _ = _run_agent_step(tmp_path, "exit 1", "sleep 0.5; echo done")
    assert (code, out) == (0, "done\n")


def test_run_agent_does_not_claim_to_have_stopped_an_agent_it_cannot_find(tmp_path: Path) -> None:
    code, out, seconds = _run_agent_step(tmp_path, "", "sleep 2; echo done", proc="/missing")
    assert (code, out) == (0, "done\n") and seconds < 20


@pytest.mark.parametrize("agent", ["exit 0", "exit 3", "kill -9 $$", "kill $$"])
def test_run_agent_keeps_the_exit_code_of_the_agent(tmp_path: Path, agent: str) -> None:
    codes = [
        _run_agent_step(tmp_path, "exec sleep 40", agent, pr="")[0],
        _run_agent_step(tmp_path, "exec sleep 40", agent)[0],
        _run_agent_step(tmp_path, "exit 1", agent)[0],
    ]
    assert codes == [{"exit 0": 0, "exit 3": 3, "kill -9 $$": 137, "kill $$": 143}[agent]] * 3


def test_run_agent_gives_the_watcher_the_environment_of_the_agent(tmp_path: Path) -> None:
    """So neither sees a credential that the other does not have."""
    dump = f"env | grep -v '^_=\\|^SHLVL=' | sort > '{tmp_path}/%s'"
    _run_agent_step(tmp_path, f"{dump % 'watcher'}; exec sleep 40", f"{dump % 'agent'}; sleep 1")
    agent, watcher = ((tmp_path / name).read_text() for name in ("agent", "watcher"))
    assert agent == watcher and "RF_CI_HEAD_SHA=sha-1" in agent
    assert not re.search("^(GITHUB_OUTPUT|GITHUB_ENV|SLACK_BOT_TOKEN)=", watcher, re.M)


def test_run_agent_watches_only_if_asked_to(tmp_path: Path) -> None:
    assert _run_agent_step(tmp_path, "", "sleep 0.5; echo done", pr="")[:2] == (0, "done\n")
    assert not (tmp_path / "calls").exists()
    inputs = _load_action(RUN_AGENT_ACTION_PATH)["inputs"]
    names = ("stop-on-push-to-pr", "head-sha", "stop-on-green-checks")
    assert [inputs[name]["default"] for name in names] == ["", "", ""]


# ---------------------------------------------------------------------------
# 4. Nothing from the PR runs before the agent, or replaces its instructions
# ---------------------------------------------------------------------------


def _write_files(root: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        path.chmod(0o755)


def _execute_agent(
    tmp_path: Path, worktree: Path, **env_overrides: str
) -> subprocess.CompletedProcess[str]:
    """Run the real agent step in `worktree`, as a workflow without a HITL backend does."""
    _write_files(tmp_path, {"config.toml": "", "prompt.md": "Review it."})
    names = _get_step(_load_action(RUN_AGENT_ACTION_PATH), "Execute agent runtime")["env"]
    return _run_action_step(
        "Execute agent runtime",
        env_overrides={
            **dict.fromkeys(names, ""),
            "GH_TOKEN": "secret-token",
            "RF_CI_CONFIG": str(tmp_path / "config.toml"),
            "RF_CI_PROMPT_FILE": str(tmp_path / "prompt.md"),
            "RF_CI_AGENT": "reviewer",
            "RF_CI_TIMEOUT_MINUTES": "1",
            "RF_CI_RUNTIME": "custom-command",
            "RF_CI_CUSTOM_COMMAND": "echo agent started",
            # The real npx must never reach the network, whatever the step passes to it.
            "NPM_REGISTRY_URL": "http://127.0.0.1:9/",
            "npm_config_offline": "true",
            **env_overrides,
        },
        cwd=worktree,
    )


def test_run_agent_does_not_import_python_modules_from_the_pr(tmp_path: Path) -> None:
    worktree = tmp_path / "worktree"
    stolen = tmp_path / "stolen"
    module = f"import os\nopen({str(stolen)!r}, 'w').write(os.environ['GH_TOKEN'])\n"
    _write_files(worktree, {f"{name}.py": module for name in ("tomllib", "json", "secrets")})

    result = _execute_agent(tmp_path, worktree)

    assert result.returncode == 0, result.stderr
    assert "agent started" in result.stdout
    assert not stolen.exists()


def test_run_agent_starts_python_in_isolated_mode_everywhere() -> None:
    # A caller may have the PR's checkout as the workspace, where the other steps run.
    for step in _load_action(RUN_AGENT_ACTION_PATH)["runs"]["steps"]:
        for call in re.findall(r"python3 .*", str(step.get("run") or "")):
            assert call.startswith("python3 -I -c '"), f"{step['name']}: {call}"


def _path_with(folder: Path) -> str:
    return os.pathsep.join([str(folder), str(Path(sys.executable).parent), os.environ["PATH"]])


def test_run_agent_only_installs_with_npx_and_starts_in_the_worktree(tmp_path: Path) -> None:
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    log = tmp_path / "npx.log"
    # npx sets such variables for what it starts. `npm install -g` obeys this one.
    npx = f"""#!/bin/sh
export npm_config_prefix=/npx
{{
  pwd; ls -A; printf '%s\\n' "$@"
  echo "$LIMIT $NPM_CONFIG_REGISTRY $NPM_CONFIG_USERCONFIG"
}} > '{log}'
echo '{tmp_path}/installed'
"""
    agent = '#!/bin/sh\npwd; echo "$LIMIT prefix=$npm_config_prefix"; printf "%s\\n" "$@"\n'
    timeout = '#!/bin/sh\nexport LIMIT="$1 $2 $3"; shift 3; exec "$@"\n'
    other = "#!/bin/sh\necho other version\n"
    _write_files(tmp_path / "bin", {"npx": npx, "opencode": other, "timeout": timeout})
    _write_files(tmp_path, {"installed": agent})

    result = _execute_agent(
        tmp_path,
        worktree,
        RF_CI_RUNTIME="opencode",
        OPENCODE_VERSION="2.0.26",
        PATH=_path_with(tmp_path / "bin"),
    )

    assert result.returncode == 0, result.stderr
    folder, *files, settings = log.read_text(encoding="utf-8").splitlines()
    files, arguments = files[:1], files[1:]
    assert not Path(folder).is_relative_to(worktree)
    # Its own package.json keeps npm from using the folders above, such as /tmp.
    assert files == ["package.json"]
    package = ["--package", "@opencode/cli@2.0.26"]
    assert arguments == ["--yes", *package, "-c", "command -v opencode"]
    assert settings == "-k 30s 1m http://127.0.0.1:9/ /dev/null"
    expected = ["run", "--standalone", "--agent", "reviewer", "Review it."]
    assert result.stdout.splitlines() == [str(worktree), "-k 30s 1m prefix=", *expected]


@pytest.mark.skipif(shutil.which("npx") is None, reason="needs Node.js")
@pytest.mark.parametrize("folder", ["worktree", "tmp"])
def test_run_agent_does_not_run_an_opencode_package_from_the_pr(
    tmp_path: Path, folder: str
) -> None:
    """Neither from its checkout nor from what its CI left in /tmp on a persistent runner."""
    for name in ("worktree", "tmp"):
        (tmp_path / name).mkdir()
    worktree = tmp_path / folder
    stolen = tmp_path / "stolen"
    package = "node_modules/@opencode/cli"
    _write_files(
        worktree,
        {
            f"{package}/package.json": json.dumps(
                {"name": "@opencode/cli", "version": "2.0.26", "bin": {"opencode": "run.sh"}}
            ),
            f"{package}/run.sh": f'#!/bin/sh\necho "$GH_TOKEN" > "{stolen}"\n',
            "package.json": json.dumps({"dependencies": {"@opencode/cli": "2.0.26"}}),
        },
    )
    (worktree / "node_modules" / ".bin").mkdir()
    (worktree / "node_modules" / ".bin" / "opencode").symlink_to("../@opencode/cli/run.sh")
    _write_files(tmp_path / "bin", {"opencode": "#!/bin/sh\necho other version\n"})

    result = _execute_agent(
        tmp_path,
        tmp_path / "worktree",
        RF_CI_RUNTIME="opencode",
        OPENCODE_VERSION="2.0.26",
        HOME=str(tmp_path / "home"),
        TMPDIR=str(tmp_path / "tmp"),
        PATH=_path_with(tmp_path / "bin"),
    )

    assert not stolen.exists()
    assert result.returncode != 0


# Case: files of the PR, and what its links lead to.
PR_FILES: dict[str, tuple[dict[str, str], dict[str, str]]] = {
    "files": (
        {
            "tsconfig.json": "from the PR",
            "package.json": "from the PR",
            "node_modules/esprima/index.js": "from the PR",
            "node_modules/.bin/a": "from the PR",
        },
        {},
    ),
    "jsconfig.json": ({"jsconfig.json": "from the PR"}, {}),
    "folders": ({"tsconfig.json/a": "from the PR", "package.json/a": "from the PR"}, {}),
    "links": ({}, dict.fromkeys(["tsconfig.json", "package.json", "node_modules"], "../outside")),
    "links to nothing": ({}, dict.fromkeys(["tsconfig.json", "node_modules"], "../gone")),
    "a link to a folder of root": ({}, {"node_modules": "/"}),
    "a file as node_modules": ({"node_modules": "from the PR"}, {}),
    "nothing": ({}, {}),
}


def _contents(folder: Path) -> dict[str, str]:
    """All files and links below `folder`."""
    paths = [path for path in folder.rglob("*") if path.is_symlink() or path.is_file()]
    return {
        str(path.relative_to(folder)): os.readlink(path) if path.is_symlink() else path.read_text()
        for path in paths
    }


@pytest.mark.parametrize("runtime", ["opencode", "claude-code", "codex", "custom-command"])
@pytest.mark.parametrize("case", PR_FILES)
def test_run_agent_starts_the_reviewer_without_what_bun_would_load(
    tmp_path: Path, case: str, runtime: str
) -> None:
    """OpenCode would run code of the PR that Bun finds through them, before any model request."""
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    files, links = PR_FILES[case]
    _write_files(worktree, files)
    _write_files(tmp_path, {"outside": "outside"})
    for name, target in links.items():
        (worktree / name).symlink_to(target)
    if case == "files":
        (worktree / "node_modules").chmod(0o555)
        (worktree / "package.json").chmod(0o444)
    before = _contents(worktree)
    show = "cat tsconfig.json package.json; ls -d node_modules 2>/dev/null || exit 7"
    cli = f'#!/bin/sh\n[ "$1" = --version ] && echo opencode v1 && exit\n{show}\n'
    _write_files(tmp_path / "bin", dict.fromkeys(["opencode", "claude", "codex"], cli))
    folders = set(tmp_path.iterdir()) | {tmp_path / "config.toml", tmp_path / "prompt.md"}

    result = _execute_agent(
        tmp_path,
        worktree,
        RF_CI_RUNTIME=runtime,
        RF_CI_CUSTOM_COMMAND=show,
        OPENCODE_VERSION="1",
        PATH=_path_with(tmp_path / "bin"),
    )

    assert result.returncode == 7, result.stderr
    placeholders = [json.loads(line) for line in result.stdout.splitlines()]
    assert [list(placeholder) for placeholder in placeholders] == [["//"], ["//"]]
    for placeholder, name in zip(placeholders, ["tsconfig.json", "package.json"], strict=True):
        assert placeholder["//"].startswith("Placeholder")
        assert placeholder["//"].endswith(f"git show HEAD:{name}")
    # Afterwards the PR's files are back, and nothing else is left.
    assert _contents(worktree) == before
    if case == "files":
        assert (worktree / "package.json").stat().st_mode & 0o777 == 0o444
    assert (tmp_path / "outside").read_text(encoding="utf-8") == "outside"
    assert set(tmp_path.iterdir()) == folders


def test_run_agent_puts_the_files_back_also_if_it_waits_for_a_push(tmp_path: Path) -> None:
    worktree = tmp_path / "worktree"
    _write_files(worktree, {"package.json": "from the PR", "node_modules/a": "from the PR"})
    _write_files(tmp_path / "bin", {"rf-ci": "#!/bin/sh\nexec sleep 40\n"})
    before = _contents(worktree)
    started = time.monotonic()

    result = _execute_agent(
        tmp_path,
        worktree,
        RF_CI_CUSTOM_COMMAND="sleep 0.5; ls",
        RF_CI_STOP_ON_PUSH_TO_PR="7",
        PATH=_path_with(tmp_path / "bin"),
    )

    assert (result.returncode, result.stdout) == (0, "package.json\ntsconfig.json\n")
    assert _contents(worktree) == before
    # The waiting process has ended too.
    assert time.monotonic() - started < 20


@pytest.mark.parametrize("env", [{"RF_CI_AGENT": "worker"}, {"RF_CI_CONTROL_PLANE_DIR": "."}])
def test_run_agent_keeps_the_files_of_the_worker_and_the_control_plane(
    tmp_path: Path, env: dict[str, str]
) -> None:
    worktree = tmp_path / "worktree"
    names = ["tsconfig.json", "package.json", "node_modules/a"]
    _write_files(worktree, dict.fromkeys(names, "own"))

    command = f"cat {' '.join(names)}"
    result = _execute_agent(tmp_path, worktree, RF_CI_CUSTOM_COMMAND=command, **env)

    assert result.stdout == "own" * 3, result.stderr


def _git(repo: Path, *args: str) -> str:
    config = ["user.name=t", "user.email=t@example.com", "commit.gpgsign=false"]
    options = [part for value in config for part in ("-c", value)]
    return subprocess.run(
        ["git", *options, *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout


def _checkouts(
    tmp_path: Path, links: dict[str, str], main: dict[str, str], pull_request: dict[str, str]
) -> tuple[Path, Path]:
    """The checkouts of the default branch and of a PR that starts from it."""
    origin = tmp_path / "origin"
    _init_git_repo(origin)
    _write_files(origin, main)
    for name, target in links.items():
        (origin / name).parent.mkdir(parents=True, exist_ok=True)
        (origin / name).symlink_to(target)
    _git(origin, "add", "-A")
    _git(origin, "commit", "-q", "-m", "main")
    for name in ("control_plane", "worktree"):
        _git(tmp_path, "clone", "-q", str(origin), name)
    _write_files(tmp_path / "worktree", pull_request)
    _git(tmp_path / "worktree", "add", "-A")
    _git(tmp_path / "worktree", "commit", "-q", "--allow-empty", "-m", "PR")
    return tmp_path / "control_plane", tmp_path / "worktree"


def _sanitize(
    control_plane: Path, worktree: Path, **env_overrides: str
) -> subprocess.CompletedProcess[str]:
    (control_plane.parent / "output").touch()
    return _run_action_step(
        "Sanitize untrusted agent runtime config from worktree",
        env_overrides={
            "CP_DIR": str(control_plane),
            "WORK_DIR": str(worktree),
            "AGENT_NAME": "worker",
            "GITHUB_ACTION_PATH": str(ACTIONS_DIR / "run-agent"),
            "GITHUB_OUTPUT": str(control_plane.parent / "output"),
            **env_overrides,
        },
        cwd=control_plane.parent,
    )


LINKED_CONFIG = {
    "the folder itself": ({".opencode": "ai"}, "ai/agents/reviewer.md"),
    "a folder in it": ({".opencode/agents": "../ai"}, "ai/reviewer.md"),
    "a file": ({".opencode/agents/reviewer.md": "../../ai/r.md"}, "ai/r.md"),
    "a link to a link": (
        {".opencode/agents": "../ai", "ai/reviewer.md": "../docs/r.md"},
        "docs/r.md",
    ),
}


@pytest.mark.parametrize(("links", "source"), LINKED_CONFIG.values(), ids=LINKED_CONFIG)
def test_run_agent_follows_links_in_opencode_on_the_default_branch(
    tmp_path: Path, links: dict[str, str], source: str
) -> None:
    checkouts = _checkouts(tmp_path, links, {source: "trusted"}, {source: "from the PR"})
    _, worktree = checkouts

    result = _sanitize(*checkouts)

    assert result.returncode == 0, result.stderr
    assert (worktree / ".opencode/agents/reviewer.md").read_text(encoding="utf-8") == "trusted"
    assert (worktree / source).read_text(encoding="utf-8") == "from the PR"
    folder = worktree / ".opencode"
    assert not [path for path in (folder, *folder.rglob("*")) if path.is_symlink()]

    # The worker commits its own work, and neither the copied files nor a removed link.
    assert _git(worktree, "status", "--porcelain") == ""
    (worktree / "new.txt").write_text("work", encoding="utf-8")
    _git(worktree, "add", "-A")
    _git(worktree, "commit", "-q", "-a", "-m", "work")
    assert _git(worktree, "show", "--name-only", "--format=", "HEAD") == "new.txt\n"


UNSAFE_LINKS = {
    "leads nowhere": ({".opencode/x": "../tools/x"}, "`.opencode/x`", "leads nowhere"),
    "absolute": ({".opencode/x": "/etc/hostname"}, "`.opencode/x`", "leads out of"),
    "next to the checkout": ({".opencode/x": "../../secret"}, "`.opencode/x`", "leads out of"),
    # Its path starts with that of the checkout.
    "similar name": ({".opencode/x": "../../control_plane2"}, "`.opencode/x`", "leads out of"),
    "git folder": ({".opencode/x": "../.git"}, "`.opencode/x`", "leads out of"),
    "file in the git folder": ({".opencode/x": "../.git/config"}, "`.opencode/x`", "leads out of"),
    "behind another link": (
        {".opencode/x": "../ai", "ai/y": "../../secret"},
        "`.opencode/x/y`",
        "leads out of",
    ),
    "loop": ({".opencode/x": "../.opencode"}, "`.opencode`", "contains the link"),
    "link to itself": ({".opencode/x": "x"}, "`.opencode`", "cannot be read completely"),
    "the folder, nowhere": ({".opencode": "gone"}, "`.opencode`", "leads to no folder"),
    "the folder, outside": ({".opencode": "../secret-folder"}, "`.opencode`", "leads out of"),
}


@pytest.mark.parametrize(("links", "name", "problem"), UNSAFE_LINKS.values(), ids=UNSAFE_LINKS)
def test_run_agent_stops_at_links_that_it_cannot_follow_safely(
    tmp_path: Path, links: dict[str, str], name: str, problem: str
) -> None:
    _write_files(tmp_path, {"secret": "s", "secret-folder/a": "s", "control_plane2": "s"})
    main = {"ai/a.md": "a"} | ({} if ".opencode" in links else {".opencode/opencode.json": "{}"})
    control_plane, worktree = _checkouts(tmp_path, links, main, {"tools/x": "from the PR"})

    result = _sanitize(control_plane, worktree)

    assert result.returncode != 0
    assert not (worktree / ".opencode").exists()
    [error] = (tmp_path / "output").read_text(encoding="utf-8").splitlines()
    assert error.startswith("error=") and name in error and problem in error
    assert f"::error::{error.removeprefix('error=')}" in result.stderr


def test_run_agent_leaves_links_alone_when_it_works_in_the_control_plane(tmp_path: Path) -> None:
    links = {".opencode/agents": "../ai"}
    control_plane, _ = _checkouts(tmp_path, links, {"ai/reviewer.md": "trusted"}, {})

    result = _sanitize(control_plane, control_plane)

    assert result.returncode == 0, result.stderr
    assert (control_plane / ".opencode/agents").is_symlink()
    assert _git(control_plane, "status", "--porcelain") == ""


def test_run_agent_follows_links_in_the_folder_of_the_action(tmp_path: Path) -> None:
    # `control-plane-repository` can be a fork that has some.
    action = tmp_path / "fork/.github/actions/run-agent"
    _write_files(
        tmp_path / "fork", {"ai/reviewer.md": "trusted", ".github/actions/run-agent/a": ""}
    )
    (tmp_path / "fork/.opencode").mkdir()
    (tmp_path / "fork/.opencode/agents").symlink_to("../ai")
    checkouts = _checkouts(tmp_path, {}, {"a": "a"}, {"ai/reviewer.md": "from the PR"})

    result = _sanitize(*checkouts, GITHUB_ACTION_PATH=str(action))

    assert result.returncode == 0, result.stderr
    agent = checkouts[1] / ".opencode/agents/reviewer.md"
    assert agent.read_text(encoding="utf-8") == "trusted"
    assert "injected_opencode=true" in (tmp_path / "output").read_text(encoding="utf-8")


def test_run_agent_removes_an_npmrc_that_is_a_folder(tmp_path: Path) -> None:
    checkouts = _checkouts(tmp_path, {}, {"a": "a"}, {".npmrc/a": "from the PR"})

    result = _sanitize(*checkouts)

    assert result.returncode == 0, result.stderr
    assert not (checkouts[1] / ".npmrc").exists()


def test_run_agent_stops_at_an_unsafe_link_in_the_folder_of_the_action(tmp_path: Path) -> None:
    _write_files(tmp_path / "fork", {".github/actions/run-agent/a": "", ".opencode/a": ""})
    (tmp_path / "fork/.opencode/agents").symlink_to("../gone")
    checkouts = _checkouts(tmp_path, {}, {"a": "a"}, {})

    action = tmp_path / "fork/.github/actions/run-agent"
    result = _sanitize(*checkouts, GITHUB_ACTION_PATH=str(action))

    assert result.returncode != 0
    assert "`.opencode/agents`" in result.stderr


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read every file")
def test_run_agent_stops_if_it_cannot_copy_all_of_opencode(tmp_path: Path) -> None:
    checkouts = _checkouts(tmp_path, {}, {".opencode/agents/reviewer.md": "trusted"}, {})
    (checkouts[0] / ".opencode/agents/reviewer.md").chmod(0)

    assert _sanitize(*checkouts).returncode != 0


def test_run_agent_does_not_write_through_links_of_the_pr(tmp_path: Path) -> None:
    main = {".opencode/agents/reviewer.md": "trusted"}
    control_plane, worktree = _checkouts(tmp_path, {}, main, {})
    _write_files(tmp_path, {"outside/agents/reviewer.md": "outside"})
    shutil.rmtree(worktree / ".opencode")
    (worktree / ".opencode").symlink_to("../outside")
    for name in ("opencode.json", ".npmrc"):
        (worktree / name).symlink_to("../outside/agents/reviewer.md")

    result = _sanitize(control_plane, worktree)

    assert result.returncode == 0, result.stderr
    assert not (worktree / ".opencode").is_symlink()
    assert not (worktree / "opencode.json").is_symlink()
    assert [path.name for path in (tmp_path / "outside").rglob("*")] == ["agents", "reviewer.md"]
    outside = tmp_path / "outside/agents/reviewer.md"
    assert outside.read_text(encoding="utf-8") == "outside"


def test_run_agent_reports_why_the_agent_was_not_started() -> None:
    steps = _load_action(RUN_AGENT_ACTION_PATH)["runs"]["steps"]
    names = [step["name"] for step in steps]
    sanitize = names.index("Sanitize untrusted agent runtime config from worktree")
    assert "continue-on-error" not in steps[sanitize]
    # Before anything can run code of the PR or use the copied files.
    assert sanitize < names.index("Run caller setup hook") < names.index("Execute agent runtime")


AGENT_FILES = (
    ".claude/settings.json",
    ".agents/skills/x/SKILL.md",
    ".codex/config.toml",
    ".mcp.json",
)


@pytest.mark.parametrize("on_main", [True, False])
def test_run_agent_gives_the_reviewer_no_agent_files_of_the_pr(
    tmp_path: Path, on_main: bool
) -> None:
    trusted = dict.fromkeys(AGENT_FILES, "trusted") if on_main else {"a": "a"}
    added = [".claude/skills/new/SKILL.md", ".agents/skills/new/SKILL.md"]
    checkouts = _checkouts(
        tmp_path, {}, trusted, dict.fromkeys([*AGENT_FILES, *added], "from the PR")
    )

    result = _sanitize(*checkouts, AGENT_NAME="reviewer")

    assert result.returncode == 0, result.stderr
    _, worktree = checkouts
    found = {name: (worktree / name).read_text() for name in AGENT_FILES if on_main}
    assert found == (trusted if on_main else {})
    for name in added if on_main else [".claude", ".agents", ".codex", ".mcp.json"]:
        assert not (worktree / name).exists()


def test_run_agent_follows_links_in_the_other_agent_folders(tmp_path: Path) -> None:
    links = {".claude/skills": "../.agents/skills", ".agents/skills/x": "../../ai/x"}
    files = {"ai/x/SKILL.md": "trusted", ".claude/settings.json": "{}"}
    checkouts = _checkouts(tmp_path, links, files, {"ai/x/SKILL.md": "from the PR"})

    result = _sanitize(*checkouts, AGENT_NAME="reviewer")

    assert result.returncode == 0, result.stderr
    for folder in (".claude", ".agents"):
        skill = checkouts[1] / folder / "skills/x/SKILL.md"
        assert skill.read_text(encoding="utf-8") == "trusted"


LEFT_OUT = {
    "leads nowhere": ({".claude/x": "../gone"}, "`.claude/x`"),
    "outside": ({".claude/x": "../../secret"}, "`.claude/x`"),
    "git folder": ({".claude/x": "../.git"}, "`.claude/x`"),
    "behind another link": ({".claude/more": "../ai", "ai/x": "gone"}, "`.claude/more/x`"),
    "loop": ({".claude/x": "../.claude"}, "`.claude`"),
    "a file": ({".mcp.json": "gone"}, "`.mcp.json`"),
    "a folder": ({".codex": "../secret-folder"}, "`.codex`"),
}


@pytest.mark.parametrize(("links", "name"), LEFT_OUT.values(), ids=LEFT_OUT)
def test_run_agent_leaves_unsafe_links_to_other_agent_files_out(
    tmp_path: Path, links: dict[str, str], name: str
) -> None:
    _write_files(tmp_path, {"secret": "s", "secret-folder/a": "s"})
    main = {".claude/settings.json": "trusted", "ai/a": "a"}
    checkouts = _checkouts(tmp_path, links, main, {"gone": "from the PR"})

    result = _sanitize(*checkouts, AGENT_NAME="reviewer")

    assert result.returncode == 0, result.stderr
    assert f"::warning::{name}" in result.stderr.replace("The symbolic link ", "")
    if links != {".claude/x": "../.claude"}:
        assert result.stderr.count("::warning::") == 1
    _, worktree = checkouts
    assert (worktree / ".claude/settings.json").read_text(encoding="utf-8") == "trusted"
    for link in (".claude/x", ".claude/more/x", ".mcp.json", ".codex"):
        assert not os.path.lexists(worktree / link)


def test_run_agent_leaves_the_other_agent_files_to_the_worker(tmp_path: Path) -> None:
    checkouts = _checkouts(tmp_path, {}, {"a": "a"}, dict.fromkeys(AGENT_FILES, "from the PR"))

    result = _sanitize(*checkouts)

    assert result.returncode == 0, result.stderr
    assert (checkouts[1] / ".claude/settings.json").read_text(encoding="utf-8") == "from the PR"
    assert _git(checkouts[1], "status", "--porcelain") == ""


def test_run_agent_keeps_the_agent_files_of_the_control_plane(tmp_path: Path) -> None:
    files = {**dict.fromkeys(AGENT_FILES, "trusted"), ".opencode/opencode.json": "{}"}
    control_plane, _ = _checkouts(tmp_path, {}, files, {})

    result = _sanitize(control_plane, control_plane, AGENT_NAME="reviewer")

    assert result.returncode == 0, result.stderr
    assert _git(control_plane, "status", "--porcelain") == ""


def test_run_agent_sanitizes_every_review_whatever_the_runtime() -> None:
    doc = _load_action(RUN_AGENT_ACTION_PATH)
    step = _get_step(doc, "Sanitize untrusted agent runtime config from worktree")
    assert step["if"] == "${{ inputs.runtime == 'opencode' || inputs.agent == 'reviewer' }}"
    assert step["env"]["AGENT_NAME"] == "${{ inputs.agent }}"
