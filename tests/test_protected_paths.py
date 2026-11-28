"""Tests for fail-closed protected-path diff scanning."""

from __future__ import annotations

import pytest

from recursion_foundry_ci.config import Config
from recursion_foundry_ci.github import GitHubAPIError
from recursion_foundry_ci.protected_paths import (
    find_protected_path_violations,
    scan_compare_protected_paths,
    scan_pr_protected_paths,
)
from tests.conftest import FakeGitHubClient


def test_find_protected_path_violations_matches_all_defaults(sample_config: Config) -> None:
    res = find_protected_path_violations(
        [
            "src/app.py",
            ".github/workflows/ci.yml",
            ".github/actions/run/action.yml",
            ".opencode/agents/worker.md",
            ".agentic-ci.toml",
            "docs/readme.md",
        ],
        sample_config.security.protected_paths,
    )
    assert res.clean is False
    assert res.violations == (
        ".github/workflows/ci.yml",
        ".github/actions/run/action.yml",
        ".opencode/agents/worker.md",
        ".agentic-ci.toml",
    )


def test_scan_compare_and_pr_files_detect_renames_and_fail_closed(
    fake_client: FakeGitHubClient,
    sample_config: Config,
) -> None:
    fake_client.compares[("main", "agent/issue-5")] = {
        "files": [
            {"filename": "src/service.py"},
            {"filename": "tests/test_service.py"},
        ]
    }
    clean = scan_compare_protected_paths(
        fake_client, "org/repo", "main", "agent/issue-5", sample_config.security.protected_paths
    )
    assert clean.clean is True
    assert clean.scanned_count == 2

    # Rename out of a protected path must still be caught!
    fake_client.pr_files[5] = [
        {
            "filename": "scripts/moved.yml",
            "previous_filename": ".github/workflows/ci.yml",
        }
    ]
    renamed = scan_pr_protected_paths(
        fake_client, "org/repo", 5, sample_config.security.protected_paths
    )
    assert renamed.clean is False
    assert ".github/workflows/ci.yml" in renamed.violations

    # Missing `files` key in compare payload must fail closed
    fake_client.compares[("main", "broken")] = {"status": "ahead"}
    with pytest.raises(GitHubAPIError, match="missing 'files'"):
        scan_compare_protected_paths(
            fake_client, "org/repo", "main", "broken", sample_config.security.protected_paths
        )


def test_compare_truncation_fails_closed(
    fake_client: FakeGitHubClient, sample_config: Config
) -> None:
    """The compare API caps at 300 files with no truncation flag — refuse to scan."""
    fake_client.compares[("main", "feature")] = {
        "files": [
            {"filename": f"src/file_{i}.py", "status": "modified"} for i in range(300)
        ],
    }
    with pytest.raises(GitHubAPIError, match="truncated|fail-closed"):
        scan_compare_protected_paths(
            fake_client, "org/repo", "main", "feature", sample_config.security.protected_paths
        )
