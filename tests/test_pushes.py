"""REC-136: telling the worker's pushes from other people's."""

from __future__ import annotations

from typing import Any

import pytest

from recursion_foundry_ci.config import Config
from recursion_foundry_ci.github import GitHubAPIError
from recursion_foundry_ci.pushes import NO_PUSHES, Pushes, read_pushes, wait_for_push
from tests.conftest import FakeGitHubClient


def _commits(config: Config, authors: str) -> dict[str, Any]:
    """`"wp"`: a commit by the worker, then one by a person. The last one is `head`."""
    emails = {"w": config.bots.commit_author_email.upper(), "p": "octocat@example.com"}
    commits = [
        {"sha": f"c{i}", "commit": {"committer": {"email": emails[author]}}}
        for i, author in enumerate(authors)
    ]
    if commits:
        commits[-1]["sha"] = "head"
    return {"commits": commits}


@pytest.mark.parametrize(
    ("authors", "expected"),
    [
        ("w", Pushes(by_worker=True)),
        ("ww", Pushes(by_worker=True)),
        ("p", Pushes(superseded=True)),
        ("wp", Pushes(by_worker=True, superseded=True)),
        # The worker went on from somebody else's commit.
        ("pw", Pushes(by_worker=True)),
        # A force push to an older commit.
        ("", Pushes(superseded=True)),
    ],
)
def test_read_pushes(
    fake_client: FakeGitHubClient, sample_config: Config, authors: str, expected: Pushes
) -> None:
    fake_client.compares["before", "head"] = _commits(sample_config, authors)
    assert read_pushes(fake_client, "org/repo", "before", "head", sample_config) == expected


def test_read_pushes_without_a_push_or_with_a_cut_off_list(
    fake_client: FakeGitHubClient, sample_config: Config
) -> None:
    # No request: there is nothing to compare.
    assert read_pushes(fake_client, "org/repo", "same", "same", sample_config) == NO_PUSHES
    # GitHub lists at most 250 commits, so the last one need not be the head.
    comparison = _commits(sample_config, "w")
    comparison["commits"][-1]["sha"] = "c250"
    fake_client.compares["before", "head"] = comparison
    assert read_pushes(fake_client, "org/repo", "before", "head", sample_config).superseded
    fake_client.compares["before", "head"] = {"commits": [{"sha": "head", "commit": None}]}
    assert read_pushes(fake_client, "org/repo", "before", "head", sample_config).superseded


def test_wait_for_push_ignores_the_worker_and_outages(
    fake_client: FakeGitHubClient, sample_config: Config
) -> None:
    fake_client.compares["start", "fix"] = _commits(sample_config, "w")
    fake_client.compares["start", "fix"]["commits"][-1]["sha"] = "fix"
    fake_client.compares["fix", "head"] = _commits(sample_config, "p")
    steps: list[Any] = [
        "start",
        GitHubAPIError("down", status_code=502),
        GitHubAPIError("network"),
        "fix",
        "fix",
        "head",
    ]
    sleeps: list[float] = []

    def next_step() -> None:
        step = steps.pop(0)
        fake_client.pr_errors = {1: step} if isinstance(step, Exception) else {}
        if isinstance(step, str):
            fake_client.prs[1] = {"head": {"sha": step}}

    def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        next_step()

    next_step()
    new_head = wait_for_push(fake_client, "org/repo", 1, "start", sample_config, sleep=sleep)
    assert new_head == "head"
    # One request of the App token's hourly 5,000 every 30 seconds.
    assert sleeps == [30] * 5


@pytest.mark.parametrize("status_code", [401, 403, 404])
def test_wait_for_push_gives_up_without_access(
    fake_client: FakeGitHubClient, sample_config: Config, status_code: int
) -> None:
    fake_client.pr_errors[1] = GitHubAPIError("no", status_code=status_code)
    with pytest.raises(GitHubAPIError):
        wait_for_push(fake_client, "org/repo", 1, "start", sample_config, sleep=pytest.fail)
