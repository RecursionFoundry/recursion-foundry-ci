"""Tests for `UrllibGitHubClient` automatic pagination, GraphQL, and fail-closed errors."""

from __future__ import annotations

import http.client
import io
import json
import ssl
import urllib.error
from typing import Any

import pytest

from recursion_foundry_ci.github import (
    GitHubAPIError,
    UrllibGitHubClient,
    parse_next_link,
)


class _FakeResponse:
    def __init__(self, body: Any, headers: dict[str, str] | None = None, status: int = 200) -> None:
        self._bytes = b"" if body is None else json.dumps(body).encode("utf-8")
        self.headers = headers or {}
        self.status = status

    def read(self) -> bytes:
        return self._bytes

    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, *args: object) -> None:
        return None


def test_parse_next_link() -> None:
    header = (
        '<https://api.github.com/repos/o/r/pulls/1/reviews?per_page=100&page=2>; rel="next", '
        '<https://api.github.com/repos/o/r/pulls/1/reviews?per_page=100&page=5>; rel="last"'
    )
    assert (
        parse_next_link(header)
        == "https://api.github.com/repos/o/r/pulls/1/reviews?per_page=100&page=2"
    )
    assert parse_next_link('<https://api.github.com/x?page=1>; rel="prev"') is None
    assert parse_next_link(None) is None


def test_list_open_issues_label_filter_drops_prs_and_limits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_urls: list[str] = []

    def fake_urlopen(req: Any, timeout: int = 30) -> _FakeResponse:
        seen_urls.append(req.full_url)
        return _FakeResponse(
            [
                {"id": 1, "number": 7, "state": "open", "labels": [{"name": "Ready for work"}]},
                # PR-shaped payload surfaced by the Issues endpoint: must be dropped.
                {
                    "id": 2,
                    "number": 8,
                    "state": "open",
                    "labels": [{"name": "Ready for work"}],
                    "pull_request": {"url": "https://api.github.com/x"},
                },
                {"id": 3, "number": 9, "state": "open", "labels": [{"name": "Ready for work"}]},
            ]
        )

    client = UrllibGitHubClient(token="test-token")
    monkeypatch.setattr(client, "_open", lambda req: fake_urlopen(req))

    items = client.list_open_issues("org/repo", label="Ready for work", limit=2)
    assert seen_urls == [
        "https://api.github.com/repos/org/repo/issues?state=open&labels=Ready+for+work&per_page=100"
    ]
    # `limit` bounds pagination BEFORE filtering: the PR-shaped entry consumes
    # a pagination slot and is then dropped, so fewer candidates than `limit`
    # is the fail-closed direction (a PR never enters the issue intake path).
    assert [item["number"] for item in items] == [7]

    # Without a cap the same payload yields every true issue, PRs excluded.
    items = client.list_open_issues("org/repo", label="Ready for work")
    assert [item["number"] for item in items] == [7, 9]


def test_list_open_issues_without_label_lists_all_open_issues(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_urlopen(req: Any, timeout: int = 30) -> _FakeResponse:
        assert "labels=" not in req.full_url
        return _FakeResponse(
            [
                {"id": 1, "number": 1, "state": "open", "labels": []},
                {"id": 2, "number": 2, "state": "open", "labels": [], "pull_request": {}},
            ]
        )

    client = UrllibGitHubClient(token="test-token")
    monkeypatch.setattr(client, "_open", lambda req: fake_urlopen(req))
    items = client.list_open_issues("org/repo")
    assert [item["number"] for item in items] == [1]


def test_list_open_issues_errors_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_urlopen(req: Any, timeout: int = 30) -> _FakeResponse:
        raise urllib.error.HTTPError(
            req.full_url, 503, "Service Unavailable", {}, io.BytesIO(b"down")
        )

    client = UrllibGitHubClient(token="test-token")
    monkeypatch.setattr(client, "_open", lambda req: fake_urlopen(req))
    with pytest.raises(GitHubAPIError, match="HTTP 503"):
        client.list_open_issues("org/repo", label="Ready for work")


def test_list_open_issues_rejects_non_object_entries_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A hostile/buggy API returning JSON scalars where objects are expected
    # must surface as GitHubAPIError, not a bare TypeError later.
    def fake_urlopen(req: Any, timeout: int = 30) -> _FakeResponse:
        return _FakeResponse([None, 5, "str"])

    client = UrllibGitHubClient(token="test-token")
    monkeypatch.setattr(client, "_open", lambda req: fake_urlopen(req))
    with pytest.raises(GitHubAPIError, match="non-object entry"):
        client.list_open_issues("org/repo", label="Ready for work")


def test_automatic_pagination_across_reviews_and_enveloped_check_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_urls: list[str] = []

    def fake_urlopen(req: Any, timeout: int = 30) -> _FakeResponse:
        seen_urls.append(req.full_url)
        if "pulls/10/reviews" in req.full_url and "page=2" not in req.full_url:
            return _FakeResponse(
                [{"id": 1, "state": "CHANGES_REQUESTED"}],
                headers={
                    "Link": '<https://api.github.com/repos/org/repo/pulls/10/reviews?per_page=100&page=2>; rel="next"'
                },
            )
        if "pulls/10/reviews" in req.full_url and "page=2" in req.full_url:
            return _FakeResponse([{"id": 2, "state": "APPROVED"}])
        if "check-runs" in req.full_url and "page=2" not in req.full_url:
            return _FakeResponse(
                {"total_count": 2, "check_runs": [{"id": 10, "name": "Unit Tests"}]},
                headers={
                    "Link": '<https://api.github.com/repos/org/repo/commits/abc/check-runs?per_page=100&page=2>; rel="next"'
                },
            )
        if "check-runs" in req.full_url and "page=2" in req.full_url:
            return _FakeResponse({"total_count": 2, "check_runs": [{"id": 11, "name": "Lint"}]})
        raise AssertionError(f"Unexpected URL: {req.full_url}")

    client = UrllibGitHubClient(token="test-token")
    monkeypatch.setattr(client, "_open", lambda req: fake_urlopen(req))

    reviews = client.list_pr_reviews("org/repo", 10)
    assert [r["id"] for r in reviews] == [1, 2]

    checks = client.list_check_runs("org/repo", "abc")
    assert [c["name"] for c in checks] == ["Unit Tests", "Lint"]
    assert len(seen_urls) == 4


def test_http_errors_fail_closed_and_remove_label_tolerates_404(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_urlopen(req: Any, timeout: int = 30) -> _FakeResponse:
        if req.get_method() == "DELETE":
            raise urllib.error.HTTPError(
                req.full_url, 404, "Not Found", {}, io.BytesIO(b'{"message":"Not Found"}')
            )
        raise urllib.error.HTTPError(
            req.full_url, 502, "Bad Gateway", {}, io.BytesIO(b"upstream failure")
        )

    client = UrllibGitHubClient(token="test-token")
    monkeypatch.setattr(client, "_open", lambda req: fake_urlopen(req))

    # 404 on label delete is idempotent and ignored.
    client.remove_label("org/repo", 7, "ai-review-pending")

    # Non-404 (or any GET error) raises fail-closed GitHubAPIError.
    with pytest.raises(GitHubAPIError, match="HTTP 502"):
        client.get_issue("org/repo", 7)


def test_graphql_errors_raise_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_urlopen(req: Any, timeout: int = 30) -> _FakeResponse:
        return _FakeResponse({"data": None, "errors": [{"message": "rate limit exceeded"}]})

    client = UrllibGitHubClient(token="test-token")
    monkeypatch.setattr(client, "_open", lambda req: fake_urlopen(req))
    with pytest.raises(GitHubAPIError, match="GraphQL error"):
        client.graphql("query { viewer { login } }")


def test_http_api_url_rejected_fail_closed() -> None:
    # The bearer token must never be sent over plaintext transport.
    with pytest.raises(GitHubAPIError, match="https://"):
        UrllibGitHubClient(token="test-token", api_url="http://api.github.example")


def test_cross_origin_pagination_link_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_urlopen(req: Any, timeout: int = 30) -> _FakeResponse:
        return _FakeResponse(
            [{"id": 1}],
            headers={
                "Link": '<https://evil.example/repos/org/repo/pulls/1/reviews?page=2>; rel="next"'
            },
        )

    client = UrllibGitHubClient(token="test-token")
    monkeypatch.setattr(client, "_open", lambda req: fake_urlopen(req))
    with pytest.raises(GitHubAPIError, match="non-API origin"):
        client.list_pr_reviews("org/repo", 1)


def test_self_referential_pagination_link_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_urlopen(req: Any, timeout: int = 30) -> _FakeResponse:
        return _FakeResponse(
            [{"id": 1}],
            headers={
                "Link": '<https://api.github.com/repos/org/repo/pulls/1/reviews?per_page=100&page=2>; rel="next"'
            },
        )

    client = UrllibGitHubClient(token="test-token")
    monkeypatch.setattr(client, "_open", lambda req: fake_urlopen(req))
    with pytest.raises(GitHubAPIError, match="exceeded"):
        client.list_pr_reviews("org/repo", 1)


def test_empty_token_rejected() -> None:
    with pytest.raises(GitHubAPIError, match="token is required"):
        UrllibGitHubClient(token="   ")


def test_list_open_pull_requests_by_label_drops_plain_issues(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[str] = []
    malformed = {"number": None, "pull_request": {}}

    def fake_open(req: Any) -> _FakeResponse:
        seen.append(req.full_url)
        return _FakeResponse([{"number": 1}, {"number": 2, "pull_request": {}}, malformed, None])

    client = UrllibGitHubClient(token="test-token")
    monkeypatch.setattr(client, "_open", fake_open)
    # Malformed entries stay, so the watchdog can report them.
    assert client.list_open_pull_requests("org/repo", label="ai-pr") == [
        {"number": 2, "pull_request": {}},
        malformed,
        None,
    ]
    assert seen[0].startswith("https://api.github.com/repos/org/repo/issues?")
    assert "labels=ai-pr" in seen[0]
    assert "sort=created&direction=asc" in seen[0]


def test_list_open_pull_requests_without_label_uses_pulls_and_paginates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[str] = []

    def fake_open(req: Any) -> _FakeResponse:
        seen.append(req.full_url)
        if len(seen) == 1:
            link = '<https://api.github.com/repos/org/repo/pulls?page=2>; rel="next"'
            return _FakeResponse([{"number": 1}], headers={"Link": link})
        return _FakeResponse([{"number": 2}])

    client = UrllibGitHubClient(token="test-token")
    monkeypatch.setattr(client, "_open", fake_open)
    items = client.list_open_pull_requests("org/repo")
    assert [item["number"] for item in items] == [1, 2]
    assert seen[0].startswith("https://api.github.com/repos/org/repo/pulls?")
    assert "labels=" not in seen[0]
    assert "sort=created&direction=asc" in seen[0]


def test_is_workflow_active(monkeypatch: pytest.MonkeyPatch) -> None:
    client = UrllibGitHubClient(token="test-token")
    seen: list[str] = []

    def respond(state: _FakeResponse | int, content: _FakeResponse | int = 500) -> None:
        def fake_open(req: Any) -> _FakeResponse:
            seen.append(req.full_url.removeprefix("https://api.github.com/repos/org/repo/"))
            result = content if "/contents/" in req.full_url else state
            if isinstance(result, int):
                raise urllib.error.HTTPError(req.full_url, result, "err", {}, io.BytesIO(b""))
            return result

        monkeypatch.setattr(client, "_open", fake_open)

    active = _FakeResponse({"state": "active"})
    workflow_url = "actions/workflows/pr-approved.yml"
    contents_url = "contents/.github/workflows/pr-approved.yml"
    for responses, expected, urls in (
        ((active, _FakeResponse({"type": "file"})), True, [workflow_url, contents_url]),
        # Only ever ran from a PR branch: active, but not on the default branch.
        ((active, 404), False, [workflow_url, contents_url]),
        ((_FakeResponse({"state": "disabled_manually"}),), False, [workflow_url]),
        ((404,), False, [workflow_url]),
    ):
        seen.clear()
        respond(*responses)
        assert client.is_workflow_active("org/repo", "pr-approved.yml") is expected
        assert seen == urls

    for failure in (403, 500, _FakeResponse([])):
        respond(failure)
        with pytest.raises(GitHubAPIError):
            client.is_workflow_active("org/repo", "pr-approved.yml")
        respond(active, failure)
        with pytest.raises(GitHubAPIError):
            client.is_workflow_active("org/repo", "pr-approved.yml")


@pytest.mark.parametrize(
    "error",
    [
        http.client.RemoteDisconnected("closed"),
        http.client.IncompleteRead(b"partial"),
        ConnectionResetError(104, "reset"),
        ssl.SSLEOFError(8, "EOF"),
        TimeoutError("timed out"),
        urllib.error.URLError("refused"),
    ],
    ids=lambda error: type(error).__name__,
)
@pytest.mark.parametrize("fails_in", ["open", "read"])
def test_dropped_connection_is_an_api_error(
    monkeypatch: pytest.MonkeyPatch, error: Exception, fails_in: str
) -> None:
    def fail(*_: Any) -> Any:
        raise error

    def open_request(req: Any) -> _FakeResponse:
        if fails_in == "open":
            raise error
        response = _FakeResponse([])
        monkeypatch.setattr(response, "read", fail, raising=False)
        return response

    client = UrllibGitHubClient("token")
    monkeypatch.setattr(client, "_open", open_request)
    with pytest.raises(GitHubAPIError) as excinfo:
        client.list_check_runs("org/repo", "sha")
    # `evaluate-checks --wait` asks again after an error without a status code.
    assert excinfo.value.status_code is None
