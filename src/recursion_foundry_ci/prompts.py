"""Strict allowlisted prompt template renderer.

Replaces ONLY `${VAR}` where `VAR` is in `allowed_vars`.
Fails closed if any variable in `required_vars` is missing or empty.
Leaves shell `$foo`, `${UNRELATED}`, GraphQL `$owner`, and `$GITHUB_OUTPUT` untouched.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping
from importlib import resources
from pathlib import Path

_VAR_TOKEN_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")

# REC-89: default prompt templates shipped inside the installed rf-ci package
# (canonical source: src/recursion_foundry_ci/prompt_templates/). The repo's
# .github/prompts/ copies are a vendored dogfood mirror kept byte-identical by
# tests/test_release_and_packaging.py; adopters who never copy prompts still
# resolve every worker prompt from the wheel.
PROMPT_TEMPLATES_PACKAGE = "recursion_foundry_ci.prompt_templates"

_BUNDLED_PROMPTS: frozenset[str] = frozenset(
    {
        "w1-implement.md",
        "w2-review.md",
        "w3-address-feedback.md",
        "w5-ci-fix.md",
    }
)


class PromptResolutionError(ValueError):
    """Raised when a prompt template resolves to neither a caller override nor a bundled default."""


def bundled_prompt_names() -> frozenset[str]:
    """Names of the prompt templates bundled inside the installed rf-ci package."""
    return frozenset(_BUNDLED_PROMPTS)


def read_bundled_prompt(filename: str) -> str:
    """Read a bundled default prompt template from the installed package.

    Fail-closed: raises PromptResolutionError when `filename` is not a bundled
    default or the installed package does not carry prompt data (e.g. a
    hand-copied source tree without the package-data files).
    """
    if filename not in _BUNDLED_PROMPTS:
        raise PromptResolutionError(
            f"Not a bundled default prompt: {filename!r} "
            f"(bundled: {', '.join(sorted(_BUNDLED_PROMPTS))})"
        )
    if not filename.isascii() or "/" in filename or "\\" in filename or ".." in filename:
        # Belt-and-braces: the membership check above already rejects path
        # separators, but keep the guard explicit so this helper can never be
        # tricked into reading arbitrary package files.
        raise PromptResolutionError(f"Invalid bundled prompt name: {filename!r}")
    try:
        return (
            resources.files(PROMPT_TEMPLATES_PACKAGE).joinpath(filename).read_text(encoding="utf-8")
        )
    except (FileNotFoundError, ModuleNotFoundError) as exc:  # pragma: no cover - broken install
        raise PromptResolutionError(
            f"Bundled prompt data missing from installed package: {filename!r}"
        ) from exc


def resolve_prompt_template(
    prompt_file: str | Path,
    control_plane_dir: str | Path | None = None,
) -> Path:
    """Resolve a prompt reference to an on-disk template path, fail-closed.

    Resolution order (REC-81 design decision: caller override wins, bundled
    default is the fallback so adopting repos never copy prompt files):

    1. Absolute reference: must exist on disk (no implicit override).
    2. Upward-traversal guard: relative references containing `..` fail closed.
    3. Caller override (when `control_plane_dir` is supplied):
       `<control_plane_dir>/<prompt_file>` only — never falls through to CWD,
       preserving the trusted control-plane boundary against untrusted PR
       worktrees. Empty/whitespace string values fail closed.
    4. Working-directory reference (only when `control_plane_dir` is `None`):
       `<prompt_file>` relative to the current directory, when it exists.
    5. Bundled default: the packaged template with the same basename, when
       `basename` is one of the bundled defaults.
    6. Otherwise raise PromptResolutionError listing every attempted path.
    """
    ref = Path(prompt_file)
    attempted: list[str] = []

    if ref.is_absolute():
        attempted.append(str(ref))
        if ref.is_file():
            return ref
        raise PromptResolutionError(f"Prompt template not found: {ref}")

    if ".." in ref.parts:
        # Fail closed: a relative reference containing `..` could escape the
        # control-plane directory (or the working directory) entirely.
        raise PromptResolutionError(f"Prompt reference must not traverse upward with '..': {ref}")

    if control_plane_dir is not None:
        if isinstance(control_plane_dir, str):
            stripped_cp = control_plane_dir.strip()
            if not stripped_cp:
                raise PromptResolutionError("control_plane_dir must not be empty")
            cp_path = Path(stripped_cp)
        else:
            cp_path = control_plane_dir
        override = cp_path / ref
        attempted.append(str(override))
        if override.is_file():
            return override
    else:
        attempted.append(str(ref))
        if ref.is_file():
            return ref

    fallback_name = ref.name
    if fallback_name in _BUNDLED_PROMPTS:
        attempted.append(f"<bundled:{PROMPT_TEMPLATES_PACKAGE}/{fallback_name}>")
        try:
            bundled = resources.files(PROMPT_TEMPLATES_PACKAGE).joinpath(fallback_name)
        except ModuleNotFoundError:  # pragma: no cover - broken install
            bundled = None
        # materialize a real path only when the resource exists; imported
        # wheels always carry package data, source trees carry it in-tree.
        if bundled is not None and bundled.is_file():
            return Path(str(bundled))

    raise PromptResolutionError("Prompt template not found; tried: " + ", ".join(attempted))


class PromptRenderError(ValueError):
    """Raised when required template variables are missing/empty or config is invalid."""


def render_prompt(
    template_text: str,
    values: Mapping[str, str],
    allowed_vars: Collection[str],
    required_vars: Collection[str] = (),
) -> str:
    """Render `template_text` using strict allowlisted `${VAR}` substitution.

    - Every `var` in `required_vars` must also be in `allowed_vars` and present with
      a non-empty string value in `values` (otherwise raises `PromptRenderError`).
    - Any `${VAR}` whose name is in `allowed_vars` is substituted using `values.get(VAR, "")`.
    - Any `${OTHER}` not in `allowed_vars`, and any unbraced `$VAR`, is left verbatim.
    - Single-pass replacement guarantees substituted values containing `${OTHER_VAR}`
      are never recursively expanded.
    """
    allowed_set = set(allowed_vars)
    required_set = set(required_vars)

    not_allowed = sorted(required_set - allowed_set)
    if not_allowed:
        raise PromptRenderError(
            f"required_vars must be a subset of allowed_vars; disallowed: {', '.join(not_allowed)}"
        )

    missing_or_empty: list[str] = []
    for var in sorted(required_set):
        val = values.get(var)
        if val is None or not str(val).strip():
            missing_or_empty.append(var)
    if missing_or_empty:
        raise PromptRenderError(
            f"Missing or empty required prompt variable(s): {', '.join(missing_or_empty)}"
        )

    def _replace(match: re.Match[str]) -> str:
        var_name = match.group(1)
        if var_name not in allowed_set:
            return match.group(0)
        val = values.get(var_name)
        return "" if val is None else str(val)

    return _VAR_TOKEN_RE.sub(_replace, template_text)
