"""Strict allowlisted prompt template renderer.

Replaces ONLY `${VAR}` where `VAR` is in `allowed_vars`.
Fails closed if any variable in `required_vars` is missing or empty.
Leaves shell `$foo`, `${UNRELATED}`, GraphQL `$owner`, and `$GITHUB_OUTPUT` untouched.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping

_VAR_TOKEN_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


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
