"""Zero-dependency Linear GraphQL client for the pluggable issue-tracker backend.

Implements the `IssueTrackerClient` protocol against `https://api.linear.app/graphql`
using only the standard library (`urllib.request`), mirroring the hardening of
`github.py`: HTTPS-only transport, a redirect handler that never forwards the
`Authorization` header cross-origin, capped pagination, and fail-closed handling
of HTTP, network, JSON, and GraphQL `errors` responses.

Issue references: Linear accepts either the stable UUID `id` or the human-facing
identifier (`"REC-42"`) in `issue(id:)`, but mutations (`commentCreate`,
`issueUpdate`) key on the UUID, so the client resolves and caches
`identifier -> UUID` per instance. Label and workflow-state names are likewise
resolved to ids once per instance; a configured name that does not exist is
refused (fail-closed) instead of silently dropping the mutation.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import urllib.error
import urllib.request
from typing import Any

from recursion_foundry_ci._http import DEFAULT_TIMEOUT_S, _SameOriginRedirectHandler
from recursion_foundry_ci.config import DEFAULT_LINEAR_API_URL
from recursion_foundry_ci.tracker import (
    READY_ISSUES_DEFAULT_LIMIT,
    TrackerAPIError,
    TrackerIssue,
    TrackerNotFoundError,
)

# Per-page `first` argument for every connection traversal. Linear's default
# page size is 50; requesting it explicitly keeps page math stable.
_PAGE_SIZE = 50

# Linear state *types* that mean an issue is no longer actionable. Everything
# else (`backlog`, `unstarted`, `started`) counts as open. The list is
# serialized into the `IssueFilter.state.type.nin` server-side filter and
# re-checked client-side during normalization.
_CLOSED_STATE_TYPES: tuple[str, ...] = ("completed", "canceled", "duplicate")

# Canonical Linear UUID shape; identifiers like "REC-42" never match.
_UUID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)

_QUERY_ISSUE = """
query IssueById($id: String!) {
  issue(id: $id) {
    id
    identifier
    title
    description
    url
    state {
      name
      type
    }
    labels {
      nodes {
        name
      }
    }
  }
}
"""

_QUERY_READY_ISSUES = """
query ReadyIssues($filter: IssueFilter!, $after: String) {
  issues(filter: $filter, first: 50, after: $after) {
    nodes {
      id
      identifier
      title
      description
      url
      state {
        name
        type
      }
      labels {
        nodes {
          name
        }
      }
    }
    pageInfo {
      hasNextPage
      endCursor
    }
  }
}
"""

_QUERY_COMMENTS = """
query IssueComments($id: String!, $after: String) {
  issue(id: $id) {
    comments(first: 50, after: $after) {
      nodes {
        id
        body
        createdAt
        url
        user {
          id
          name
          displayName
          email
        }
        botActor {
          id
          name
        }
      }
      pageInfo {
        hasNextPage
        endCursor
      }
    }
  }
}
"""

_QUERY_LABELS = """
query IssueLabels($after: String) {
  issueLabels(first: 50, after: $after) {
    nodes {
      id
      name
      team {
        key
      }
    }
    pageInfo {
      hasNextPage
      endCursor
    }
  }
}
"""

_QUERY_STATES = """
query TeamStates($filter: WorkflowStateFilter!, $after: String) {
  workflowStates(filter: $filter, first: 50, after: $after) {
    nodes {
      id
      name
    }
    pageInfo {
      hasNextPage
      endCursor
    }
  }
}
"""

_MUTATION_ISSUE_UPDATE = """
mutation IssueUpdate($id: String!, $input: IssueUpdateInput!) {
  issueUpdate(id: $id, input: $input) {
    success
    issue {
      id
      identifier
    }
  }
}
"""

_MUTATION_COMMENT_CREATE = """
mutation CommentCreate($input: CommentCreateInput!) {
  commentCreate(input: $input) {
    success
    comment {
      id
      body
      createdAt
      url
      user {
        id
        name
        displayName
        email
      }
      botActor {
        id
        name
      }
    }
  }
}
"""


class LinearAPIError(TrackerAPIError):
    """Raised on any Linear HTTP, network, JSON, or GraphQL failure (fail-closed).

    Derives from `TrackerAPIError` so callers guard every tracker operation
    with a single `except TrackerAPIError`, while keeping Linear-specific
    message text (and the raw GraphQL `errors` payload) out of the shared base.
    """

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        url: str | None = None,
        body: str | None = None,
        errors: list[dict[str, Any]] | None = None,
    ) -> None:
        super().__init__(message, status_code=status_code, url=url, body=body)
        self.errors = errors


class LinearNotFoundError(LinearAPIError, TrackerNotFoundError):
    """Raised when the referenced issue does not exist (Linear entity not found).

    Linear signals missing entities either as HTTP 404, as a GraphQL
    `errors` entry (`EntityNotFoundError` / "Entity not found"), or as
    `issue: null` with no errors. All three surface here with
    `status_code=404` so callers can treat Linear not-found identically to
    GitHub HTTP 404 (e.g. `check_pr_preflight` guards on `status_code == 404`)
    while the error remains catchable as `LinearAPIError`.
    """

    def __init__(
        self,
        message: str,
        *,
        url: str | None = None,
        body: str | None = None,
        errors: list[dict[str, Any]] | None = None,
    ) -> None:
        super().__init__(message, status_code=404, url=url, body=body, errors=errors)


def _normalize_linear_labels(raw: Any) -> tuple[str, ...]:
    """Extract label names from an Issue `labels` connection payload.

    JSON `null` labels degrade to `()`; structural malformation (`nodes` not a
    list) raises, while individual degraded nodes (dicts without `name`,
    scalars) degrade to `""` like the GitHub adapter's label normalization.
    """
    if raw is None:
        return ()
    if not isinstance(raw, dict):
        raise LinearAPIError("Linear issue labels payload must be an object")
    nodes = raw.get("nodes")
    if nodes is None:
        return ()
    if not isinstance(nodes, list):
        raise LinearAPIError("Linear issue labels nodes must be a list")
    return tuple(
        str(node.get("name") or "") if isinstance(node, dict) else str(node or "") for node in nodes
    )


def _normalize_linear_issue(data: dict[str, Any]) -> TrackerIssue:
    """Map a Linear Issue payload onto the normalized `TrackerIssue` shape."""
    raw_state = data.get("state")
    state = raw_state if isinstance(raw_state, dict) else {}
    state_name = str(state.get("name") or "")
    state_type = str(state.get("type") or "").lower()
    # `or ""` on every free-form field keeps JSON nulls from stringify-ing as
    # the literal string "None" (same guard as the GitHub normalizer).
    return TrackerIssue(
        id=str(data.get("id") or ""),
        identifier=str(data.get("identifier") or ""),
        title=str(data.get("title") or ""),
        description=str(data.get("description") or ""),
        url=str(data.get("url") or ""),
        # An unparseable/absent state must not reopen an issue (fail-closed):
        # only a recognized non-terminal type counts as open.
        is_open=bool(state_type) and state_type not in _CLOSED_STATE_TYPES,
        state_name=state_name,
        state_type=state_type,
        labels=_normalize_linear_labels(data.get("labels")),
    )


def _normalize_comment_author(raw: dict[str, Any]) -> str:
    """Resolve a Linear comment author to one login-shaped string.

    Precedence: `user.displayName`, `user.name`, `user.email`, `user.id`, then
    `botActor.name` (OAuth-app comments carry no `user`), else `""`. This is
    the identity `markers.py` compares against the configured worker author.
    """
    user = raw.get("user")
    if isinstance(user, dict):
        for key in ("displayName", "name", "email", "id"):
            value = user.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    bot_actor = raw.get("botActor")
    if isinstance(bot_actor, dict):
        name = bot_actor.get("name")
        if isinstance(name, str) and name.strip():
            return name.strip()
    return ""


def _normalize_linear_comment(raw: dict[str, Any]) -> dict[str, Any]:
    """Normalize a Linear comment to the GitHub-shaped contract markers.py reads.

    `markers.py` reads exactly `comment["user"]["login"]`, `comment["body"]`,
    and `comment["created_at"]`; Linear's camelCase `createdAt` maps onto
    `created_at`. Extra keys pass through untouched (same as the GitHub
    comment normalizer).
    """
    if not isinstance(raw, dict):
        # A valid-JSON but malformed payload must fail closed inside the
        # tracker error hierarchy, never escape as a bare TypeError.
        raise LinearAPIError("Linear comment payload must be a JSON object")
    normalized = dict(raw)
    normalized["user"] = {"login": _normalize_comment_author(raw)}
    normalized["body"] = str(raw.get("body") or "")
    normalized["created_at"] = str(raw.get("createdAt") or "")
    return normalized


class UrllibLinearClient:
    """Zero-dependency Linear GraphQL client built on `urllib.request`.

    Every list operation follows `pageInfo { hasNextPage endCursor }` cursor
    pagination automatically so callers never suffer partial-page truncation,
    capped at `MAX_PAGES` traversal hops.
    """

    # Safety cap on cursor pagination traversal: prevents self-referential or
    # stuck `endCursor` loops from running forever (fail-closed).
    MAX_PAGES = 50

    def __init__(
        self,
        api_key: str,
        *,
        team_key: str,
        api_url: str = DEFAULT_LINEAR_API_URL,
        timeout_s: int = DEFAULT_TIMEOUT_S,
        user_agent: str = "recursion-foundry-ci/0.1.0",
    ) -> None:
        if not api_key or not api_key.strip():
            raise LinearAPIError("Linear API key is required and cannot be empty")
        self._api_key = api_key.strip()
        if not team_key or not team_key.strip():
            # A client without a team key cannot scope ready-issue listings or
            # resolve workflow states; refuse instead of degrading silently.
            raise LinearAPIError("Linear team_key is required and cannot be empty")
        self._team_key = team_key.strip()
        if not api_url.lower().startswith("https://"):
            # The API key must never be sent over plaintext transport.
            raise LinearAPIError(f"Linear API URL must use https:// (got {api_url!r})")
        self._api_url = api_url.rstrip("/")
        self._timeout_s = timeout_s
        self._user_agent = user_agent
        self._opener = urllib.request.build_opener(_SameOriginRedirectHandler)
        self._auth_header = self._format_auth_header(self._api_key)
        # Per-instance caches (never persisted): resolved ids must not outlive
        # the credential and team scope that produced them.
        self._issue_uuids: dict[str, str] = {}
        self._label_ids: dict[str, str] = {}
        self._state_ids: dict[str, str] = {}

    @staticmethod
    def _format_auth_header(api_key: str) -> str:
        """Format the Authorization header for the credential type.

        Personal and app API keys (`lin_api_...`) authenticate with the bare
        key (no `Bearer` prefix); OAuth access tokens use `Bearer <token>`.
        A token already carrying the prefix is passed through unmodified.
        """
        if api_key.startswith("lin_api_"):
            return api_key
        if api_key.lower().startswith("bearer "):
            return api_key
        return f"Bearer {api_key}"

    @classmethod
    def from_env(
        cls,
        *,
        team_key: str,
        api_url: str | None = None,
        token_env: str = "LINEAR_API_KEY",
    ) -> UrllibLinearClient:
        """Instantiate from the environment.

        `LINEAR_API_KEY` supplies the credential; the API URL resolves with
        `LINEAR_API_URL` (explicit env override) taking precedence over the
        `[linear].api_url` config value passed as `api_url`, matching the
        GitHub client's `GITHUB_API_URL` override behavior.
        """
        token = os.environ.get(token_env, "").strip()
        resolved_url = (
            os.environ.get("LINEAR_API_URL", "").strip()
            or (api_url or "").strip()
            or DEFAULT_LINEAR_API_URL
        )
        return cls(api_key=token, team_key=team_key, api_url=resolved_url)

    def _open(self, req: urllib.request.Request) -> Any:
        """Perform the HTTP request via the hardened opener (patchable seam for tests)."""
        return self._opener.open(req, timeout=self._timeout_s)

    def _headers(self) -> dict[str, str]:
        return {
            "Content-Type": "application/json",
            "Authorization": self._auth_header,
            "User-Agent": self._user_agent,
        }

    @staticmethod
    def _entity_not_found(errors: list[dict[str, Any]]) -> bool:
        """Detect Linear's not-found spelling inside a GraphQL errors array."""
        for error in errors:
            if not isinstance(error, dict):
                continue
            extensions = error.get("extensions")
            code = ""
            if isinstance(extensions, dict):
                code = str(extensions.get("type") or extensions.get("code") or "")
            normalized = code.lower().replace("_", "").replace("-", "")
            if "notfound" in normalized:
                return True
            if "entity not found" in str(error.get("message") or "").lower():
                return True
        return False

    def graphql(self, query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        """Execute a GraphQL operation against the configured API URL (fail-closed).

        Every failure mode — HTTP error, network/timeout failure, empty or
        invalid JSON, a non-object envelope, a missing `data` object, and a
        non-empty GraphQL `errors` array — raises `LinearAPIError` (or
        `LinearNotFoundError` when Linear reports an entity not found).
        """
        payload: dict[str, Any] = {"query": query}
        if variables is not None:
            payload["variables"] = variables
        req = urllib.request.Request(
            self._api_url,
            data=json.dumps(payload).encode("utf-8"),
            headers=self._headers(),
            method="POST",
        )
        try:
            with self._open(req) as resp:
                status = getattr(resp, "status", 200)
                raw_bytes = resp.read()
        except urllib.error.HTTPError as exc:
            err_body = ""
            with contextlib.suppress(Exception):
                err_body = exc.read().decode("utf-8", errors="replace")
            if exc.code == 404:
                raise LinearNotFoundError(
                    f"Linear API {self._api_url} failed with HTTP 404: {err_body or exc.reason}",
                    url=self._api_url,
                    body=err_body,
                ) from exc
            raise LinearAPIError(
                f"Linear API {self._api_url} failed with HTTP {exc.code}: {err_body or exc.reason}",
                status_code=exc.code,
                url=self._api_url,
                body=err_body,
            ) from exc
        except urllib.error.URLError as exc:
            raise LinearAPIError(
                f"Linear API {self._api_url} network error: {exc.reason}",
                url=self._api_url,
            ) from exc
        except TimeoutError as exc:
            raise LinearAPIError(
                f"Linear API {self._api_url} timed out after {self._timeout_s}s",
                url=self._api_url,
            ) from exc

        if not raw_bytes:
            raise LinearAPIError(
                f"Linear API {self._api_url} returned an empty response",
                status_code=status,
                url=self._api_url,
            )
        try:
            decoded = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise LinearAPIError(
                f"Linear API {self._api_url} returned invalid JSON: {exc}",
                status_code=status,
                url=self._api_url,
            ) from exc
        if not isinstance(decoded, dict):
            raise LinearAPIError(
                f"Linear API {self._api_url} returned a non-object JSON payload",
                status_code=status,
                url=self._api_url,
            )
        raw_errors = decoded.get("errors")
        if raw_errors:
            if not isinstance(raw_errors, list):
                raw_errors = [{"message": str(raw_errors)}]
            if self._entity_not_found(raw_errors):
                raise LinearNotFoundError(
                    f"Linear GraphQL entity not found: {raw_errors}",
                    url=self._api_url,
                    body=json.dumps(decoded),
                    errors=raw_errors,
                )
            raise LinearAPIError(
                f"Linear GraphQL error(s): {raw_errors}",
                status_code=status,
                url=self._api_url,
                errors=raw_errors,
            )
        data = decoded.get("data")
        if not isinstance(data, dict):
            raise LinearAPIError(
                f"Linear API {self._api_url} returned no GraphQL data object",
                status_code=status,
                url=self._api_url,
            )
        return data

    def _paginate_connection(
        self,
        *,
        query: str,
        node_path: tuple[str, ...],
        source: str,
        variables: dict[str, Any] | None = None,
        max_items: int | None = None,
    ) -> list[dict[str, Any]]:
        """Follow a GraphQL cursor connection until exhausted (fail-closed).

        `node_path` locates the connection object inside the response `data`
        (e.g. `("issue", "comments")`). Every hop must carry a fresh non-empty
        `endCursor`; a repeated cursor or exceeding `MAX_PAGES` aborts the
        traversal instead of looping. `max_items=0` short-circuits to `[]`
        without network I/O.
        """
        if max_items == 0:
            return []
        results: list[dict[str, Any]] = []
        cursor: str | None = None
        seen_cursors: set[str] = set()
        pages = 0
        while True:
            if pages >= self.MAX_PAGES:
                raise LinearAPIError(
                    f"Pagination exceeded {self.MAX_PAGES} pages for {source}; "
                    "refusing to continue (possible self-referential endCursor)."
                )
            page_vars = dict(variables or {})
            page_vars["after"] = cursor
            data = self.graphql(query, page_vars)
            connection: Any = data
            for key in node_path:
                connection = connection.get(key) if isinstance(connection, dict) else None
                if connection is None:
                    break
            if not isinstance(connection, dict):
                raise LinearAPIError(
                    f"Expected connection object at {'.'.join(node_path)!r} for {source}"
                )
            nodes = connection.get("nodes")
            if not isinstance(nodes, list):
                raise LinearAPIError(f"Expected nodes list for {source}")
            for node in nodes:
                if not isinstance(node, dict):
                    # A valid-JSON but malformed payload (scalars where objects
                    # are expected) must fail closed as an API error, not crash
                    # later with a bare TypeError.
                    raise LinearAPIError(f"Unexpected non-object entry in {source}")
            results.extend(nodes)
            if max_items is not None and len(results) >= max_items:
                return results[:max_items]
            page_info = connection.get("pageInfo")
            if not isinstance(page_info, dict):
                raise LinearAPIError(f"Expected pageInfo object for {source}")
            if page_info.get("hasNextPage") is not True:
                return results
            end_cursor = page_info.get("endCursor")
            if not isinstance(end_cursor, str) or not end_cursor:
                raise LinearAPIError(
                    f"Pagination for {source} has hasNextPage=true but no "
                    "endCursor; refusing to continue."
                )
            if end_cursor in seen_cursors:
                raise LinearAPIError(
                    f"Pagination for {source} repeated endCursor {end_cursor!r}; "
                    "refusing to continue (possible stuck cursor)."
                )
            seen_cursors.add(end_cursor)
            cursor = end_cursor
            pages += 1

    def _resolve_issue_uuid(self, issue_id: str) -> str:
        """Resolve a Linear issue reference (UUID or identifier) to the UUID.

        Mutations key on the UUID; `issue(id:)` accepts both forms, so the
        UUID is resolved once via `get_issue` and cached per instance. Unknown
        references surface as `LinearNotFoundError`.
        """
        if not isinstance(issue_id, str) or not issue_id.strip():
            raise LinearNotFoundError(f"Linear issue id is required, got {issue_id!r}")
        stripped = issue_id.strip()
        cached = self._issue_uuids.get(stripped)
        if cached:
            return cached
        if _UUID_RE.fullmatch(stripped):
            return stripped
        issue = self.get_issue(stripped)
        if not issue.id:
            raise LinearNotFoundError(f"Linear issue {stripped!r} has no resolvable id")
        return issue.id

    def _issue_update(self, issue_id: str, update_input: dict[str, Any]) -> None:
        """Run `issueUpdate` and fail closed unless Linear reports success."""
        uuid = self._resolve_issue_uuid(issue_id)
        data = self.graphql(_MUTATION_ISSUE_UPDATE, {"id": uuid, "input": update_input})
        result = data.get("issueUpdate")
        if not isinstance(result, dict):
            raise LinearAPIError("Unexpected issueUpdate response shape")
        if result.get("success") is not True:
            raise LinearAPIError(f"issueUpdate failed for {issue_id.strip()!r}: {result!r}")

    def get_issue(self, issue_id: str) -> TrackerIssue:
        if not isinstance(issue_id, str) or not issue_id.strip():
            raise LinearNotFoundError(f"Linear issue id is required, got {issue_id!r}")
        data = self.graphql(_QUERY_ISSUE, {"id": issue_id.strip()})
        raw_issue = data.get("issue")
        if not isinstance(raw_issue, dict):
            # `issue: null` (deleted id, wrong team, or restricted scope) is
            # Linear's spelling of GitHub's HTTP 404.
            raise LinearNotFoundError(f"Linear issue {issue_id.strip()!r} not found")
        issue = _normalize_linear_issue(raw_issue)
        if issue.identifier and issue.id:
            self._issue_uuids.setdefault(issue.identifier, issue.id)
        return issue

    def list_ready_issues(
        self, label: str, *, limit: int = READY_ISSUES_DEFAULT_LIMIT
    ) -> list[TrackerIssue]:
        if not isinstance(label, str) or not label.strip():
            # Fail-closed guard: an empty label filter would silently mark
            # EVERY open issue ready-for-work — the exact failure mode
            # [labels] validation rejects at parse time.
            raise LinearAPIError(
                "list_ready_issues requires a non-empty ready-label "
                "(an empty label would list every open issue)"
            )
        if limit is not None and limit < 0:
            # A negative cap must not silently widen the listing.
            raise LinearAPIError(f"list_ready_issues limit must be non-negative, got {limit}")
        issue_filter: dict[str, Any] = {
            "labels": {"some": {"name": {"eq": label.strip()}}},
            # Terminal types are excluded server-side; the normalized
            # `is_open` is re-checked below (defense-in-depth, mirroring the
            # GitHub client's client-side PR re-filter).
            "state": {"type": {"nin": list(_CLOSED_STATE_TYPES)}},
        }
        if self._team_key:
            issue_filter["team"] = {"key": {"eq": self._team_key}}
        raw_issues = self._paginate_connection(
            query=_QUERY_READY_ISSUES,
            node_path=("issues",),
            source="ready-issue listing",
            variables={"filter": issue_filter},
            max_items=limit,
        )
        ready: list[TrackerIssue] = []
        for raw in raw_issues:
            issue = _normalize_linear_issue(raw)
            if issue.is_open:
                ready.append(issue)
        return ready

    def list_issue_comments(self, issue_id: str) -> list[dict[str, Any]]:
        uuid = self._resolve_issue_uuid(issue_id)
        raw_comments = self._paginate_connection(
            query=_QUERY_COMMENTS,
            node_path=("issue", "comments"),
            source=f"comments of {issue_id.strip()!r}",
            variables={"id": uuid},
        )
        return [_normalize_linear_comment(raw) for raw in raw_comments]

    def post_issue_comment(self, issue_id: str, body: str) -> dict[str, Any]:
        if not isinstance(body, str) or not body:
            raise LinearAPIError("post_issue_comment requires a non-empty body")
        uuid = self._resolve_issue_uuid(issue_id)
        data = self.graphql(
            _MUTATION_COMMENT_CREATE,
            {"input": {"issueId": uuid, "body": body}},
        )
        result = data.get("commentCreate")
        if not isinstance(result, dict):
            raise LinearAPIError("Unexpected commentCreate response shape")
        comment = result.get("comment")
        if result.get("success") is not True or not isinstance(comment, dict):
            raise LinearAPIError(f"commentCreate failed for {issue_id.strip()!r}: {result!r}")
        return _normalize_linear_comment(comment)

    def _load_labels(self) -> None:
        """Populate the per-instance `label name -> id` cache.

        Fetches every label visible to the credential: team labels carry
        their team, workspace labels `team: null`. Labels belonging to other
        teams are ignored, and on duplicate names the configured team's label
        shadows a same-named workspace label (team scope wins).
        """
        nodes = self._paginate_connection(
            query=_QUERY_LABELS,
            node_path=("issueLabels",),
            source="issue label listing",
        )
        team_labels: dict[str, str] = {}
        workspace_labels: dict[str, str] = {}
        for node in nodes:
            label_id = str(node.get("id") or "")
            name = node.get("name")
            if not label_id or not isinstance(name, str) or not name.strip():
                continue
            team = node.get("team")
            node_team_key = str(team.get("key") or "") if isinstance(team, dict) else ""
            if node_team_key and node_team_key == self._team_key:
                team_labels[name.strip()] = label_id
            elif not node_team_key:
                workspace_labels[name.strip()] = label_id
        self._label_ids = {**workspace_labels, **team_labels}

    def _resolve_label_id(self, label: str) -> str:
        """Resolve a label name to an id, failing closed on unknown names."""
        if not isinstance(label, str) or not label.strip():
            raise LinearAPIError("Label names must be non-empty strings")
        name = label.strip()
        cached = self._label_ids.get(name)
        if cached:
            return cached
        self._load_labels()
        cached = self._label_ids.get(name)
        if not cached:
            raise LinearAPIError(
                f"Label {name!r} does not exist in team {self._team_key!r} or the "
                "workspace; refusing to mutate (fail-closed)."
            )
        return cached

    def add_labels(self, issue_id: str, labels: list[str]) -> None:
        if not labels:
            # An empty request resolves no labels and would only burn a
            # round-trip; treat it as a no-op.
            return None
        # Resolve every reference BEFORE writing: an unknown label name fails
        # closed before any issue lookup or mutation round-trip happens.
        label_ids = [self._resolve_label_id(label) for label in labels]
        # `addedLabelIds` mutates atomically (added 2024-12); a read-modify-
        # write of `labelIds` would race concurrent editors and clobber labels
        # added between the read and the write.
        self._issue_update(issue_id, {"addedLabelIds": label_ids})

    def remove_label(self, issue_id: str, label: str) -> None:
        # `removedLabelIds` is idempotent for labels not currently on the
        # issue, but an unknown label NAME is a configuration error and must
        # fail closed rather than silently dropping the state transition.
        label_id = self._resolve_label_id(label)
        self._issue_update(issue_id, {"removedLabelIds": [label_id]})

    def _load_states(self) -> None:
        """Populate the per-instance `state name -> id` cache for the team."""
        nodes = self._paginate_connection(
            query=_QUERY_STATES,
            node_path=("workflowStates",),
            source="workflow state listing",
            variables={"filter": {"team": {"key": {"eq": self._team_key}}}},
        )
        states: dict[str, str] = {}
        for node in nodes:
            state_id = str(node.get("id") or "")
            name = node.get("name")
            if not state_id or not isinstance(name, str) or not name.strip():
                continue
            states.setdefault(name.strip(), state_id)
        self._state_ids = states

    def _resolve_state_id(self, state_name: str) -> str:
        """Resolve a workflow-state name to an id, failing closed on unknown names."""
        cached = self._state_ids.get(state_name)
        if cached:
            return cached
        self._load_states()
        cached = self._state_ids.get(state_name)
        if not cached:
            raise LinearAPIError(
                f"Workflow state {state_name!r} does not exist in team "
                f"{self._team_key!r}; refusing to mutate (fail-closed)."
            )
        return cached

    def set_workflow_state(self, issue_id: str, state_name: str) -> None:
        """Move an issue to a team workflow state by name (no-op when disabled).

        An empty `state_name` means the state mapping is disabled in config —
        a documented no-op matching the GitHub adapter. A non-empty name must
        resolve against the configured team or the mutation is refused.
        """
        if not isinstance(state_name, str) or not state_name.strip():
            return None
        # Resolve the state BEFORE writing: an unknown state name fails
        # closed before any issue lookup or mutation round-trip happens.
        state_id = self._resolve_state_id(state_name.strip())
        self._issue_update(issue_id, {"stateId": state_id})
