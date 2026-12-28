"""GitHub REST + GraphQL client abstraction with automatic pagination and fail-closed errors."""

from __future__ import annotations

import contextlib
import http.client
import json
import os
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Protocol, runtime_checkable

# Shared hardened HTTP plumbing lives in `_http.py` (also consumed by the
# Linear client); these re-exports keep the historical import paths working.
from recursion_foundry_ci._http import (
    DEFAULT_TIMEOUT_S,
    DEFAULT_USER_AGENT,
    _is_same_origin,
    _SameOriginRedirectHandler,
    parse_next_link,
)

DEFAULT_API_URL = "https://api.github.com"


class GitHubAPIError(RuntimeError):
    """Raised on any GitHub HTTP, network, JSON, or GraphQL failure (fail-closed)."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        url: str | None = None,
        body: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.url = url
        self.body = body


@runtime_checkable
class GitHubClient(Protocol):
    """Minimal GitHub API contract consumed by the state-machine modules."""

    def get_issue(self, repo: str, issue_number: int) -> dict[str, Any]: ...

    def list_open_issues(
        self,
        repo: str,
        *,
        label: str | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]: ...

    def get_pull_request(self, repo: str, pr_number: int) -> dict[str, Any]: ...

    def list_open_pull_requests(
        self,
        repo: str,
        *,
        label: str | None = None,
    ) -> list[dict[str, Any]]: ...

    def list_issue_comments(self, repo: str, issue_number: int) -> list[dict[str, Any]]: ...

    def post_issue_comment(self, repo: str, issue_number: int, body: str) -> dict[str, Any]: ...

    def add_labels(
        self, repo: str, issue_number: int, labels: list[str]
    ) -> list[dict[str, Any]]: ...

    def remove_label(self, repo: str, issue_number: int, label: str) -> None: ...

    def list_pr_reviews(self, repo: str, pr_number: int) -> list[dict[str, Any]]: ...

    def list_pr_files(self, repo: str, pr_number: int) -> list[dict[str, Any]]: ...

    def compare_commits(self, repo: str, base: str, head: str) -> dict[str, Any]: ...

    def list_check_runs(self, repo: str, ref: str) -> list[dict[str, Any]]: ...

    def list_check_suites(self, repo: str, ref: str) -> list[dict[str, Any]]: ...

    def get_commit(self, repo: str, sha: str) -> dict[str, Any]: ...

    def list_workflow_runs(
        self,
        repo: str,
        *,
        head_sha: str | None = None,
        branch: str | None = None,
        per_page: int = 30,
    ) -> list[dict[str, Any]]: ...

    def is_workflow_active(self, repo: str, filename: str) -> bool: ...

    def list_issue_events(
        self,
        repo: str,
        issue_number: int,
        *,
        per_page: int = 50,
    ) -> list[dict[str, Any]]: ...

    def graphql(self, query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]: ...


def _encode_path_segment(value: str) -> str:
    return urllib.parse.quote(value, safe="")


class UrllibGitHubClient:
    """Zero-dependency GitHub REST & GraphQL client built on `urllib.request`.

    Every list endpoint follows `Link: <...>; rel="next"` headers automatically so
    callers never suffer partial-page truncation bugs.
    """

    # Safety cap on `Link: rel="next"` pagination traversal: prevents self-
    # referential/hostile Link headers from looping forever (fail-closed).
    MAX_PAGES = 50

    def __init__(
        self,
        token: str,
        *,
        api_url: str = DEFAULT_API_URL,
        timeout_s: int = DEFAULT_TIMEOUT_S,
        user_agent: str = DEFAULT_USER_AGENT,
    ) -> None:
        if not token or not token.strip():
            raise GitHubAPIError("GitHub API token is required and cannot be empty")
        self._token = token.strip()
        if not api_url.lower().startswith("https://"):
            # The bearer token must never be sent over plaintext transport.
            raise GitHubAPIError(f"GitHub API URL must use https:// (got {api_url!r})")
        self._api_url = api_url.rstrip("/")
        self._timeout_s = timeout_s
        self._user_agent = user_agent
        self._opener = urllib.request.build_opener(_SameOriginRedirectHandler)

    def _open(self, req: urllib.request.Request) -> Any:
        """Perform the HTTP request via the hardened opener (patchable seam for tests)."""
        return self._opener.open(req, timeout=self._timeout_s)

    @classmethod
    def from_env(cls, *, token_env: str = "GH_TOKEN") -> UrllibGitHubClient:
        """Instantiate from environment (`GH_TOKEN` or `GITHUB_TOKEN`, `GITHUB_API_URL`)."""
        token = (
            os.environ.get(token_env, "").strip()
            or os.environ.get("GH_TOKEN", "").strip()
            or os.environ.get("GITHUB_TOKEN", "").strip()
        )
        api_url = os.environ.get("GITHUB_API_URL", DEFAULT_API_URL).strip() or DEFAULT_API_URL
        return cls(token=token, api_url=api_url)

    def _headers(self, has_body: bool = False) -> dict[str, str]:
        headers = {
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {self._token}",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": self._user_agent,
        }
        if has_body:
            headers["Content-Type"] = "application/json"
        return headers

    def _build_url(self, path_or_url: str, params: dict[str, Any] | None = None) -> str:
        if path_or_url.startswith("http://") or path_or_url.startswith("https://"):
            url = path_or_url
        else:
            url = f"{self._api_url}/{path_or_url.lstrip('/')}"
        if params:
            filtered = {k: v for k, v in params.items() if v is not None}
            if filtered:
                sep = "&" if "?" in url else "?"
                url = f"{url}{sep}{urllib.parse.urlencode(filtered)}"
        return url

    def _request(
        self,
        method: str,
        path_or_url: str,
        *,
        params: dict[str, Any] | None = None,
        payload: Any | None = None,
        allow_404: bool = False,
    ) -> tuple[Any, dict[str, str], int]:
        url = self._build_url(path_or_url, params)
        if not _is_same_origin(url, self._api_url):
            raise GitHubAPIError(
                f"Refusing to send an authenticated request to a non-API origin: {url}",
                url=url,
            )
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        req = urllib.request.Request(
            url,
            data=data,
            headers=self._headers(has_body=data is not None),
            method=method,
        )
        try:
            with self._open(req) as resp:
                status = getattr(resp, "status", 200)
                raw_bytes = resp.read()
                resp_headers = {k.lower(): v for k, v in resp.headers.items()}
        except urllib.error.HTTPError as exc:
            if allow_404 and exc.code == 404:
                return None, {}, 404
            err_body = ""
            with contextlib.suppress(Exception):
                err_body = exc.read().decode("utf-8", errors="replace")
            raise GitHubAPIError(
                f"GitHub API {method} {url} failed with HTTP {exc.code}: {err_body or exc.reason}",
                status_code=exc.code,
                url=url,
                body=err_body,
            ) from exc
        except urllib.error.URLError as exc:
            raise GitHubAPIError(
                f"GitHub API {method} {url} network error: {exc.reason}",
                url=url,
            ) from exc
        except TimeoutError as exc:
            raise GitHubAPIError(
                f"GitHub API {method} {url} timed out after {self._timeout_s}s",
                url=url,
            ) from exc
        except (http.client.HTTPException, OSError) as exc:
            # A connection that drops while the response is read raises neither of the above.
            raise GitHubAPIError(
                f"GitHub API {method} {url} connection error: {exc!r}",
                url=url,
            ) from exc

        if not raw_bytes:
            return None, resp_headers, status
        try:
            decoded = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise GitHubAPIError(
                f"GitHub API {method} {url} returned invalid JSON: {exc}",
                status_code=status,
                url=url,
            ) from exc
        return decoded, resp_headers, status

    def _paginate_list(
        self,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        envelope_key: str | None = None,
        max_items: int | None = None,
    ) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        next_url: str | None = path
        next_params: dict[str, Any] | None = dict(params or {})
        next_params.setdefault("per_page", 100)
        pages_followed = 0

        while next_url is not None:
            # Relative paths resolve against the API origin inside _request (which
            # re-checks origin after URL construction); only absolute Link URLs need
            # an explicit pre-flight origin check here.
            if next_url.startswith(("http://", "https://")) and not _is_same_origin(
                next_url, self._api_url
            ):
                raise GitHubAPIError(
                    "Refusing to follow pagination Link to a non-API origin: "
                    f"{next_url} (API origin: {self._api_url})"
                )
            if pages_followed >= self.MAX_PAGES:
                raise GitHubAPIError(
                    f"Pagination exceeded {self.MAX_PAGES} pages starting at {path}; "
                    "refusing to continue (possible self-referential Link header)."
                )
            pages_followed += 1
            data, headers, _ = self._request("GET", next_url, params=next_params)
            next_params = None  # Query params are already embedded in `Link` next URLs.
            if envelope_key is not None:
                if not isinstance(data, dict) or not isinstance(data.get(envelope_key), list):
                    raise GitHubAPIError(
                        f"Expected envelope key {envelope_key!r} list from {next_url}"
                    )
                page_items = data[envelope_key]
            else:
                if not isinstance(data, list):
                    raise GitHubAPIError(f"Expected JSON list from {next_url}")
                page_items = data

            results.extend(page_items)
            if max_items is not None and len(results) >= max_items:
                return results[:max_items]
            next_url = parse_next_link(headers.get("link"))

        return results

    def get_issue(self, repo: str, issue_number: int) -> dict[str, Any]:
        data, _, _ = self._request("GET", f"repos/{repo}/issues/{issue_number}")
        if not isinstance(data, dict):
            raise GitHubAPIError(f"Unexpected issue response for {repo}#{issue_number}")
        return data

    def list_open_issues(
        self,
        repo: str,
        *,
        label: str | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """List open issues, optionally filtered server-side by label.

        The Issues API supports server-side label filtering AND honors
        `max_items` during pagination, so intake listings are bounded by
        `limit` instead of fetching every open issue in the repo. Entries
        carrying a `pull_request` key are pull requests surfaced by the
        Issues endpoint and are dropped: returning fewer candidates is the
        fail-closed direction (a PR must never enter the issue intake path).
        """
        if label:
            items = self._paginate_list(
                f"repos/{repo}/issues",
                params={"state": "open", "labels": label, "per_page": 100},
                max_items=limit,
            )
        else:
            items = self._paginate_list(
                f"repos/{repo}/issues",
                params={"state": "open", "per_page": 100},
                max_items=limit,
            )
        filtered: list[dict[str, Any]] = []
        for item in items:
            if not isinstance(item, dict):
                # A valid-JSON but malformed payload (scalars where objects are
                # expected) must fail closed as an API error, not crash later
                # with a bare TypeError.
                raise GitHubAPIError(f"Unexpected non-object entry in issue list for {repo}")
            if "pull_request" not in item:
                filtered.append(item)
        return filtered

    def get_pull_request(self, repo: str, pr_number: int) -> dict[str, Any]:
        data, _, _ = self._request("GET", f"repos/{repo}/pulls/{pr_number}")
        if not isinstance(data, dict):
            raise GitHubAPIError(f"Unexpected PR response for {repo}#{pr_number}")
        return data

    def list_open_pull_requests(
        self,
        repo: str,
        *,
        label: str | None = None,
    ) -> list[dict[str, Any]]:
        # Oldest first, so a PR opened mid-pagination cannot shift later pages
        # and return the same PR twice.
        params = {"state": "open", "sort": "created", "direction": "asc", "per_page": 100}
        if not label:
            return self._paginate_list(f"repos/{repo}/pulls", params=params)

        # Only the Issues API filters by label server-side. Its payload has no
        # `head`, and it also returns plain issues, which are dropped here.
        items = self._paginate_list(f"repos/{repo}/issues", params={**params, "labels": label})
        return [item for item in items if not isinstance(item, dict) or "pull_request" in item]

    def list_issue_comments(self, repo: str, issue_number: int) -> list[dict[str, Any]]:
        return self._paginate_list(f"repos/{repo}/issues/{issue_number}/comments")

    def post_issue_comment(self, repo: str, issue_number: int, body: str) -> dict[str, Any]:
        data, _, _ = self._request(
            "POST",
            f"repos/{repo}/issues/{issue_number}/comments",
            payload={"body": body},
        )
        if not isinstance(data, dict):
            raise GitHubAPIError(f"Unexpected comment response for {repo}#{issue_number}")
        return data

    def add_labels(self, repo: str, issue_number: int, labels: list[str]) -> list[dict[str, Any]]:
        data, _, _ = self._request(
            "POST",
            f"repos/{repo}/issues/{issue_number}/labels",
            payload={"labels": labels},
        )
        if not isinstance(data, list):
            raise GitHubAPIError(f"Unexpected add_labels response for {repo}#{issue_number}")
        return data

    def remove_label(self, repo: str, issue_number: int, label: str) -> None:
        encoded = _encode_path_segment(label)
        self._request(
            "DELETE",
            f"repos/{repo}/issues/{issue_number}/labels/{encoded}",
            allow_404=True,
        )

    def list_pr_reviews(self, repo: str, pr_number: int) -> list[dict[str, Any]]:
        return self._paginate_list(f"repos/{repo}/pulls/{pr_number}/reviews")

    def list_pr_files(self, repo: str, pr_number: int) -> list[dict[str, Any]]:
        return self._paginate_list(f"repos/{repo}/pulls/{pr_number}/files")

    def compare_commits(self, repo: str, base: str, head: str) -> dict[str, Any]:
        spec = f"{_encode_path_segment(base)}...{_encode_path_segment(head)}"
        data, _, _ = self._request("GET", f"repos/{repo}/compare/{spec}")
        if not isinstance(data, dict):
            raise GitHubAPIError(f"Unexpected compare response for {repo} {base}...{head}")
        return data

    def list_check_runs(self, repo: str, ref: str) -> list[dict[str, Any]]:
        return self._paginate_list(
            f"repos/{repo}/commits/{_encode_path_segment(ref)}/check-runs",
            envelope_key="check_runs",
        )

    def list_check_suites(self, repo: str, ref: str) -> list[dict[str, Any]]:
        return self._paginate_list(
            f"repos/{repo}/commits/{_encode_path_segment(ref)}/check-suites",
            envelope_key="check_suites",
        )

    def get_commit(self, repo: str, sha: str) -> dict[str, Any]:
        data, _, _ = self._request("GET", f"repos/{repo}/commits/{_encode_path_segment(sha)}")
        if not isinstance(data, dict):
            raise GitHubAPIError(f"Unexpected commit response for {repo}@{sha}")
        return data

    def list_workflow_runs(
        self,
        repo: str,
        *,
        head_sha: str | None = None,
        branch: str | None = None,
        per_page: int = 30,
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"per_page": per_page}
        if head_sha:
            params["head_sha"] = head_sha
        if branch:
            params["branch"] = branch
        # Fetch the most recent page (up to `per_page` newest runs, matching W6 cost bound).
        data, _, _ = self._request("GET", f"repos/{repo}/actions/runs", params=params)
        if not isinstance(data, dict) or not isinstance(data.get("workflow_runs"), list):
            raise GitHubAPIError(f"Unexpected workflow runs response for {repo}")
        return data["workflow_runs"]

    def is_workflow_active(self, repo: str, filename: str) -> bool:
        """False when the workflow is missing, disabled, or not on the default branch."""
        data, _, status = self._request(
            "GET",
            f"repos/{repo}/actions/workflows/{_encode_path_segment(filename)}",
            allow_404=True,
        )
        if status == 404:
            return False
        if not isinstance(data, dict):
            raise GitHubAPIError(f"Unexpected workflow response for {repo} {filename}")
        if data.get("state") != "active":
            return False
        # A workflow that only ever ran from a PR branch is also reported as active.
        path = f"repos/{repo}/contents/.github/workflows/{_encode_path_segment(filename)}"
        content, _, status = self._request("GET", path, allow_404=True)
        if status == 404:
            return False
        if not isinstance(content, dict):
            raise GitHubAPIError(f"Unexpected contents response for {repo} {filename}")
        return True

    def list_issue_events(
        self,
        repo: str,
        issue_number: int,
        *,
        per_page: int = 50,
    ) -> list[dict[str, Any]]:
        return self._paginate_list(
            f"repos/{repo}/issues/{issue_number}/events",
            params={"per_page": per_page},
        )

    def graphql(self, query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {"query": query}
        if variables is not None:
            payload["variables"] = variables
        data, _, _ = self._request("POST", "graphql", payload=payload)
        if not isinstance(data, dict):
            raise GitHubAPIError("Unexpected GraphQL response type")
        if data.get("errors"):
            raise GitHubAPIError(f"GitHub GraphQL error(s): {data['errors']}")
        return data
