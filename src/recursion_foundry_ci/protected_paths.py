"""Fail-closed protected-path diff scanner for branches (compare API) and PRs (files API)."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from recursion_foundry_ci.github import GitHubAPIError, GitHubClient

# GitHub's compare API returns at most 300 file entries per response with no
# truncation indicator; at/above this cap the file list may be incomplete.
_COMPARE_API_FILE_CAP = 300


@dataclass(frozen=True)
class ProtectedPathsResult:
    clean: bool
    violations: tuple[str, ...]
    scanned_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "clean": self.clean,
            "has_violations": not self.clean,
            "violations": list(self.violations),
            "scanned_count": self.scanned_count,
        }


def find_protected_path_violations(
    filenames: Sequence[str],
    patterns: Sequence[str],
) -> ProtectedPathsResult:
    """Match normalized repo-relative paths against configured protected-path regexes."""
    compiled = [re.compile(pat) for pat in patterns]
    violations: list[str] = []
    seen: set[str] = set()

    for raw_name in filenames:
        normalized = raw_name
        while normalized.startswith("./"):
            normalized = normalized[2:]
        normalized = normalized.lstrip("/")
        if any(regex.search(normalized) for regex in compiled) and normalized not in seen:
            seen.add(normalized)
            violations.append(normalized)

    return ProtectedPathsResult(
        clean=len(violations) == 0,
        violations=tuple(violations),
        scanned_count=len(filenames),
    )


def _extract_filenames(files: Any, source: str) -> list[str]:
    if not isinstance(files, list):
        raise GitHubAPIError(f"Expected list of changed files from {source}")
    names: list[str] = []
    for entry in files:
        if not isinstance(entry, dict) or not isinstance(entry.get("filename"), str):
            raise GitHubAPIError(f"Malformed file entry in {source}: {entry!r}")
        names.append(entry["filename"])
        # Also inspect previous_filename on renames so moving a file out of a protected
        # path cannot bypass the guard.
        prev = entry.get("previous_filename")
        if isinstance(prev, str) and prev:
            names.append(prev)
    return names


def scan_compare_protected_paths(
    client: GitHubClient,
    repo: str,
    base: str,
    head: str,
    patterns: Sequence[str],
) -> ProtectedPathsResult:
    """Scan `base...head` via the GitHub compare API (used by W1 post-push safety net).

    The compare API returns at most 300 file entries with no truncation flag. A diff
    at or above that cap may silently omit protected-path changes, so fail closed
    instead of scanning a partial file list.
    """
    comparison = client.compare_commits(repo, base, head)
    if "files" not in comparison:
        raise GitHubAPIError(
            f"Compare response for {repo} {base}...{head} missing 'files' list (fail-closed)"
        )
    files = comparison["files"]
    if isinstance(files, list) and len(files) >= _COMPARE_API_FILE_CAP:
        raise GitHubAPIError(
            f"Compare response for {repo} {base}...{head} returned {len(files)} files "
            f"(>= cap {_COMPARE_API_FILE_CAP}); the diff may be truncated — refusing to "
            "scan a partial file list (fail-closed). Use the paginated PR files API instead."
        )
    filenames = _extract_filenames(files, f"compare({base}...{head})")
    return find_protected_path_violations(filenames, patterns)


def scan_pr_protected_paths(
    client: GitHubClient,
    repo: str,
    pr_number: int,
    patterns: Sequence[str],
) -> ProtectedPathsResult:
    """Scan all paginated PR files (used by W3 post-A1 safety net)."""
    files = client.list_pr_files(repo, pr_number)
    filenames = _extract_filenames(files, f"pr_files(#{pr_number})")
    return find_protected_path_violations(filenames, patterns)
