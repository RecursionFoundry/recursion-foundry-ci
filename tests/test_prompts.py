"""Tests for strict allowlisted prompt template rendering."""

from __future__ import annotations

import pytest

from recursion_foundry_ci.prompts import PromptRenderError, render_prompt


def test_render_prompt_replaces_only_allowlisted_vars_and_preserves_shell_and_graphql() -> None:
    template = (
        "Fix PR #${PR_NUMBER} on branch ${BRANCH}.\n"
        "GraphQL: query($owner:String!, $name:String!) { repository(owner:$owner) { id } }\n"
        "Shell: echo \"$HOME\" \"${UNRELATED_ENV}\" >> $GITHUB_OUTPUT\n"
        "Optional note: ${OPTIONAL_NOTE}\n"
    )
    rendered = render_prompt(
        template,
        values={
            "PR_NUMBER": "42",
            "BRANCH": "agent/issue-42",
            "UNRELATED_ENV": "SHOULD_NOT_BE_EXPANDED",
        },
        allowed_vars={"PR_NUMBER", "BRANCH", "OPTIONAL_NOTE"},
        required_vars={"PR_NUMBER", "BRANCH"},
    )
    assert "Fix PR #42 on branch agent/issue-42." in rendered
    assert "query($owner:String!, $name:String!)" in rendered
    assert 'echo "$HOME" "${UNRELATED_ENV}" >> $GITHUB_OUTPUT' in rendered
    assert "Optional note: \n" in rendered


def test_render_prompt_no_recursive_expansion_and_fails_closed_on_missing_required() -> None:
    # Value containing `${BRANCH}` must NOT be expanded recursively.
    rendered = render_prompt(
        "Body: ${REVIEW_BODY} | Branch: ${BRANCH}",
        values={"REVIEW_BODY": "please check ${BRANCH}", "BRANCH": "agent/issue-7"},
        allowed_vars={"REVIEW_BODY", "BRANCH"},
        required_vars={"BRANCH"},
    )
    assert rendered == "Body: please check ${BRANCH} | Branch: agent/issue-7"

    with pytest.raises(PromptRenderError, match="Missing or empty required"):
        render_prompt(
            "PR ${PR_NUMBER}",
            values={"PR_NUMBER": "   "},
            allowed_vars={"PR_NUMBER"},
            required_vars={"PR_NUMBER"},
        )

    with pytest.raises(PromptRenderError, match="subset of allowed_vars"):
        render_prompt(
            "PR ${PR_NUMBER}",
            values={"PR_NUMBER": "1"},
            allowed_vars=set(),
            required_vars={"PR_NUMBER"},
        )
