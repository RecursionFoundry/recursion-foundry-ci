"""Zero-dependency Jira Cloud REST API v3 client for the pluggable issue-tracker backend.

Implements the full `IssueTrackerClient` protocol (reads and writes) against
a Jira Cloud `https://<site>/rest/api/3` deployment using only the standard
library (`urllib.request`), mirroring the hardening of `linear.py`: HTTPS-only
transport, a redirect handler that never forwards the `Authorization` header
cross-origin, capped pagination, and fail-closed handling of HTTP, network,
and JSON failures.

Authentication is RFC 7617 Basic auth (`email:api_token`, base64-encoded) —
the Atlassian API-token scheme — instead of Linear's bearer key.

Issue references: Jira REST v3 endpoints accept `issueIdOrKey` natively, so
unlike `UrllibLinearClient` there is no resolution step and no identifier
cache. References are used verbatim apart from whitespace trimming and are
percent-encoded as a single path segment before interpolation, so `/`, `?`,
or `#` in a reference can never reshape the request. Consequence for the
write methods: with no resolution step, Linear's implicit write-path scope
guard disappears — every write method must verify project scope before
mutating (route through `get_issue` and rely on its cross-project guard).

Not-found translation is deliberately SCOPED: only endpoints rooted at
exactly one issue (`get_issue`, `list_issue_comments`, and every
write/transition endpoint) map HTTP 404 to `JiraNotFoundError`, because
there the 404 IS the issue. A 404 on the search endpoint
(`/rest/api/3/search/jql`) indicates a bad `base_url`/server, not a missing
issue, and raises plain `JiraAPIError`.

Jira also hides auth death (verified live against Jira Cloud): the search
endpoint answers an INVALID Basic credential with HTTP 200 and an EMPTY
issues list (fail-open intake), and issue-rooted endpoints report
no-permission as HTTP 404 (indistinguishable from a deleted issue).
`GET /rest/api/3/myself` is the only read that answers 401/403 correctly,
so `verify_credentials()` exists as the explicit fail-closed auth probe,
raising `JiraAuthError` on a rejected credential.
"""

from __future__ import annotations

import base64
import contextlib
import http.client
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, NoReturn

from recursion_foundry_ci._http import (
    DEFAULT_TIMEOUT_S,
    DEFAULT_USER_AGENT,
    _SameOriginRedirectHandler,
)
from recursion_foundry_ci.tracker import (
    READY_ISSUES_DEFAULT_LIMIT,
    TrackerAPIError,
    TrackerIssue,
    TrackerNotFoundError,
)

# Control characters are rejected in header-bearing strings: a CR/LF inside
# the Basic-auth credential or user agent is a header-injection vector that
# urllib would only raise deep inside http.client (and a crafted one could
# smuggle headers). Defined locally — `_http.py`'s module contract forbids
# importing underscore-private names from another client module, so
# `linear.py`'s copy is off-limits.
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")

# Local copy of the project-key shape (`^[A-Z][A-Z0-9_]*$`): parse-time
# `[jira]` validation does not protect a programmatically built `Config`, and
# the JQL scoping below relies on the key being injection-safe. The
# underscore-private copy in `config.py` is off-limits by the same module
# contract as above.
_JIRA_PROJECT_KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")

# Jira state *categories* whose issues remain actionable. This is an
# ALLOWLIST (like `linear.py`'s `_OPEN_STATE_TYPES`): "done" — and any
# unrecognized or future category — must not count as open (fail-closed).
# Strict subset of `config.VALID_JIRA_STATE_CATEGORIES` minus "done"; kept
# local so this module's semantics do not shift under a config-constant
# change.
_OPEN_STATE_CATEGORIES: frozenset[str] = frozenset({"new", "indeterminate"})

# The five REST v3 fields fetched for every issue read: one list serves the
# `get_issue` query string and the search request body, so a single
# normalizer can validate both payload shapes.
_ISSUE_FIELDS: tuple[str, ...] = ("summary", "description", "status", "labels", "project")

# Search page size (Jira's `maxResults` cap for `/rest/api/3/search/jql`),
# mirroring `linear.py`'s `first: 50` connection size.
_SEARCH_PAGE_SIZE = 50

# Comment page size for `/rest/api/3/issue/{key}/comment`.
_COMMENTS_PAGE_SIZE = 50


# ---------------------------------------------------------------------------
# Atlassian Document Format (ADF v1) helpers
# ---------------------------------------------------------------------------

# Inline containers concatenate their children directly; everything else
# (block containers and unknown node types) joins children with a blank line.
_ADF_INLINE_CONTAINERS: frozenset[str] = frozenset({"paragraph", "heading", "codeBlock"})


def adf_to_text(node: Any) -> str:
    """Flatten an Atlassian Document Format (ADF v1) node to plain text.

    Accepts a full `doc` node, any nested node, `None`, or a plain `str`
    (JSON payloads degrade safely: `None`/non-list `content` and
    `None`/non-string `text` render as empty instead of raising `TypeError`).
    `hardBreak` renders as a newline; `paragraph`/`heading`/`codeBlock`
    children concatenate directly, while block/container children (`doc`,
    `blockquote`, `panel`, lists, tables, `expand`, and unknown container
    nodes) join with a blank line — no trailing separator, so empty
    paragraphs survive a round-trip (``"a\\n\\n"`` keeps its trailing blank
    line).
    """
    if node is None:
        return ""
    if isinstance(node, str):
        return node
    if not isinstance(node, dict):
        # A valid-JSON but malformed payload (scalars where nodes were
        # expected) degrades to empty text instead of crashing the caller.
        return ""
    node_type = node.get("type")
    if node_type == "hardBreak":
        return "\n"
    if node_type == "text":
        text = node.get("text")
        # Non-string `text` degrades to "" — str()-coercing a hostile scalar
        # into visible garbage would be worse than dropping it.
        return text if isinstance(text, str) else ""
    children = node.get("content")
    if not isinstance(children, list):
        children = []
    rendered = [adf_to_text(child) for child in children]
    if node_type in _ADF_INLINE_CONTAINERS:
        return "".join(rendered)
    return "\n\n".join(rendered)


def text_to_adf(text: str) -> dict[str, Any]:
    """Build a minimal valid ADF v1 document from plain text (deterministic).

    Splits into paragraphs on blank lines (`"\\n\\n"`). Within a paragraph
    every `"\\n"` becomes exactly one `hardBreak` and each non-empty run of
    text between newlines becomes one `text` node — the ADF schema forbids
    empty `text` nodes, so an empty segment emits no node (one newline must
    never yield two `hardBreak`s). A paragraph yielding no nodes at all is
    emitted as `{"type": "paragraph"}` without a `content` key; a paragraph
    whose only nodes are `hardBreak`s emits them as its content, so
    ``text_to_adf("\\n")`` round-trips to ``"\\n"`` and ``"a\\n\\n\\n"``
    round-trips exactly.
    """
    if not isinstance(text, str):
        # Fail closed in-hierarchy: silently formatting a non-string (e.g. a
        # hostile payload coerced to "None") would corrupt posted bodies.
        raise JiraAPIError("text_to_adf requires a plain string")
    paragraphs = [_adf_paragraph_node(part) for part in text.split("\n\n")]
    return {"type": "doc", "version": 1, "content": paragraphs}


def _adf_paragraph_node(paragraph_text: str) -> dict[str, Any]:
    """Render one paragraph's text into an ADF `paragraph` node."""
    nodes: list[dict[str, Any]] = []
    segments = paragraph_text.split("\n")
    for index, segment in enumerate(segments):
        if index > 0:
            # Exactly one hardBreak per newline, positioned before the run
            # that follows it; empty runs emit nothing.
            nodes.append({"type": "hardBreak"})
        if segment:
            nodes.append({"type": "text", "text": segment})
    if not nodes:
        # ADF forbids empty `text` nodes and forbids `content: []` on
        # paragraphs; an empty paragraph is a bare node with no content key.
        return {"type": "paragraph"}
    return {"type": "paragraph", "content": nodes}


# ---------------------------------------------------------------------------
# Error hierarchy (mirrors linear.py, minus the GraphQL errors payload)
# ---------------------------------------------------------------------------


class JiraAPIError(TrackerAPIError):
    """Raised on any Jira HTTP, network, transport, or payload failure.

    Derives from `TrackerAPIError` so callers guard every tracker operation
    with a single `except TrackerAPIError`, while keeping Jira-specific
    message text out of the shared base. Linear's GraphQL `errors` payload
    is deliberately absent — Jira's REST v3 API is not GraphQL. No
    retry/backoff: fail-closed parity with `linear.py`.
    """

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        url: str | None = None,
        body: str | None = None,
    ) -> None:
        super().__init__(message, status_code=status_code, url=url, body=body)


class JiraNotFoundError(JiraAPIError, TrackerNotFoundError):
    """Raised when the referenced issue does not exist (Jira HTTP 404).

    Same base-class order and rationale as `LinearNotFoundError`: the error
    carries `status_code=404` so callers can treat Jira not-found identically
    to GitHub HTTP 404 (e.g. `check_pr_preflight` guards on
    `status_code == 404`) while remaining catchable as `JiraAPIError`.
    """

    def __init__(
        self,
        message: str,
        *,
        url: str | None = None,
        body: str | None = None,
    ) -> None:
        super().__init__(message, status_code=404, url=url, body=body)


class JiraAuthError(JiraAPIError):
    """Raised when the Jira credential itself is rejected (HTTP 401/403).

    Dedicated type (not plain `JiraAPIError`) so callers can distinguish a
    dead/revoked API token from any other API failure, because the REST v3
    endpoints otherwise hide auth death: `POST /rest/api/3/search/jql`
    answers an INVALID Basic credential with HTTP 200 and an EMPTY issues
    list (verified live against Jira Cloud — `list_ready_issues` would
    return `[]` and the poller would silently idle), and issue-rooted
    endpoints report no-permission as HTTP 404 (indistinguishable from a
    deleted issue). Only `GET /rest/api/3/myself` answers 401/403 on bad
    auth, so this error is raised exclusively by `verify_credentials` and
    carries the disambiguating HTTP status (`status_code` is REQUIRED, so
    an auth rejection can never masquerade as a status-less transport
    failure).
    """

    def __init__(
        self,
        message: str,
        *,
        status_code: int,
        url: str | None = None,
        body: str | None = None,
    ) -> None:
        super().__init__(message, status_code=status_code, url=url, body=body)


def _translate_issue_404(exc: JiraAPIError, trimmed: str) -> NoReturn:
    """Re-raise `exc`, translating issue-rooted HTTP 404s to `JiraNotFoundError`.

    Scoped not-found translation: every endpoint rooted at exactly ONE issue
    (`get_issue`, `list_issue_comments`, and each write/transition endpoint)
    maps HTTP 404 to `JiraNotFoundError(status_code=404)` — there the 404 IS
    the issue. A cross-project or transport failure must never read as a
    missing issue — `preflight.py` treats `status_code == 404` as "linked
    issue deleted → skip" and would silently swallow it — so any other
    status (and non-HTTP failures, whose `status_code` is None) re-raises
    unchanged.
    """
    if exc.status_code == 404:
        raise JiraNotFoundError(
            f"Jira issue {trimmed!r} not found", url=exc.url, body=exc.body
        ) from exc
    raise exc


# ---------------------------------------------------------------------------
# Payload normalization
# ---------------------------------------------------------------------------


def _normalize_jira_labels(raw: Any) -> tuple[str, ...]:
    """Extract label names from a Jira issue `fields.labels` payload.

    Jira returns a plain JSON array of label strings — NOT Linear's
    `labels.nodes` dict shape. `null` degrades to `()`; a non-list payload
    raises; entries coerce via `str(x or "")` like the other adapters.
    """
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise JiraAPIError("Jira issue labels payload must be a list")
    return tuple(str(label or "") for label in raw)


def _normalize_jira_issue(
    data: dict[str, Any],
    *,
    project_key: str,
    base_url: str,
) -> TrackerIssue:
    """Map a Jira REST v3 issue payload onto the normalized `TrackerIssue` shape.

    Serves both `get_issue` and the search listing so one normalizer owns the
    field mapping and the cross-project guard.
    """
    if not isinstance(data, dict):
        raise JiraAPIError("Jira issue payload must be a JSON object")
    raw_fields = data.get("fields")
    if not isinstance(raw_fields, dict):
        raise JiraAPIError("Jira issue payload must carry a fields object")
    raw_key = data.get("key")
    if not isinstance(raw_key, str) or not raw_key.strip():
        # Never emit a degenerate ".../browse/" URL from a blank, missing, or
        # non-string key.
        raise JiraAPIError("Jira issue payload must carry a non-blank top-level key")
    key = raw_key.strip()
    project = raw_fields.get("project")
    issue_project_key = str(project.get("key") or "") if isinstance(project, dict) else ""
    if issue_project_key.upper() != project_key.upper():
        # REST v3 issue reads are site-global and Jira API tokens are
        # site-wide, so a cross-project reference would otherwise be readable
        # (and later mutable) with this project's credentials. Fail closed
        # with a non-ignorable error: a wrong-project reference is a
        # configuration/intake bug, not a benign missing issue (a 404 would
        # be silently skipped by `check_pr_preflight`'s deleted-linked-issue
        # handling).
        raise JiraAPIError(
            f"Jira issue {key!r} belongs to project {issue_project_key!r}, "
            f"not {project_key!r}; refusing cross-project access"
        )
    raw_status = raw_fields.get("status")
    status = raw_status if isinstance(raw_status, dict) else {}
    raw_category = status.get("statusCategory")
    category_key = ""
    if isinstance(raw_category, dict):
        raw_category_key = raw_category.get("key")
        # Lowercased verbatim when a string; "" when missing or non-string
        # (hostile payloads must not coerce into a truthy allowlist hit).
        category_key = raw_category_key.lower() if isinstance(raw_category_key, str) else ""
    return TrackerIssue(
        id=str(data.get("id") or ""),
        identifier=key.upper(),
        title=str(raw_fields.get("summary") or ""),
        description=adf_to_text(raw_fields.get("description")),
        url=f"{base_url}/browse/{urllib.parse.quote(key, safe='')}",
        # An unparseable, absent, or unrecognized category must not reopen an
        # issue (fail-closed): only a recognized actionable category counts.
        is_open=category_key in _OPEN_STATE_CATEGORIES,
        state_name=str(status.get("name") or ""),
        state_type=category_key,
        labels=_normalize_jira_labels(raw_fields.get("labels")),
    )


def _normalize_jira_comment(raw: dict[str, Any]) -> dict[str, Any]:
    """Normalize a Jira comment to the GitHub-shaped contract markers.py reads.

    `markers.py` reads exactly `comment["user"]["login"]`, `comment["body"]`,
    and `comment["created_at"]`; Jira's ADF body is flattened via
    `adf_to_text` and the REST v3 timestamp field is `created` (NOT
    `createdAt` — `latest_marker_comment` in `recovery.py` consumes this
    field). The stable `author.accountId` is the only accepted identity:
    `config.jira.worker_author_id` is compared against it. Extra keys pass
    through untouched (same as the other comment normalizers).
    """
    if not isinstance(raw, dict):
        # A valid-JSON but malformed payload must fail closed inside the
        # tracker error hierarchy, never escape as a bare TypeError.
        raise JiraAPIError("Jira comment payload must be a JSON object")
    normalized = dict(raw)
    author = raw.get("author")
    account_id = ""
    if isinstance(author, dict):
        raw_account_id = author.get("accountId")
        if isinstance(raw_account_id, str) and raw_account_id.strip():
            account_id = raw_account_id.strip()
    # Missing/blank/non-string accountId degrades to "": the stable identity
    # is what marker counting compares, and "" never matches a real author.
    normalized["user"] = {"login": account_id}
    normalized["body"] = adf_to_text(raw.get("body"))
    normalized["created_at"] = str(raw.get("created") or "")
    return normalized


def _jql_string_literal(value: str) -> str:
    """Escape a value into a JQL string literal (exact-match `=` fields only).

    Backslash first, then the double quote. These literals are exact-match
    (`=`) fields only — text-search (`~`) clauses need different
    reserved-character rules and must not reuse this helper.
    """
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


class UrllibJiraClient:
    """Zero-dependency Jira Cloud REST API v3 client built on `urllib.request`.

    Implements the full `IssueTrackerClient` protocol: the read methods
    (`get_issue`, `list_ready_issues`, `list_issue_comments`) plus the write
    methods (`post_issue_comment`, `add_labels`, `remove_label`,
    `set_workflow_state`). Every mutating call verifies project scope via
    `get_issue` BEFORE issuing any write or transition request — Jira API
    tokens are site-wide and REST v3 has no resolution step, so the
    cross-project guard is the only scope boundary. Every list operation
    paginates automatically (cursor token for search, `startAt`/`total` math
    for comments) so callers never suffer partial-page truncation, capped at
    `MAX_PAGES`.
    """

    # Safety cap on pagination traversal: prevents self-referential or stuck
    # `nextPageToken`/`startAt` loops from running forever (fail-closed).
    MAX_PAGES = 50

    def __init__(
        self,
        email: str,
        api_token: str,
        *,
        base_url: str,
        project_key: str,
        timeout_s: int = DEFAULT_TIMEOUT_S,
        user_agent: str = DEFAULT_USER_AGENT,
    ) -> None:
        # Credentials are validated on the RAW pre-strip values (so env-var
        # control characters fail closed rather than being stripped away);
        # the stripped values are what build the header. The token or the
        # encoded Authorization header must never appear in exception
        # messages.
        if not isinstance(email, str) or not email.strip():
            raise JiraAPIError("Jira email is required and cannot be empty")
        if _CONTROL_CHARS_RE.search(email):
            raise JiraAPIError("Jira email must not contain control characters")
        if ":" in email:
            # RFC 7617 Basic-auth joins `<user>:<password>` with ':', so an
            # email containing the separator would shift the credential
            # boundary. The api_token side MAY contain ':' (Atlassian tokens
            # do) — only the email side is constrained.
            raise JiraAPIError("Jira email must not contain ':' (Basic-auth separator)")
        self._email = email.strip()
        if not isinstance(api_token, str) or not api_token.strip():
            raise JiraAPIError("Jira API token is required and cannot be empty")
        if _CONTROL_CHARS_RE.search(api_token):
            raise JiraAPIError("Jira API token must not contain control characters")
        self._api_token = api_token.strip()
        if (
            not isinstance(project_key, str)
            or not project_key.strip()
            or not _JIRA_PROJECT_KEY_RE.fullmatch(project_key)
        ):
            # No silent stripping: the JQL scoping below interpolates this
            # key verbatim, so it must already be injection-safe.
            raise JiraAPIError(
                f'Jira project_key must match ^[A-Z][A-Z0-9_]*$ (e.g. "REC"), got {project_key!r}'
            )
        self._project_key = project_key
        self._validate_base_url(base_url)
        if not isinstance(user_agent, str) or _CONTROL_CHARS_RE.search(user_agent):
            raise JiraAPIError("Jira user agent must be a plain string")
        self._timeout_s = timeout_s
        self._user_agent = user_agent
        self._opener = urllib.request.build_opener(_SameOriginRedirectHandler)
        credential = f"{self._email}:{self._api_token}".encode()
        self._auth_header = f"Basic {base64.b64encode(credential).decode('ascii')}"

    def _validate_base_url(self, base_url: str) -> None:
        """Validate a strict HTTPS origin and store it (fail-closed).

        Stricter than `config._validate_jira_base_url` (which normalizes a
        trailing `/`): the client interpolates paths directly
        (`f"{base_url}/rest/api/3/..."`, `f"{base_url}/browse/{key}"`), so a
        trailing slash must be rejected rather than normalized — a
        programmatically built `Config` bypasses parse-time validation.
        """
        error_prefix = (
            'Jira base_url must be a clean https:// origin (like "https://jira.example.com")'
        )
        if not isinstance(base_url, str) or not base_url.strip():
            raise JiraAPIError(f"{error_prefix}, got {base_url!r}")
        if _CONTROL_CHARS_RE.search(base_url):
            raise JiraAPIError(
                f"{error_prefix}: control characters are not allowed, got {base_url!r}"
            )
        for bad_char in ("?", "#", "\\"):
            if bad_char in base_url:
                # A query, fragment, or backslash could smuggle path/request
                # components past the strict origin rule.
                raise JiraAPIError(
                    f"{error_prefix}: query, fragment, or backslash is not allowed, "
                    f"got {base_url!r}"
                )
        if any(char.isspace() for char in base_url):
            raise JiraAPIError(f"{error_prefix}: whitespace is not allowed, got {base_url!r}")
        try:
            parsed = urllib.parse.urlsplit(base_url)
            # Touching `.port` forces the ValueError check for malformed
            # IPv6 literals (urlsplit) and out-of-range or non-numeric ports
            # (the property). Both must surface inside the tracker error
            # hierarchy, never as a bare ValueError.
            _ = parsed.port
        except ValueError as exc:
            raise JiraAPIError(f"{error_prefix}: {exc}") from exc
        if parsed.scheme.lower() != "https":
            # Credentials must never be sent over plaintext transport.
            raise JiraAPIError(f"{error_prefix}, got {base_url!r}")
        if not parsed.netloc or not parsed.hostname:
            # "https://" without a host would fail later with an uncaught
            # ValueError inside urllib; reject it at construction.
            raise JiraAPIError(f"{error_prefix}: host is required, got {base_url!r}")
        if parsed.username is not None or parsed.password is not None:
            raise JiraAPIError(f"{error_prefix}: userinfo is not allowed, got {base_url!r}")
        if parsed.path != "":
            # A trailing slash (or any non-root path) would double-slash the
            # interpolated REST paths; reject instead of normalizing.
            raise JiraAPIError(
                f"{error_prefix}: path must be empty (no trailing slash), got {base_url!r}"
            )
        self._base_url = base_url

    @classmethod
    def from_env(cls, *, base_url: str, project_key: str) -> UrllibJiraClient:
        """Instantiate from the environment.

        `JIRA_EMAIL` / `JIRA_API_TOKEN` are read RAW and passed to `cls(...)`
        so CR/LF control characters in env vars fail closed instead of being
        silently stripped before validation. No API-URL env override in v1 —
        `base_url` is config-driven.
        """
        email = os.environ.get("JIRA_EMAIL", "")
        api_token = os.environ.get("JIRA_API_TOKEN", "")
        return cls(email=email, api_token=api_token, base_url=base_url, project_key=project_key)

    def _open(self, req: urllib.request.Request) -> Any:
        """Perform the HTTP request via the hardened opener (patchable seam for tests)."""
        return self._opener.open(req, timeout=self._timeout_s)

    def _request(
        self,
        *,
        method: str,
        url: str,
        payload: dict[str, Any] | None = None,
        allow_empty: bool = False,
        expect: type = dict,
    ) -> Any:
        """Send one request and return the decoded JSON object (fail-closed).

        Every failure mode — HTTP error, network/timeout/connection failure,
        an empty response body, invalid JSON, and a non-object JSON envelope
        — raises `JiraAPIError`. No retry/backoff (parity with `linear.py`).
        `allow_empty=True` lets bodyless write responses (`204 No Content`
        from label updates and workflow transitions) flow through as `None`;
        a NON-empty response still decodes and validates strictly — invalid
        JSON, a non-object envelope, and HTTP failures fail closed
        regardless of the flag. `expect=list` is for endpoints that answer
        with a JSON array.
        """
        headers: dict[str, str] = {
            "Accept": "application/json",
            "Authorization": self._auth_header,
            "User-Agent": self._user_agent,
        }
        data: bytes | None = None
        if payload is not None:
            # Content-Type is sent only when a JSON request body is sent.
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with self._open(req) as resp:
                status = getattr(resp, "status", 200)
                raw_bytes = resp.read()
        except urllib.error.HTTPError as exc:
            err_body = ""
            with contextlib.suppress(Exception):
                err_body = exc.read().decode("utf-8", errors="replace")
            raise JiraAPIError(
                f"Jira API {url} failed with HTTP {exc.code}: {err_body or exc.reason}",
                status_code=exc.code,
                url=url,
                body=err_body,
            ) from exc
        except urllib.error.URLError as exc:
            raise JiraAPIError(f"Jira API {url} network error: {exc.reason}", url=url) from exc
        except TimeoutError as exc:
            raise JiraAPIError(
                f"Jira API {url} timed out after {self._timeout_s}s", url=url
            ) from exc
        except (http.client.HTTPException, OSError) as exc:
            # `http.client` raises protocol-level failures mid-read
            # (RemoteDisconnected, IncompleteRead, BadStatusLine) and the
            # socket/SSL layers raise OSErrors that are neither URLError nor
            # TimeoutError; none of them may escape the tracker hierarchy.
            raise JiraAPIError(f"Jira API {url} connection error: {exc}", url=url) from exc

        if not raw_bytes:
            if allow_empty:
                return None
            raise JiraAPIError(
                f"Jira API {url} returned an empty response",
                status_code=status,
                url=url,
            )
        try:
            decoded = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise JiraAPIError(
                f"Jira API {url} returned invalid JSON: {exc}",
                status_code=status,
                url=url,
            ) from exc
        if not isinstance(decoded, expect):
            shape = "array" if expect is list else "object"
            raise JiraAPIError(
                f"Jira API {url} returned a non-{shape} JSON payload",
                status_code=status,
                url=url,
            )
        return decoded

    def verify_credentials(self) -> str:
        """One-shot auth probe against `GET /rest/api/3/myself` (fail-closed).

        Returns the credential's own `accountId` on success. Exists because
        every other read path fails OPEN on dead auth: the JQL search
        endpoint answers an INVALID Basic credential with HTTP 200 and an
        empty `issues` list (so `list_ready_issues` would return `[]` and a
        scheduled poller would silently idle), while issue-rooted endpoints
        report no-permission as HTTP 404 (`JiraNotFoundError` —
        indistinguishable from a deleted issue). `GET /rest/api/3/myself` is
        the disambiguator: it answers HTTP 401 on bad auth correctly. On
        401/403 this raises `JiraAuthError` with an auth-specific message;
        every other failure (network, 5xx, malformed payload) raises inside
        the normal `JiraAPIError` hierarchy. `myself` is same-origin, so the
        hardened opener applies unchanged (HTTPS-only, no cross-origin
        Authorization forwarding) and the credential never appears in any
        exception message.
        """
        url = f"{self._base_url}/rest/api/3/myself"
        try:
            payload = self._request(method="GET", url=url)
        except JiraAPIError as exc:
            if exc.status_code in (401, 403):
                raise JiraAuthError(
                    f"Jira credential rejected by {url} with HTTP {exc.status_code}; "
                    "check JIRA_EMAIL / JIRA_API_TOKEN against the configured "
                    "[jira] site (failing closed: Jira's search endpoint answers "
                    "a dead token with an empty 200, so intake must not proceed)",
                    status_code=exc.status_code,
                    url=url,
                    body=exc.body,
                ) from exc
            raise
        assert payload is not None  # `_request` raises on empty reads
        raw_account_id = payload.get("accountId")
        if not isinstance(raw_account_id, str) or not raw_account_id.strip():
            # A missing/blank/non-string accountId means the payload is not
            # the identity document we probed for: fail closed rather than
            # return "" (which would silently match nothing in caller-side
            # identity comparisons).
            raise JiraAPIError(f"Jira API {url} response must carry a non-blank accountId")
        return raw_account_id.strip()

    def list_project_statuses(self) -> list[tuple[str, str]]:
        """List the project's distinct `(status name, status category key)` pairs."""
        url = f"{self._base_url}/rest/api/3/project/{self._project_key}/statuses"
        statuses: list[tuple[str, str]] = []
        # The endpoint repeats every status under each issue type that uses it.
        for issue_type in self._request(method="GET", url=url, expect=list):
            entries = issue_type.get("statuses") if isinstance(issue_type, dict) else None
            if not isinstance(entries, list):
                raise JiraAPIError("Jira project statuses must be grouped by issue type")
            for entry in entries:
                name = entry.get("name") if isinstance(entry, dict) else None
                category = entry.get("statusCategory") if isinstance(entry, dict) else None
                key = category.get("key") if isinstance(category, dict) else None
                if not isinstance(name, str) or not name.strip() or not isinstance(key, str):
                    raise JiraAPIError("Jira project status must carry a name and a category key")
                statuses.append((name.strip(), key.lower()))
        if not statuses:
            raise JiraAPIError(f"Jira project {self._project_key!r} has no statuses")
        return list(dict.fromkeys(statuses))

    def _issue_ref(self, issue_id: str) -> str:
        """Trim and percent-encode an issue reference as one path segment.

        References are used verbatim apart from whitespace trimming — no case
        canonicalization, no identifier-resolution cache (Jira REST v3
        accepts `issueIdOrKey` natively). Encoding with `safe=""` keeps `/`,
        `?`, or `#` in a reference from reshaping the request.
        """
        if not isinstance(issue_id, str) or not issue_id.strip():
            raise JiraNotFoundError(f"Jira issue id is required, got {issue_id!r}")
        return urllib.parse.quote(issue_id.strip(), safe="")

    def get_issue(self, issue_id: str) -> TrackerIssue:
        """Fetch one issue and enforce the configured project scope."""
        trimmed = issue_id.strip() if isinstance(issue_id, str) else ""
        ref = self._issue_ref(issue_id)
        url = f"{self._base_url}/rest/api/3/issue/{ref}?fields={','.join(_ISSUE_FIELDS)}"
        try:
            payload = self._request(method="GET", url=url)
        except JiraAPIError as exc:
            # Scoped not-found translation: this endpoint roots at exactly
            # ONE issue, so an HTTP 404 here IS the issue. A cross-project or
            # transport failure must never read as a missing issue.
            _translate_issue_404(exc, trimmed)
        assert payload is not None  # `_request` raises on empty reads
        return _normalize_jira_issue(
            payload, project_key=self._project_key, base_url=self._base_url
        )

    def list_ready_issues(
        self, label: str, *, limit: int = READY_ISSUES_DEFAULT_LIMIT
    ) -> list[TrackerIssue]:
        """List open issues carrying `label`, oldest first (deterministic dispatch).

        Pages the new JQL search endpoint (`POST /rest/api/3/search/jql`)
        via `nextPageToken`, capped at `MAX_PAGES`. Unlike the issue-rooted
        endpoints, a 404 here means a bad `base_url`/server and raises plain
        `JiraAPIError` — never `JiraNotFoundError`.
        """
        if not isinstance(label, str) or not label.strip():
            # Fail-closed guard: an empty label filter would silently mark
            # EVERY open issue ready-for-work — the exact failure mode
            # [labels] validation rejects at parse time.
            raise JiraAPIError(
                "list_ready_issues requires a non-empty ready-label "
                "(an empty label would list every open issue)"
            )
        if _CONTROL_CHARS_RE.search(label):
            # Control characters must be rejected before they reach the JQL
            # builder or the transport.
            raise JiraAPIError("list_ready_issues label must not contain control characters")
        if limit is not None:
            if isinstance(limit, bool) or not isinstance(limit, int):
                raise JiraAPIError(
                    f"list_ready_issues limit must be an integer, got {type(limit).__name__}"
                )
            if limit < 0:
                # A negative cap must not silently widen the listing.
                raise JiraAPIError(f"list_ready_issues limit must be non-negative, got {limit}")
        if limit == 0:
            # Linear parity: a zero cap short-circuits without network I/O.
            return []
        body: dict[str, Any] = {
            "jql": (
                f"project = {_jql_string_literal(self._project_key)} "
                f"AND labels = {_jql_string_literal(label.strip())} "
                "AND statusCategory != Done "
                "ORDER BY created ASC"
            ),
            "maxResults": _SEARCH_PAGE_SIZE,
            "fields": list(_ISSUE_FIELDS),
        }
        results: list[dict[str, Any]] = []
        sent_token: str | None = None
        seen_tokens: set[str] = set()
        pages = 0
        while True:
            if pages >= self.MAX_PAGES:
                raise JiraAPIError(
                    f"Jira search pagination exceeded {self.MAX_PAGES} pages; "
                    "refusing to continue (possible stuck nextPageToken)."
                )
            request_body = dict(body)
            if sent_token is not None:
                # Omitted on the first request (never send null).
                request_body["nextPageToken"] = sent_token
            payload = self._request(
                method="POST",
                url=f"{self._base_url}/rest/api/3/search/jql",
                payload=request_body,
            )
            pages += 1
            self._validate_search_warnings(payload)
            raw_issues = payload.get("issues")
            if not isinstance(raw_issues, list):
                raise JiraAPIError("Jira search response issues must be a list")
            for item in raw_issues:
                if not isinstance(item, dict):
                    # Valid-JSON but malformed payloads must fail closed as
                    # an API error, not crash later with a bare TypeError.
                    raise JiraAPIError("Unexpected non-object entry in Jira search issues")
            results.extend(raw_issues)
            if limit is not None and len(results) >= limit:
                # Short-circuit like `_paginate_connection`'s max_items: the
                # returned list may be shorter than `limit` after filtering,
                # but a small limit must never page to exhaustion.
                break
            raw_token = payload.get("nextPageToken")
            if raw_token is not None:
                if not isinstance(raw_token, str):
                    # Must fail closed inside the hierarchy, never as a bare
                    # TypeError from hashing/comparing a non-string token.
                    raise JiraAPIError(
                        "Jira search returned a non-string nextPageToken: "
                        f"{type(raw_token).__name__}"
                    )
                if raw_token:
                    if raw_token in seen_tokens:
                        # Covers a token equal to the one just sent, too: the
                        # sent token was previously returned and recorded.
                        raise JiraAPIError(
                            f"Jira search pagination repeated nextPageToken {raw_token!r}; "
                            "refusing to continue (possible stuck cursor)."
                        )
                    seen_tokens.add(raw_token)
                    sent_token = raw_token
                    continue
            # Absence (or emptiness) of nextPageToken means end-of-results —
            # `isLast` is not required — except an explicit `isLast: false`
            # with a missing/empty token is a contract violation (fail-closed).
            if payload.get("isLast") is False:
                raise JiraAPIError(
                    "Jira search reported isLast=false without a nextPageToken; "
                    "refusing to continue."
                )
            break
        ready: list[TrackerIssue] = []
        for raw in results[:limit]:  # limit=None slices to the full list
            issue = _normalize_jira_issue(
                raw, project_key=self._project_key, base_url=self._base_url
            )
            if issue.is_open:
                # Client-side re-filter (defense-in-depth, mirroring
                # linear.py): a closed-state node that slipped past the JQL
                # filter must not be dispatched.
                ready.append(issue)
        return ready

    @staticmethod
    def _validate_search_warnings(payload: dict[str, Any]) -> None:
        """Fail closed on any non-trivial `warnings` payload from the search endpoint.

        `warnings` is an experimental OpenAPI `SearchJqlResponse` field whose
        items are `SearchWarning` OBJECTS — joining or indexing them as
        strings would be wrong, so only `str()` of the whole list is used.
        Presence with a non-list shape (including falsy non-lists like `""`
        or `{}`) is a contract violation, not an empty warning set.
        """
        raw_warnings = payload.get("warnings")
        if raw_warnings is None:
            return
        if not isinstance(raw_warnings, list):
            raise JiraAPIError(
                f"Jira search returned malformed warnings (non-list): {str(raw_warnings)}"
            )
        if raw_warnings:
            raise JiraAPIError(
                f"Jira search returned warnings; failing closed: {str(raw_warnings)}"
            )

    def list_issue_comments(self, issue_id: str) -> list[dict[str, Any]]:
        """List an issue's comments normalized to the GitHub-shaped contract.

        Verifies project scope FIRST (via `get_issue`'s cross-project guard):
        Jira API tokens are site-wide, not project-scoped, so foreign-project
        comments must never feed `markers.py`'s author-filtered marker
        counting. Pagination is driven off `total` with `startAt`/`maxResults`
        math, capped at `MAX_PAGES`.
        """
        trimmed = issue_id.strip() if isinstance(issue_id, str) else ""
        # Scope verification (and 404 translation) happens in get_issue,
        # before any comment read.
        self.get_issue(trimmed)
        ref = self._issue_ref(issue_id)
        normalized: list[dict[str, Any]] = []
        start_at = 0
        fetched = 0
        prev_total: int | None = None
        pages = 0
        while True:
            if pages >= self.MAX_PAGES:
                raise JiraAPIError(
                    f"Jira comment pagination exceeded {self.MAX_PAGES} pages; "
                    "refusing to continue."
                )
            url = (
                f"{self._base_url}/rest/api/3/issue/{ref}/comment"
                f"?startAt={start_at}&maxResults={_COMMENTS_PAGE_SIZE}"
            )
            try:
                payload = self._request(method="GET", url=url)
            except JiraAPIError as exc:
                # Scoped not-found translation: this endpoint roots at
                # exactly one issue, so an HTTP 404 here IS the issue (e.g.
                # a reference whose issue was deleted between the scope
                # check and the comment read).
                _translate_issue_404(exc, trimmed)
            pages += 1
            assert payload is not None  # `_request` raises on empty reads
            raw_total = payload.get("total")
            if not isinstance(raw_total, int) or isinstance(raw_total, bool) or raw_total < 0:
                raise JiraAPIError("Jira comment response must carry a non-negative integer total")
            page_comments = payload.get("comments")
            if not isinstance(page_comments, list):
                raise JiraAPIError("Jira comment response comments must be a list")
            for entry in page_comments:
                if not isinstance(entry, dict):
                    raise JiraAPIError("Unexpected non-object entry in Jira issue comments")
            if raw_total < fetched:
                raise JiraAPIError(
                    f"Jira comment total {raw_total} dropped below {fetched} fetched "
                    "comments; refusing to continue."
                )
            if prev_total is not None and raw_total < prev_total:
                raise JiraAPIError(
                    f"Jira comment total regressed from {prev_total} to {raw_total}; "
                    "refusing to continue."
                )
            prev_total = raw_total
            normalized.extend(_normalize_jira_comment(entry) for entry in page_comments)
            fetched += len(page_comments)
            start_at += len(page_comments)
            if fetched >= raw_total:
                # Driven off `total`: total == 0 never issues a second
                # request, and a first-page `startAt >= total` stops
                # immediately.
                break
            if not page_comments:
                # startAt stopped advancing while comments remain: the
                # stuck-pagination analog of the cursor guard.
                raise JiraAPIError(
                    "Jira comment pagination made no progress (stuck startAt); "
                    "refusing to continue."
                )
        return normalized

    def post_issue_comment(self, issue_id: str, body: str) -> dict[str, Any]:
        """Post one comment to an issue and return the normalized comment.

        Validates `body` BEFORE any network I/O (fail-closed): a blank or
        non-string body must never reach the transport. Project scope is
        verified via `get_issue` before the write, then the text is sent as
        ADF v1 (`text_to_adf`) — Jira REST v3 stores comment bodies in ADF,
        not markdown — with `allow_empty=False`, so an empty 200/201
        response fails closed instead of fabricating a comment dict. The
        payload is normalized via `_normalize_jira_comment` so `body`,
        `user.login`, and `created_at` match the `IssueTrackerClient` /
        `markers.py` contract.
        """
        if not isinstance(body, str) or not body.strip():
            raise JiraAPIError("post_issue_comment requires a non-empty body")
        trimmed = issue_id.strip() if isinstance(issue_id, str) else ""
        # Scope verification (and 404 translation) happens in get_issue,
        # before any write request.
        self.get_issue(trimmed)
        ref = self._issue_ref(issue_id)
        url = f"{self._base_url}/rest/api/3/issue/{ref}/comment"
        try:
            payload = self._request(method="POST", url=url, payload={"body": text_to_adf(body)})
        except JiraAPIError as exc:
            # Issue-rooted endpoint: a 404 here IS the issue (e.g. the issue
            # was deleted between the scope check and the write).
            _translate_issue_404(exc, trimmed)
        assert payload is not None  # `_request` raises on empty reads
        return _normalize_jira_comment(payload)

    def add_labels(self, issue_id: str, labels: list[str]) -> None:
        """Add labels to an issue atomically (zero-I/O no-op for an empty list).

        Validates inputs BEFORE any network I/O: a bare string would iterate
        per-character into bogus label names, and blank or control-character
        entries must never reach the transport. Empty `labels == []` is a
        zero-I/O no-op (parity with `linear.py`). Names are stripped and
        deduplicated order-preservingly (`dict.fromkeys`), then applied via
        the atomic `update.labels` `add` operations — never a read-modify-
        write of the label list, which would race concurrent editors. Jira's
        no-spaces label rule is deliberately NOT special-cased here (parity
        with the Architecture Doc §3): an invalid label surfaces as Jira's
        HTTP 400 → `JiraAPIError`. `allow_empty=True` accepts the
        `204 No Content` response.
        """
        if not isinstance(labels, list):
            raise JiraAPIError("add_labels requires a list of label names")
        for label in labels:
            if not isinstance(label, str):
                raise JiraAPIError(f"Label names must be strings, got {type(label).__name__}")
            if not label.strip():
                raise JiraAPIError("Label names must be non-empty strings")
            if _CONTROL_CHARS_RE.search(label):
                raise JiraAPIError("Label names must not contain control characters")
        if not labels:
            # An empty request would only burn a round-trip; treat it as a
            # zero-I/O no-op.
            return None
        trimmed = issue_id.strip() if isinstance(issue_id, str) else ""
        # Scope verification (and 404 translation) happens in get_issue,
        # before any write request.
        self.get_issue(trimmed)
        ref = self._issue_ref(issue_id)
        # `dict.fromkeys` dedupes repeated names, order-preserving.
        unique_names = list(dict.fromkeys(label.strip() for label in labels))
        url = f"{self._base_url}/rest/api/3/issue/{ref}"
        try:
            self._request(
                method="PUT",
                url=url,
                payload={"update": {"labels": [{"add": name} for name in unique_names]}},
                allow_empty=True,
            )
        except JiraAPIError as exc:
            # Issue-rooted endpoint: a 404 here IS the issue.
            _translate_issue_404(exc, trimmed)
        return None

    def remove_label(self, issue_id: str, label: str) -> None:
        """Remove one label from an issue (`204 No Content`; server-idempotent).

        Validates `label` BEFORE any network I/O (fail-closed): a blank or
        non-string name, or one carrying control characters, must never
        reach the transport. Project scope is verified via `get_issue`
        before the write, then the removal is issued as an atomic
        `update.labels` `remove` operation with `allow_empty=True` —
        removing an already-absent label is idempotent server-side. Jira's
        no-spaces label rule is NOT special-cased here: an invalid label
        surfaces as Jira's HTTP 400 → `JiraAPIError`.
        """
        if not isinstance(label, str) or not label.strip():
            raise JiraAPIError("remove_label requires a non-empty label name")
        if _CONTROL_CHARS_RE.search(label):
            raise JiraAPIError("Label names must not contain control characters")
        trimmed = issue_id.strip() if isinstance(issue_id, str) else ""
        # Scope verification (and 404 translation) happens in get_issue,
        # before any write request.
        self.get_issue(trimmed)
        ref = self._issue_ref(issue_id)
        url = f"{self._base_url}/rest/api/3/issue/{ref}"
        try:
            self._request(
                method="PUT",
                url=url,
                payload={"update": {"labels": [{"remove": label.strip()}]}},
                allow_empty=True,
            )
        except JiraAPIError as exc:
            # Issue-rooted endpoint: a 404 here IS the issue.
            _translate_issue_404(exc, trimmed)
        return None

    @staticmethod
    def _validate_transitions(payload: dict[str, Any]) -> list[dict[str, Any]]:
        """Validate the `/transitions` payload shape (fail-closed)."""
        raw_transitions = payload.get("transitions")
        if not isinstance(raw_transitions, list):
            raise JiraAPIError("Jira transitions response must carry a transitions list")
        transitions: list[dict[str, Any]] = []
        for entry in raw_transitions:
            if not isinstance(entry, dict):
                # Valid-JSON but malformed payloads must fail closed as an
                # API error, never crash later with a bare TypeError.
                raise JiraAPIError("Unexpected non-object entry in Jira transitions")
            transitions.append(entry)
        return transitions

    @staticmethod
    def _select_transition_id(transitions: list[dict[str, Any]], target: str) -> str:
        """Resolve the transition that moves an issue into `target` (two-pass).

        Pass one matches every transition's `to.name` (the state the
        transition moves the issue INTO); pass two falls back to the
        transition's own `name` only when NO `to.name` matched anywhere, so
        `to.name` always takes precedence regardless of list order. Both
        passes compare trimmed and casefolded. The matched entry's `id` must
        be a non-empty string (the transition POST keys on it verbatim);
        anything else — and an unmatched target — fails closed, listing the
        available transition and target names.
        """

        def _names(entry: dict[str, Any]) -> tuple[str, str]:
            """Return the transition's own name and its target state name."""
            own = entry.get("name")
            to = entry.get("to")
            to_name = to.get("name") if isinstance(to, dict) else None
            own_str = own if isinstance(own, str) else ""
            to_str = to_name if isinstance(to_name, str) else ""
            return own_str, to_str

        def _validated_id(entry: dict[str, Any]) -> str:
            raw_id = entry.get("id")
            if not isinstance(raw_id, str) or not raw_id.strip():
                raise JiraAPIError("Matched Jira transition carries no usable id")
            return raw_id.strip()

        target_folded = target.casefold()
        for entry in transitions:
            _, to_name = _names(entry)
            if to_name.strip().casefold() == target_folded:
                return _validated_id(entry)
        for entry in transitions:
            own_name, _ = _names(entry)
            if own_name.strip().casefold() == target_folded:
                return _validated_id(entry)
        available = "; ".join(
            f"name={own_name!r} to.name={to_name!r}"
            for own_name, to_name in map(_names, transitions)
        )
        raise JiraAPIError(
            f"Jira has no transition to workflow state {target!r}; "
            f"available transitions: {available}"
        )

    def set_workflow_state(self, issue_id: str, state_name: str) -> None:
        """Transition an issue to a workflow state by name (documented no-ops).

        A blank or non-string `state_name` means the state mapping is
        disabled in config — a zero-I/O no-op (parity with `linear.py`).
        Otherwise project scope is verified via `get_issue` FIRST, and an
        issue already sitting in the target state (trimmed, case-insensitive)
        short-circuits WITHOUT calling `/transitions` — Jira workflows often
        omit self-transitions, so re-transitioning would fail. Transitions
        are fetched (`allow_empty=False`), structurally validated, and
        resolved with the two-pass `to.name`-then-`name` match (see
        `_select_transition_id`), then executed via `POST .../transitions`
        with `allow_empty=True` (`204 No Content`).
        """
        if not isinstance(state_name, str) or not state_name.strip():
            return None
        target = state_name.strip()
        trimmed = issue_id.strip() if isinstance(issue_id, str) else ""
        # Scope verification (and 404 translation) happens in get_issue,
        # before any transition request.
        issue = self.get_issue(trimmed)
        if issue.state_name.strip().casefold() == target.casefold():
            # Idempotent short-circuit: no /transitions round-trip at all.
            return None
        ref = self._issue_ref(issue_id)
        url = f"{self._base_url}/rest/api/3/issue/{ref}/transitions"
        try:
            payload = self._request(method="GET", url=url)
        except JiraAPIError as exc:
            # Issue-rooted endpoint: a 404 here IS the issue.
            _translate_issue_404(exc, trimmed)
        assert payload is not None  # `_request` raises on empty reads
        transitions = self._validate_transitions(payload)
        transition_id = self._select_transition_id(transitions, target)
        try:
            self._request(
                method="POST",
                url=url,
                payload={"transition": {"id": transition_id}},
                allow_empty=True,
            )
        except JiraAPIError as exc:
            # Issue-rooted endpoint: a 404 here IS the issue (e.g. the issue
            # was deleted between the transitions fetch and the POST).
            _translate_issue_404(exc, trimmed)
        return None
