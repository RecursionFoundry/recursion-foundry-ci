"""Who pushed to a PR while a worker was running on it."""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from recursion_foundry_ci.checks import evaluate_checks_live
from recursion_foundry_ci.config import Config
from recursion_foundry_ci.github import GitHubAPIError, GitHubClient


@dataclass(frozen=True)
class Pushes:
    """What was pushed since a commit. The worker's commits have its committer email."""

    by_worker: bool = False  # at least one commit is the worker's
    superseded: bool = False  # the head is somebody else's commit, or an older one


NO_PUSHES = Pushes()


def pr_head_sha(pr_data: dict[str, Any]) -> str:
    return str(pr_data.get("headRefOid") or (pr_data.get("head") or {}).get("sha") or "")


def read_pushes(
    client: GitHubClient, repo: str, before_sha: str, head_sha: str, config: Config
) -> Pushes:
    if head_sha == before_sha:
        return NO_PUSHES
    worker_email = config.bots.commit_author_email.lower()

    def is_worker(commit: dict[str, Any]) -> bool:
        committer = (commit.get("commit") or {}).get("committer") or {}
        return str(committer.get("email") or "").lower() == worker_email

    commits = client.compare_commits(repo, before_sha, head_sha).get("commits") or []
    return Pushes(
        by_worker=any(map(is_worker, commits)),
        # After a force push to an older commit, there are no commits.
        superseded=not (commits and commits[-1].get("sha") == head_sha and is_worker(commits[-1])),
    )


def wait_for_push(
    client: GitHubClient,
    repo: str,
    pr_number: int,
    head_sha: str,
    config: Config,
    *,
    or_green: bool = False,
    interval_seconds: float = 60,
    sleep: Callable[[float], None] = time.sleep,
) -> str:
    """Return the head once somebody other than the worker has pushed to the PR.

    With `or_green`, also once the required checks of `head_sha` are green, unless the worker
    has pushed: then it may still be working on another commit.
    """
    start_sha = head_sha
    while True:
        try:
            live = pr_head_sha(client.get_pull_request(repo, pr_number))
            if live and read_pushes(client, repo, head_sha, live, config).superseded:
                return live
            if (
                or_green
                and live == start_sha
                and evaluate_checks_live(client, repo, live, config.checks).all_green
            ):
                return live
        except GitHubAPIError as exc:
            # Asking again helps after a network or server error only.
            if exc.status_code is not None and exc.status_code < 500:
                raise
        else:
            head_sha = live or head_sha
        sleep(interval_seconds)
