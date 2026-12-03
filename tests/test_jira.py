"""Tests for the `UrllibJiraClient` protocol implementation, ADF helpers, and transport hardening.

Offline unit tests mirroring `tests/test_linear.py`'s seams: a `_FakeResponse`
plus a monkeypatched `client._open` fake that routes by URL method + path
(Jira is REST, not GraphQL operation names).
"""

from __future__ import annotations

import base64
import http.client
import inspect
import io
import itertools
import json
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from typing import Any

import pytest

from recursion_foundry_ci import markers
from recursion_foundry_ci._http import _SameOriginRedirectHandler
from recursion_foundry_ci.jira import (
    JiraAPIError,
    JiraAuthError,
    JiraNotFoundError,
    UrllibJiraClient,
    adf_to_text,
    text_to_adf,
)
from recursion_foundry_ci.tracker import (
    IssueTrackerClient,
    TrackerAPIError,
    TrackerNotFoundError,
)

BASE_URL = "https://jira.example.com"
PROJECT_KEY = "REC"
EMAIL = "worker@example.com"
TOKEN = "t0ken"
AUTH = "Basic " + base64.b64encode(f"{EMAIL}:{TOKEN}".encode()).decode()

ISSUE_ROUTE = "GET /rest/api/3/issue/REC-42"
COMMENTS_ROUTE = "GET /rest/api/3/issue/REC-42/comment"
SEARCH_ROUTE = "POST /rest/api/3/search/jql"
COMMENT_POST_ROUTE = "POST /rest/api/3/issue/REC-42/comment"
MYSELF_ROUTE = "GET /rest/api/3/myself"
ISSUE_PUT_ROUTE = "PUT /rest/api/3/issue/REC-42"
TRANSITIONS_ROUTE = "GET /rest/api/3/issue/REC-42/transitions"
TRANSITION_POST_ROUTE = "POST /rest/api/3/issue/REC-42/transitions"

# All seven `IssueTrackerClient` protocol members, in protocol order.
PROTOCOL_METHODS = (
    "get_issue",
    "list_ready_issues",
    "list_issue_comments",
    "post_issue_comment",
    "add_labels",
    "remove_label",
    "set_workflow_state",
)

FIELDS_QUERY = "fields=summary,description,status,labels,project"


class _FakeResponse:
    def __init__(
        self,
        body: Any,
        headers: dict[str, str] | None = None,
        status: int = 200,
        raw: bytes | None = None,
    ) -> None:
        if raw is not None:
            self._bytes = raw
        else:
            self._bytes = b"" if body is None else json.dumps(body).encode("utf-8")
        self.headers = headers or {}
        self.status = status

    def read(self) -> bytes:
        return self._bytes

    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, *args: object) -> None:
        return None


def _route_key(req: Any) -> str:
    parsed = urllib.parse.urlsplit(req.full_url)
    return f"{req.get_method()} {parsed.path}"


def _body(req: Any) -> dict[str, Any] | None:
    if not req.data:
        return None
    return json.loads(req.data.decode("utf-8"))


def _header(req: Any, name: str) -> str | None:
    """Case-insensitive header lookup (urllib capitalizes header keys)."""
    for key, value in req.headers.items():
        if key.lower() == name.lower():
            return value
    return None


def _client(**overrides: Any) -> UrllibJiraClient:
    kwargs: dict[str, Any] = {
        "email": EMAIL,
        "api_token": TOKEN,
        "base_url": BASE_URL,
        "project_key": PROJECT_KEY,
    }
    kwargs.update(overrides)
    return UrllibJiraClient(**kwargs)


def _patch_client(
    monkeypatch: pytest.MonkeyPatch,
    fake_urlopen: Callable[[Any], Any],
    **client_kwargs: Any,
) -> UrllibJiraClient:
    client = _client(**client_kwargs)
    monkeypatch.setattr(client, "_open", lambda req: fake_urlopen(req))
    return client


def _payload_client(monkeypatch: pytest.MonkeyPatch, payload: dict[str, Any]) -> UrllibJiraClient:
    """Client whose `_open` seam always returns `payload` (for any route)."""
    return _patch_client(monkeypatch, lambda req: _FakeResponse(payload))


def _routed_client(
    monkeypatch: pytest.MonkeyPatch,
    routes: dict[str, Any],
    calls: list[Any],
    **client_kwargs: Any,
) -> UrllibJiraClient:
    """Build a client whose `_open` seam dispatches by URL method + path.

    `routes` maps `"<METHOD> <path>"` to a canned decoded response body, or
    to a callable receiving the request for per-page routing. Every request
    is appended to `calls` for URL/header/body assertions.
    """

    def fake_urlopen(req: Any) -> _FakeResponse:
        calls.append(req)
        key = _route_key(req)
        if key not in routes:
            raise AssertionError(f"Unexpected request: {key} ({req.full_url})")
        response = routes[key]
        if callable(response):
            response = response(req)
        return _FakeResponse(response)

    return _patch_client(monkeypatch, fake_urlopen, **client_kwargs)


def _issue_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": "10001",
        "key": "REC-42",
        "fields": {
            "summary": "Issue 42",
            "description": {
                "type": "doc",
                "version": 1,
                "content": [
                    {
                        "type": "paragraph",
                        "content": [{"type": "text", "text": "Body of issue 42"}],
                    }
                ],
            },
            "status": {"name": "In Progress", "statusCategory": {"key": "indeterminate"}},
            "labels": ["ready-for-work"],
            "project": {"key": "REC"},
        },
    }
    payload.update(overrides)
    return payload


def _comment(comment_id: str) -> dict[str, Any]:
    return {
        "id": comment_id,
        "author": {"accountId": "acc"},
        "body": None,
        "created": None,
    }


def _transitions_payload(**overrides: Any) -> dict[str, Any]:
    """Default available-transitions payload: `to.name` targets In Review/Done."""
    payload: dict[str, Any] = {
        "transitions": [
            {"id": "31", "name": "Go to review", "to": {"name": "In Review"}},
            {"id": "41", "name": "Done", "to": {"name": "Done"}},
        ]
    }
    payload.update(overrides)
    return payload


def _comment_start_at(req: Any) -> int:
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(req.full_url).query)
    return int(query["startAt"][0])


def _http_error(req: Any, code: int, body: bytes = b"boom") -> urllib.error.HTTPError:
    return urllib.error.HTTPError(req.full_url, code, "Error", {}, io.BytesIO(body))


# ---------------------------------------------------------------------------
# Protocol conformance and error hierarchy
# ---------------------------------------------------------------------------


def test_client_satisfies_protocol_with_matching_signatures() -> None:
    # The runtime-checkable protocol checks all seven members; the write
    # methods complete the implementation, so `isinstance` must now hold and
    # every signature must match the protocol exactly.
    client = _client()
    assert isinstance(client, IssueTrackerClient)
    for name in PROTOCOL_METHODS:
        method = getattr(UrllibJiraClient, name, None)
        assert callable(method), f"UrllibJiraClient.{name} is missing"
        protocol_sig = inspect.signature(getattr(IssueTrackerClient, name))
        client_sig = inspect.signature(method)
        protocol_params = list(protocol_sig.parameters.values())[1:]  # drop `self`
        client_params = list(client_sig.parameters.values())[1:]
        assert [(p.name, p.kind, p.default) for p in client_params] == [
            (p.name, p.kind, p.default) for p in protocol_params
        ], f"UrllibJiraClient.{name} signature diverges from the protocol"
        assert str(client_sig.return_annotation) == str(protocol_sig.return_annotation)


def test_jira_error_hierarchy_shares_tracker_base() -> None:
    assert issubclass(JiraAPIError, TrackerAPIError)
    assert issubclass(JiraNotFoundError, TrackerNotFoundError)
    assert issubclass(JiraNotFoundError, JiraAPIError)
    err = JiraAPIError("boom", status_code=502, url="https://x", body="b")
    assert (err.status_code, err.url, err.body) == (502, "https://x", "b")
    assert JiraNotFoundError("gone").status_code == 404


def test_jira_api_error_has_no_graphql_errors_payload() -> None:
    # `errors` is Linear/GraphQL-specific: the Jira hierarchy carries only
    # the shared HTTP context (status_code / url / body).
    err = JiraAPIError("boom", status_code=400)
    assert not hasattr(err, "errors")


# ---------------------------------------------------------------------------
# ADF helpers
# ---------------------------------------------------------------------------


def test_text_to_adf_full_doc_shape() -> None:
    doc = text_to_adf("hello")
    assert doc == {
        "type": "doc",
        "version": 1,
        "content": [{"type": "paragraph", "content": [{"type": "text", "text": "hello"}]}],
    }


def test_text_to_adf_splits_paragraphs_on_blank_lines() -> None:
    doc = text_to_adf("one\ntwo\n\nthree")
    assert [part["type"] for part in doc["content"]] == ["paragraph", "paragraph"]
    assert doc["content"][0]["content"] == [
        {"type": "text", "text": "one"},
        {"type": "hardBreak"},
        {"type": "text", "text": "two"},
    ]
    assert doc["content"][1]["content"] == [{"type": "text", "text": "three"}]


def test_text_to_adf_single_newline_yields_exactly_one_hard_break() -> None:
    # One newline must never yield two hardBreaks (an empty segment emits no
    # text node; the ADF schema forbids empty text nodes).
    doc = text_to_adf("\n")
    assert doc["content"] == [{"type": "paragraph", "content": [{"type": "hardBreak"}]}]
    assert adf_to_text(doc) == "\n"


def test_text_to_adf_empty_paragraph_has_no_content_key() -> None:
    # A paragraph that yields no nodes at all is a bare paragraph node.
    doc = text_to_adf("a\n\n")
    assert doc["content"][0] == {
        "type": "paragraph",
        "content": [{"type": "text", "text": "a"}],
    }
    assert doc["content"][1] == {"type": "paragraph"}


def test_text_to_adf_hardbreak_only_paragraph_emits_them_as_content() -> None:
    doc = text_to_adf("a\n\n\n")
    assert doc["content"][1] == {"type": "paragraph", "content": [{"type": "hardBreak"}]}


def test_text_to_adf_never_emits_empty_text_nodes() -> None:
    doc = text_to_adf("\n\ntext\n\n")
    flattened = [node for paragraph in doc["content"] for node in paragraph.get("content", [])]
    for node in flattened:
        assert node["type"] != "text" or node["text"]


@pytest.mark.parametrize(
    "text",
    [
        "",
        "a",
        "a\nb",
        "\n",
        "\n\n",
        "a\n\n",
        "a\n\n\n",
        "a\n\nb",
        "\n\na",
        "a\n\n\n\nb",
        "x\n\n\n\n",
    ],
)
def test_adf_round_trip_exact(text: str) -> None:
    assert adf_to_text(text_to_adf(text)) == text


def test_adf_round_trip_preserves_html_comment_markers() -> None:
    marker_text = (
        "<!-- ai-review-attempt -->\nattempt 1/2\n\n<!-- rf-ci-mirror-approved -->\n\nfinal"
    )
    assert adf_to_text(text_to_adf(marker_text)) == marker_text


def test_adf_to_text_hard_break_renders_newline() -> None:
    assert adf_to_text({"type": "hardBreak"}) == "\n"


@pytest.mark.parametrize("node_type", ["paragraph", "heading", "codeBlock"])
def test_adf_to_text_inline_containers_concatenate_children(node_type: str) -> None:
    node = {
        "type": node_type,
        "content": [{"type": "text", "text": "a"}, {"type": "text", "text": "b"}],
    }
    assert adf_to_text(node) == "ab"


@pytest.mark.parametrize(
    "node_type",
    [
        "doc",
        "blockquote",
        "panel",
        "bulletList",
        "orderedList",
        "listItem",
        "table",
        "tableRow",
        "tableCell",
        "tableHeader",
        "expand",
    ],
)
def test_adf_to_text_block_containers_join_with_blank_line(node_type: str) -> None:
    node = {
        "type": node_type,
        "content": [
            {"type": "paragraph", "content": [{"type": "text", "text": "a"}]},
            {"type": "paragraph", "content": [{"type": "text", "text": "b"}]},
        ],
    }
    assert adf_to_text(node) == "a\n\nb"


def test_adf_to_text_unknown_container_joins_with_blank_line() -> None:
    node = {
        "type": "someFutureContainerNode",
        "content": [
            {"type": "paragraph", "content": [{"type": "text", "text": "a"}]},
            {"type": "paragraph", "content": [{"type": "text", "text": "b"}]},
        ],
    }
    assert adf_to_text(node) == "a\n\nb"


def test_adf_to_text_accepts_none_and_plain_str() -> None:
    assert adf_to_text(None) == ""
    assert adf_to_text("plain body") == "plain body"


def test_adf_to_text_degrades_malformed_payloads_without_type_error() -> None:
    assert adf_to_text(42) == ""
    assert adf_to_text([1, 2]) == ""
    assert adf_to_text({"type": "doc", "content": None}) == ""
    assert adf_to_text({"type": "doc", "content": "bad"}) == ""
    assert adf_to_text({"type": "paragraph"}) == ""
    assert adf_to_text({"type": "paragraph", "content": [{"type": "text", "text": None}]}) == ""
    assert adf_to_text({"type": "paragraph", "content": [{"type": "text", "text": 7}]}) == ""
    assert adf_to_text({"type": "paragraph", "content": [None]}) == ""


def test_text_to_adf_rejects_non_string_input_fail_closed() -> None:
    for bad in (None, 42, ["x"]):
        with pytest.raises(JiraAPIError):
            text_to_adf(bad)


# ---------------------------------------------------------------------------
# Construction hardening: credentials, headers, project key
# ---------------------------------------------------------------------------


def test_basic_auth_header_is_base64_email_token() -> None:
    assert _client()._auth_header == AUTH


def test_credentials_are_stripped_before_header_construction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[Any] = []
    client = _routed_client(
        monkeypatch,
        {ISSUE_ROUTE: _issue_payload()},
        calls,
        email=f" {EMAIL} ",
        api_token=f" {TOKEN} ",
    )
    client.get_issue("REC-42")
    assert _header(calls[0], "Authorization") == AUTH


def test_accept_header_always_sent_and_content_type_only_with_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[Any] = []
    client = _routed_client(
        monkeypatch,
        {ISSUE_ROUTE: _issue_payload(), SEARCH_ROUTE: {"issues": []}},
        calls,
    )
    client.get_issue("REC-42")
    client.list_ready_issues("ready-for-work")
    assert _header(calls[0], "Accept") == "application/json"
    # Content-Type only when a JSON request body is sent.
    assert _header(calls[0], "Content-Type") is None
    assert _header(calls[1], "Accept") == "application/json"
    assert _header(calls[1], "Content-Type") == "application/json"


def test_colon_in_email_rejected_fail_closed() -> None:
    # RFC 7617 Basic-auth joins <user>:<password> with ':'; an email holding
    # the separator would shift the credential boundary.
    with pytest.raises(JiraAPIError, match="Basic-auth separator"):
        _client(email="user:pass@example.com")


def test_colon_in_api_token_is_allowed(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[Any] = []
    client = _routed_client(
        monkeypatch, {ISSUE_ROUTE: _issue_payload()}, calls, api_token="ab:cd:ef"
    )
    client.get_issue("REC-42")
    expected = "Basic " + base64.b64encode(f"{EMAIL}:ab:cd:ef".encode()).decode()
    assert _header(calls[0], "Authorization") == expected


@pytest.mark.parametrize("bad_email", ["", "   ", None, 42, []])
def test_invalid_email_rejected_fail_closed(bad_email: Any) -> None:
    with pytest.raises(JiraAPIError, match="email is required"):
        _client(email=bad_email)


@pytest.mark.parametrize("bad_token", ["", "   ", None, 42, []])
def test_invalid_api_token_rejected_fail_closed(bad_token: Any) -> None:
    with pytest.raises(JiraAPIError, match="token is required"):
        _client(api_token=bad_token)


def test_control_characters_in_email_rejected_fail_closed() -> None:
    # Validation runs on the RAW pre-strip value: trailing whitespace plus an
    # embedded CRLF must fail closed, not be silently stripped away.
    with pytest.raises(JiraAPIError, match="control characters"):
        _client(email=f" {EMAIL} \r\nX-Injected: yes")


def test_control_characters_in_api_token_rejected_fail_closed() -> None:
    with pytest.raises(JiraAPIError, match="control characters"):
        _client(api_token=f"{TOKEN}\r\nX-Injected: yes")


def test_control_characters_in_user_agent_rejected_fail_closed() -> None:
    with pytest.raises(JiraAPIError, match="user agent"):
        _client(user_agent="rf-ci\r\nInjected: 1")


@pytest.mark.parametrize(
    "bad_key",
    ["", "   ", None, 42, "rec", "REC-2", "1REC", "REC A", "RÉC", "REC\r"],
)
def test_invalid_project_key_rejected_fail_closed(bad_key: Any) -> None:
    # No silent stripping: the JQL scoping interpolates this key verbatim.
    with pytest.raises(JiraAPIError, match="project_key"):
        _client(project_key=bad_key)


@pytest.mark.parametrize("key", ["REC", "R2", "A_1", "RECURSION_FOUNDRY_2"])
def test_valid_project_keys_accepted(key: str) -> None:
    assert _client(project_key=key)._project_key == key


# ---------------------------------------------------------------------------
# Base URL validation (HTTPS-only, strict origin)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://jira.example.com",
        "https://",
        "https://jira.example.com/",
        "https://jira.example.com/rest/api/3",
        "https://jira.example.com?x=1",
        "https://jira.example.com#frag",
        "https://jira.example.com\\evil",
        "https://jira.example .com",
        " https://jira.example.com",
        "https://user:pass@jira.example.com",
        "ftp://jira.example.com",
        None,
        "",
        "   ",
    ],
)
def test_invalid_base_url_rejected_fail_closed(bad_url: Any) -> None:
    with pytest.raises(JiraAPIError, match="https:// origin"):
        _client(base_url=bad_url)


def test_malformed_ipv6_base_url_raises_jira_api_error_not_value_error() -> None:
    with pytest.raises(JiraAPIError, match="https:// origin"):
        _client(base_url="https://[::1")


@pytest.mark.parametrize("bad_port", ["https://jira.example.com:99999", "https://host:notaport"])
def test_invalid_port_base_url_raises_jira_api_error_not_value_error(bad_port: str) -> None:
    # `.port` raises a bare ValueError for out-of-range/non-numeric ports;
    # it must surface inside the tracker error hierarchy.
    with pytest.raises(JiraAPIError, match="https:// origin"):
        _client(base_url=bad_port)


def test_https_scheme_is_case_insensitive() -> None:
    assert _client(base_url="HTTPS://jira.example.com")._base_url == "HTTPS://jira.example.com"


# ---------------------------------------------------------------------------
# from_env
# ---------------------------------------------------------------------------


def test_from_env_reads_raw_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JIRA_EMAIL", EMAIL)
    monkeypatch.setenv("JIRA_API_TOKEN", TOKEN)
    client = UrllibJiraClient.from_env(base_url=BASE_URL, project_key="REC")
    assert client._auth_header == AUTH


def test_from_env_control_characters_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    # Env vars are passed RAW so CRLF injection fails closed instead of
    # being silently stripped before validation.
    monkeypatch.setenv("JIRA_EMAIL", f"{EMAIL}\r\nInjected: 1")
    monkeypatch.setenv("JIRA_API_TOKEN", TOKEN)
    with pytest.raises(JiraAPIError, match="control characters"):
        UrllibJiraClient.from_env(base_url=BASE_URL, project_key="REC")


def test_from_env_token_control_characters_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JIRA_EMAIL", EMAIL)
    # Note: NUL bytes cannot exist in real env vars (the OS rejects them);
    # CRLF is the realistic injection vector to exercise here.
    monkeypatch.setenv("JIRA_API_TOKEN", f"{TOKEN}\r\nInjected: 1")
    with pytest.raises(JiraAPIError, match="control characters"):
        UrllibJiraClient.from_env(base_url=BASE_URL, project_key="REC")


def test_from_env_missing_values_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("JIRA_EMAIL", raising=False)
    monkeypatch.delenv("JIRA_API_TOKEN", raising=False)
    with pytest.raises(JiraAPIError, match="email is required"):
        UrllibJiraClient.from_env(base_url=BASE_URL, project_key="REC")


def test_from_env_no_api_url_env_override(monkeypatch: pytest.MonkeyPatch) -> None:
    # v1 has no JIRA_API_URL-style override: base_url is config-driven.
    monkeypatch.setenv("JIRA_EMAIL", EMAIL)
    monkeypatch.setenv("JIRA_API_TOKEN", TOKEN)
    monkeypatch.setenv("JIRA_API_URL", "https://evil.example.com")
    client = UrllibJiraClient.from_env(base_url=BASE_URL, project_key="REC")
    assert client._base_url == BASE_URL


# ---------------------------------------------------------------------------
# Transport and failure modes (fail-closed)
# ---------------------------------------------------------------------------


def test_http_errors_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_urlopen(req: Any) -> _FakeResponse:
        raise _http_error(req, 503, b"down")

    client = _patch_client(monkeypatch, fake_urlopen)
    with pytest.raises(JiraAPIError, match="HTTP 503") as excinfo:
        client.get_issue("REC-42")
    assert excinfo.value.status_code == 503


def test_network_error_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_urlopen(req: Any) -> _FakeResponse:
        raise urllib.error.URLError("connection refused")

    client = _patch_client(monkeypatch, fake_urlopen)
    with pytest.raises(JiraAPIError, match="network error"):
        client.get_issue("REC-42")


def test_timeout_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_urlopen(req: Any) -> _FakeResponse:
        raise TimeoutError("timed out")

    client = _patch_client(monkeypatch, fake_urlopen)
    with pytest.raises(JiraAPIError, match="timed out"):
        client.get_issue("REC-42")


def test_connection_dropped_mid_read_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_urlopen(req: Any) -> _FakeResponse:
        raise http.client.IncompleteRead(b"partial")

    client = _patch_client(monkeypatch, fake_urlopen)
    with pytest.raises(JiraAPIError, match="connection error"):
        client.get_issue("REC-42")


def test_invalid_json_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _patch_client(monkeypatch, lambda req: _FakeResponse(None, raw=b"{not-json"))
    with pytest.raises(JiraAPIError, match="invalid JSON"):
        client.get_issue("REC-42")


def test_empty_response_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _patch_client(monkeypatch, lambda req: _FakeResponse(None))
    with pytest.raises(JiraAPIError, match="empty response"):
        client.get_issue("REC-42")


def test_non_object_json_envelope_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _patch_client(monkeypatch, lambda req: _FakeResponse([1, 2]))
    with pytest.raises(JiraAPIError, match="non-object JSON payload"):
        client.get_issue("REC-42")


# ---------------------------------------------------------------------------
# verify_credentials auth probe (REC-77)
# ---------------------------------------------------------------------------


def test_verify_credentials_returns_account_id(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[Any] = []
    client = _routed_client(
        monkeypatch,
        {MYSELF_ROUTE: {"accountId": "712020:abc123"}},
        calls,
    )
    assert client.verify_credentials() == "712020:abc123"
    # Exactly one request, a GET to the same-origin /myself path, carrying
    # the Basic credential.
    assert len(calls) == 1
    assert _route_key(calls[0]) == MYSELF_ROUTE
    assert _header(calls[0], "Authorization") == AUTH


def test_verify_credentials_401_fails_closed_with_auth_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_urlopen(req: Any) -> Any:
        raise _http_error(req, 401, b"Unauthorized")

    client = _patch_client(monkeypatch, fake_urlopen)
    with pytest.raises(JiraAuthError, match="credential rejected") as excinfo:
        client.verify_credentials()
    assert excinfo.value.status_code == 401
    assert isinstance(excinfo.value, JiraAPIError)
    rendered = str(excinfo.value)
    assert "HTTP 401" in rendered
    # The credential itself must never leak into the message.
    assert TOKEN not in rendered
    assert AUTH not in rendered


def test_verify_credentials_403_fails_closed_with_auth_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_urlopen(req: Any) -> Any:
        raise _http_error(req, 403, b"Forbidden")

    client = _patch_client(monkeypatch, fake_urlopen)
    with pytest.raises(JiraAuthError, match="HTTP 403") as excinfo:
        client.verify_credentials()
    assert excinfo.value.status_code == 403


def test_verify_credentials_non_auth_error_stays_plain_api_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Only 401/403 mean "dead credential"; a 5xx (or any other failure)
    # re-raises inside the normal JiraAPIError hierarchy, NOT JiraAuthError.
    def fake_urlopen(req: Any) -> Any:
        raise _http_error(req, 500, b"internal error")

    client = _patch_client(monkeypatch, fake_urlopen)
    with pytest.raises(JiraAPIError, match="HTTP 500") as excinfo:
        client.verify_credentials()
    assert not isinstance(excinfo.value, JiraAuthError)


def test_verify_credentials_missing_account_id_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _routed_client(monkeypatch, {MYSELF_ROUTE: {"displayName": "x"}}, [])
    with pytest.raises(JiraAPIError, match="non-blank accountId"):
        client.verify_credentials()


def test_verify_credentials_blank_account_id_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _routed_client(monkeypatch, {MYSELF_ROUTE: {"accountId": "  "}}, [])
    with pytest.raises(JiraAPIError, match="non-blank accountId"):
        client.verify_credentials()


def test_error_messages_are_secret_free(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_urlopen(req: Any) -> _FakeResponse:
        raise _http_error(req, 500, b"internal error")

    client = _patch_client(monkeypatch, fake_urlopen)
    with pytest.raises(JiraAPIError) as excinfo:
        client.get_issue("REC-42")
    rendered = str(excinfo.value)
    # Neither the raw token, the Authorization header, nor its base64
    # component may appear in any exception message.
    assert TOKEN not in rendered
    assert AUTH not in rendered
    assert base64.b64encode(f"{EMAIL}:{TOKEN}".encode()).decode() not in rendered


def test_opener_strips_authorization_on_cross_origin_redirect() -> None:
    client = _client()
    handler = next(h for h in client._opener.handlers if isinstance(h, _SameOriginRedirectHandler))
    original = urllib.request.Request(
        f"{BASE_URL}/rest/api/3/issue/REC-42", headers={"Authorization": AUTH}
    )
    cross = handler.redirect_request(
        original, None, 301, "Moved", {}, "https://evil.example.com/rest/api/3/issue/REC-42"
    )
    assert cross is not None
    assert "Authorization" not in cross.headers
    same = handler.redirect_request(
        original, None, 301, "Moved", {}, f"{BASE_URL}/rest/api/3/issue/REC-42"
    )
    assert same is not None
    assert _header(same, "Authorization") == AUTH
    # Same host but https->http is a plaintext downgrade: strip the credential.
    downgrade = handler.redirect_request(
        original, None, 302, "Found", {}, "http://jira.example.com/rest/api/3/issue/REC-42"
    )
    assert downgrade is not None
    assert "Authorization" not in downgrade.headers


# ---------------------------------------------------------------------------
# get_issue
# ---------------------------------------------------------------------------


def test_get_issue_builds_fields_query_and_normalizes(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[Any] = []
    client = _routed_client(monkeypatch, {ISSUE_ROUTE: _issue_payload()}, calls)
    issue = client.get_issue("REC-42")
    assert calls[0].full_url == f"{BASE_URL}/rest/api/3/issue/REC-42?{FIELDS_QUERY}"
    assert issue.id == "10001"
    assert issue.identifier == "REC-42"
    assert issue.title == "Issue 42"
    assert issue.description == "Body of issue 42"
    assert issue.url == f"{BASE_URL}/browse/REC-42"
    assert issue.is_open is True
    assert issue.state_name == "In Progress"
    assert issue.state_type == "indeterminate"
    # Jira returns a plain JSON array of label strings (not Linear's nodes).
    assert issue.labels == ("ready-for-work",)


def test_get_issue_percent_encodes_ref_as_single_path_segment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ref = "REC 42/a?b#c"
    encoded = urllib.parse.quote(ref, safe="")
    calls: list[Any] = []
    client = _routed_client(
        monkeypatch, {f"GET /rest/api/3/issue/{encoded}": _issue_payload()}, calls
    )
    issue = client.get_issue(ref)
    # The request path must carry exactly one percent-encoded segment: no
    # raw '/', '?', or '#' may reshape the request.
    assert urllib.parse.urlsplit(calls[0].full_url).path == f"/rest/api/3/issue/{encoded}"
    assert "/" not in encoded and "?" not in encoded and "#" not in encoded
    assert issue.identifier == "REC-42"


def test_get_issue_rejects_blank_refs() -> None:
    client = _client()
    for bad in ("", "   ", None, 42):
        with pytest.raises(JiraNotFoundError, match="issue id is required"):
            client.get_issue(bad)


def test_get_issue_http_404_surfaces_as_tracker_not_found(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_urlopen(req: Any) -> _FakeResponse:
        raise _http_error(req, 404, b'{"message":"Issue does not exist"}')

    client = _patch_client(monkeypatch, fake_urlopen)
    with pytest.raises(JiraNotFoundError, match="not found") as excinfo:
        client.get_issue("REC-42")
    assert excinfo.value.status_code == 404
    assert isinstance(excinfo.value, TrackerNotFoundError)


def test_get_issue_rejects_cross_project_issue_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A wrong-project reference is a configuration/intake bug, not a benign
    # missing issue (preflight.py treats 404 as "deleted → skip" and would
    # silently swallow it).
    fields = {**_issue_payload()["fields"], "project": {"key": "OTHER"}}
    client = _payload_client(monkeypatch, _issue_payload(fields=fields))
    with pytest.raises(JiraAPIError, match="refusing cross-project access") as excinfo:
        client.get_issue("REC-42")
    assert not isinstance(excinfo.value, JiraNotFoundError)


def test_get_issue_project_key_matches_case_insensitively(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fields = {**_issue_payload()["fields"], "project": {"key": "rec"}}
    client = _payload_client(monkeypatch, _issue_payload(fields=fields))
    assert client.get_issue("REC-42").identifier == "REC-42"


def test_get_issue_missing_project_field_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    fields = _issue_payload()["fields"]
    del fields["project"]
    client = _payload_client(monkeypatch, _issue_payload(fields=fields))
    with pytest.raises(JiraAPIError, match="refusing cross-project access"):
        client.get_issue("REC-42")


def test_get_issue_non_dict_fields_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _payload_client(monkeypatch, _issue_payload(fields=[1]))
    with pytest.raises(JiraAPIError, match="fields object"):
        client.get_issue("REC-42")


@pytest.mark.parametrize("bad_key", [None, "", "   ", 123, ["REC-42"]])
def test_get_issue_blank_or_non_string_top_level_key_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
    bad_key: Any,
) -> None:
    # Never emit a degenerate ".../browse/" URL.
    client = _payload_client(monkeypatch, _issue_payload(key=bad_key))
    with pytest.raises(JiraAPIError, match="top-level key"):
        client.get_issue("REC-42")


@pytest.mark.parametrize("category", ["done", "future", {"x": 1}, 7, True])
def test_get_issue_unrecognized_state_categories_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
    category: Any,
) -> None:
    fields = {
        **_issue_payload()["fields"],
        "status": {"name": "?", "statusCategory": {"key": category}},
    }
    client = _payload_client(monkeypatch, _issue_payload(fields=fields))
    issue = client.get_issue("REC-42")
    # `is_open` is an ALLOWLIST: "done" and unknown categories stay closed.
    assert issue.is_open is False


def test_get_issue_state_category_missing_or_non_string_degrades_to_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for status in (
        None,
        {},
        {"name": "Done"},
        {"statusCategory": None},
        {"statusCategory": "not-a-dict"},
    ):
        fields = {**_issue_payload()["fields"], "status": status}
        client = _payload_client(monkeypatch, _issue_payload(fields=fields))
        issue = client.get_issue("REC-42")
        assert issue.state_type == ""
        assert issue.is_open is False


def test_get_issue_nulls_degrade_to_empty_strings_not_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = _issue_payload(
        id=None,
        fields={
            "summary": None,
            "description": None,
            "status": None,
            "labels": None,
            "project": {"key": "REC"},
        },
    )
    client = _payload_client(monkeypatch, payload)
    issue = client.get_issue("REC-42")
    assert issue.id == ""
    assert issue.title == ""
    assert issue.description == ""
    assert issue.state_name == ""
    assert issue.state_type == ""
    assert issue.is_open is False
    assert issue.labels == ()
    assert issue.identifier == "REC-42"


def test_get_issue_labels_non_list_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    fields = {**_issue_payload()["fields"], "labels": {"nodes": []}}
    client = _payload_client(monkeypatch, _issue_payload(fields=fields))
    with pytest.raises(JiraAPIError, match="labels payload must be a list"):
        client.get_issue("REC-42")


def test_get_issue_label_entries_coerce_via_str(monkeypatch: pytest.MonkeyPatch) -> None:
    fields = {**_issue_payload()["fields"], "labels": [None, "x", 3, ""]}
    client = _payload_client(monkeypatch, _issue_payload(fields=fields))
    assert client.get_issue("REC-42").labels == ("", "x", "3", "")


def test_get_issue_browse_url_quotes_key(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _payload_client(monkeypatch, _issue_payload(key="REC 1"))
    assert client.get_issue("REC 1").url == f"{BASE_URL}/browse/REC%201"


# ---------------------------------------------------------------------------
# list_ready_issues
# ---------------------------------------------------------------------------


def test_list_ready_issues_sends_jql_body_without_page_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[Any] = []
    client = _routed_client(monkeypatch, {SEARCH_ROUTE: {"issues": []}}, calls)
    client.list_ready_issues("ready-for-work")
    body = _body(calls[0])
    assert body == {
        "jql": 'project = "REC" AND labels = "ready-for-work" AND statusCategory != Done '
        "ORDER BY created ASC",
        "maxResults": 50,
        "fields": ["summary", "description", "status", "labels", "project"],
    }
    assert "nextPageToken" not in body


def test_list_ready_issues_jql_escapes_quotes_and_backslashes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[Any] = []
    client = _routed_client(monkeypatch, {SEARCH_ROUTE: {"issues": []}}, calls)
    client.list_ready_issues('say "hi" \\ path')
    jql = _body(calls[0])["jql"]
    assert 'labels = "say \\"hi\\" \\\\ path"' in jql
    # The project key is regex-validated and needs no escaping.
    assert jql.startswith('project = "REC" ')


def test_list_ready_issues_rejects_blank_label() -> None:
    client = _client()
    for bad in ("", "   ", None):
        with pytest.raises(JiraAPIError, match="non-empty ready-label"):
            client.list_ready_issues(bad)


def test_list_ready_issues_rejects_control_characters_in_label(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _payload_client(monkeypatch, {"issues": []})
    with pytest.raises(JiraAPIError, match="control characters"):
        client.list_ready_issues("ready\r\n-for-work")


@pytest.mark.parametrize("bad_limit", [True, False, 1.5, "5", [5]])
def test_list_ready_issues_rejects_non_integer_limit(bad_limit: Any) -> None:
    client = _client()
    with pytest.raises(JiraAPIError, match="must be an integer"):
        client.list_ready_issues("ready", limit=bad_limit)


def test_list_ready_issues_rejects_negative_limit() -> None:
    client = _client()
    with pytest.raises(JiraAPIError, match="non-negative"):
        client.list_ready_issues("ready", limit=-1)


def test_list_ready_issues_zero_limit_short_circuits_without_io(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_urlopen(req: Any) -> _FakeResponse:
        raise AssertionError("limit=0 must short-circuit without network I/O")

    client = _patch_client(monkeypatch, fake_urlopen)
    assert client.list_ready_issues("ready", limit=0) == []


def test_list_ready_issues_normalizes_and_keeps_only_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    nodes = [
        _issue_payload(key="REC-1", id="1"),
        # A closed node that slipped past the JQL filter is re-filtered
        # client-side (defense-in-depth, fail-closed direction).
        _issue_payload(
            key="REC-2",
            id="2",
            fields={
                **_issue_payload()["fields"],
                "status": {"name": "Done", "statusCategory": {"key": "done"}},
            },
        ),
    ]
    calls: list[Any] = []
    client = _routed_client(monkeypatch, {SEARCH_ROUTE: {"issues": nodes}}, calls)
    ready = client.list_ready_issues("ready-for-work")
    assert [issue.identifier for issue in ready] == ["REC-1"]


def test_list_ready_issues_non_dict_fields_node_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The shared normalizer (and its `fields` guard) serves both call sites.
    client = _payload_client(monkeypatch, {"issues": [_issue_payload(key="REC-3", fields=None)]})
    with pytest.raises(JiraAPIError, match="fields object"):
        client.list_ready_issues("ready-for-work")


def test_list_ready_issues_truncates_to_limit_without_extra_pages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    nodes = [_issue_payload(key=f"REC-{n}", id=str(n)) for n in (1, 2, 3)]
    calls: list[Any] = []
    client = _routed_client(monkeypatch, {SEARCH_ROUTE: {"issues": nodes}}, calls)
    ready = client.list_ready_issues("ready-for-work", limit=2)
    assert [issue.identifier for issue in ready] == ["REC-1", "REC-2"]
    # Stop as soon as `limit` raw issues are collected: one request, not a
    # second page for the tail.
    assert len(calls) == 1


def test_list_ready_issues_may_return_fewer_than_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[Any] = []
    client = _routed_client(
        monkeypatch, {SEARCH_ROUTE: {"issues": [_issue_payload(key="REC-1", id="1")]}}, calls
    )
    ready = client.list_ready_issues("ready-for-work", limit=10)
    assert [issue.identifier for issue in ready] == ["REC-1"]
    assert len(calls) == 1


def test_list_ready_issues_limit_none_is_unbounded(monkeypatch: pytest.MonkeyPatch) -> None:
    nodes = [_issue_payload(key=f"REC-{n}", id=str(n)) for n in (1, 2)]
    calls: list[Any] = []
    client = _routed_client(monkeypatch, {SEARCH_ROUTE: {"issues": nodes}}, calls)
    ready = client.list_ready_issues("ready-for-work", limit=None)
    assert [issue.identifier for issue in ready] == ["REC-1", "REC-2"]


def test_list_ready_issues_paginates_via_next_page_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[Any] = []

    def search(req: Any) -> dict[str, Any]:
        if "nextPageToken" not in _body(req):
            return {"issues": [_issue_payload(key="REC-1", id="1")], "nextPageToken": "tok-2"}
        return {"issues": [_issue_payload(key="REC-2", id="2")]}

    client = _routed_client(monkeypatch, {SEARCH_ROUTE: search}, calls)
    ready = client.list_ready_issues("ready-for-work")
    assert [issue.identifier for issue in ready] == ["REC-1", "REC-2"]
    tokens = [_body(req).get("nextPageToken") for req in calls]
    # Omitted (absent key) on the first request — never sent as null.
    assert tokens == [None, "tok-2"]


def test_list_ready_issues_repeated_next_page_token_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def search(req: Any) -> dict[str, Any]:
        return {"issues": [_issue_payload()], "nextPageToken": "same"}

    client = _routed_client(monkeypatch, {SEARCH_ROUTE: search}, [])
    with pytest.raises(JiraAPIError, match="repeated nextPageToken"):
        client.list_ready_issues("ready-for-work")


def test_list_ready_issues_token_equal_to_just_sent_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A server echoing back the token it was just handed would loop forever.
    def search(req: Any) -> dict[str, Any]:
        return {"issues": [_issue_payload()], "nextPageToken": "echo-token"}

    client = _routed_client(monkeypatch, {SEARCH_ROUTE: search}, [])
    with pytest.raises(JiraAPIError, match="repeated nextPageToken"):
        client.list_ready_issues("ready-for-work")


def test_list_ready_issues_non_string_next_page_token_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def search(req: Any) -> dict[str, Any]:
        if "nextPageToken" not in _body(req):
            return {"issues": [], "nextPageToken": {"oops": 1}}
        return {"issues": []}

    client = _routed_client(monkeypatch, {SEARCH_ROUTE: search}, [])
    with pytest.raises(JiraAPIError, match="non-string nextPageToken"):
        client.list_ready_issues("ready-for-work")


def test_list_ready_issues_islast_false_without_token_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _payload_client(monkeypatch, {"issues": [], "isLast": False})
    with pytest.raises(JiraAPIError, match="isLast=false"):
        client.list_ready_issues("ready-for-work")


def test_list_ready_issues_absence_of_token_means_end_of_results(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # `isLast` is not required: a response without nextPageToken ends the
    # traversal.
    calls: list[Any] = []
    client = _routed_client(monkeypatch, {SEARCH_ROUTE: {"issues": []}}, calls)
    assert client.list_ready_issues("ready-for-work") == []
    assert len(calls) == 1


def test_list_ready_issues_empty_next_page_token_means_end_of_results(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[Any] = []
    client = _routed_client(monkeypatch, {SEARCH_ROUTE: {"issues": [], "nextPageToken": ""}}, calls)
    assert client.list_ready_issues("ready-for-work") == []
    assert len(calls) == 1


def test_list_ready_issues_search_http_404_is_plain_api_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Scoped translation: a 404 on the search endpoint indicates a bad
    # base_url/server, NOT a missing issue.
    def fake_urlopen(req: Any) -> _FakeResponse:
        raise _http_error(req, 404, b"no such endpoint")

    client = _patch_client(monkeypatch, fake_urlopen)
    with pytest.raises(JiraAPIError) as excinfo:
        client.list_ready_issues("ready-for-work")
    assert not isinstance(excinfo.value, JiraNotFoundError)
    assert excinfo.value.status_code == 404


@pytest.mark.parametrize(
    "warnings_value",
    ["", {}, "oops", 42, [{"message": "index stale"}], [None]],
)
def test_list_ready_issues_warnings_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
    warnings_value: Any,
) -> None:
    # Falsy non-lists ("", {}) fail closed too: presence with a wrong shape
    # is a contract violation, not an empty warning set.
    client = _payload_client(monkeypatch, {"issues": [], "warnings": warnings_value})
    with pytest.raises(JiraAPIError, match="warnings"):
        client.list_ready_issues("ready-for-work")


@pytest.mark.parametrize("warnings_value", [None, []])
def test_list_ready_issues_null_or_empty_warnings_are_ok(
    monkeypatch: pytest.MonkeyPatch,
    warnings_value: Any,
) -> None:
    calls: list[Any] = []
    client = _routed_client(
        monkeypatch, {SEARCH_ROUTE: {"issues": [], "warnings": warnings_value}}, calls
    )
    assert client.list_ready_issues("ready-for-work") == []


def test_list_ready_issues_absent_warnings_are_ok(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[Any] = []
    client = _routed_client(monkeypatch, {SEARCH_ROUTE: {"issues": []}}, calls)
    assert client.list_ready_issues("ready-for-work") == []


def test_list_ready_issues_rejects_cross_project_node_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fields = {**_issue_payload()["fields"], "project": {"key": "OTHER"}}
    client = _payload_client(
        monkeypatch, {"issues": [_issue_payload(key="OTHER-1", fields=fields)]}
    )
    with pytest.raises(JiraAPIError, match="refusing cross-project access"):
        client.list_ready_issues("ready-for-work")


def test_list_ready_issues_rejects_non_list_issues_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _payload_client(monkeypatch, {"issues": "bad"})
    with pytest.raises(JiraAPIError, match="issues must be a list"):
        client.list_ready_issues("ready-for-work")


def test_list_ready_issues_rejects_non_object_entries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _payload_client(monkeypatch, {"issues": ["nope"]})
    with pytest.raises(JiraAPIError, match="non-object entry"):
        client.list_ready_issues("ready-for-work")


def test_list_ready_issues_max_pages_cap_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[Any] = []
    counter = itertools.count(1)

    def search(req: Any) -> dict[str, Any]:
        # Fresh token every page: only the page cap can stop the traversal.
        return {"issues": [_issue_payload()], "nextPageToken": f"tok-{next(counter)}"}

    client = _routed_client(monkeypatch, {SEARCH_ROUTE: search}, calls)
    with pytest.raises(JiraAPIError, match="exceeded"):
        # limit=100 keeps the cap unreachable (1 node/page).
        client.list_ready_issues("ready-for-work", limit=100)
    assert len(calls) == UrllibJiraClient.MAX_PAGES


# ---------------------------------------------------------------------------
# list_issue_comments
# ---------------------------------------------------------------------------


def test_list_issue_comments_verifies_scope_before_reading_comments(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Jira API tokens are site-wide: the cross-project guard must fire on
    # the get_issue read BEFORE any comment request is issued.
    fields = {**_issue_payload()["fields"], "project": {"key": "OTHER"}}
    calls: list[Any] = []
    client = _routed_client(monkeypatch, {ISSUE_ROUTE: _issue_payload(fields=fields)}, calls)
    with pytest.raises(JiraAPIError, match="refusing cross-project access"):
        client.list_issue_comments("REC-42")
    assert [_route_key(req) for req in calls] == [ISSUE_ROUTE]


def test_list_issue_comments_routes_both_gets(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[Any] = []
    client = _routed_client(
        monkeypatch,
        {ISSUE_ROUTE: _issue_payload(), COMMENTS_ROUTE: {"comments": [], "total": 0}},
        calls,
    )
    comments = client.list_issue_comments("REC-42")
    assert comments == []
    assert [_route_key(req) for req in calls] == [ISSUE_ROUTE, COMMENTS_ROUTE]
    assert calls[1].full_url == (
        f"{BASE_URL}/rest/api/3/issue/REC-42/comment?startAt=0&maxResults=50"
    )


def test_list_issue_comments_normalizes_marker_contract(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    nodes = [
        {
            "id": "c1",
            "author": {"accountId": "acc-1"},
            "body": {
                "type": "doc",
                "version": 1,
                "content": [
                    {"type": "paragraph", "content": [{"type": "text", "text": "body one"}]}
                ],
            },
            "created": "2026-11-28T00:00:00.000Z",
        },
        # Missing/blank/non-string accountId degrades to "" (the stable
        # identity config.jira.worker_author_id is compared against).
        {"id": "c2", "author": None, "body": None, "created": None},
        {"id": "c3", "author": {"accountId": 7}, "body": {"type": "doc"}, "created": None},
        {"id": "c4", "author": {"accountId": "  "}, "body": None, "created": None},
        # ADF body flattened; `created` (NOT createdAt) feeds created_at.
        {
            "id": "c5",
            "author": {"accountId": "acc-5"},
            "body": "raw string body",
            "created": 12345,
        },
    ]
    calls: list[Any] = []
    client = _routed_client(
        monkeypatch,
        {ISSUE_ROUTE: _issue_payload(), COMMENTS_ROUTE: {"comments": nodes, "total": 5}},
        calls,
    )
    comments = client.list_issue_comments("REC-42")
    # markers.py reads exactly comment["user"]["login"], ["body"], ["created_at"].
    assert comments[0]["user"] == {"login": "acc-1"}
    assert comments[0]["body"] == "body one"
    assert comments[0]["created_at"] == "2026-11-28T00:00:00.000Z"
    assert comments[1]["user"] == {"login": ""}
    assert comments[1]["body"] == ""
    assert comments[1]["created_at"] == ""
    assert comments[2]["user"] == {"login": ""}
    assert comments[3]["user"] == {"login": ""}
    assert comments[4]["user"] == {"login": "acc-5"}
    assert comments[4]["body"] == "raw string body"
    assert comments[4]["created_at"] == "12345"


def test_list_issue_comments_markers_count_with_worker_account_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    nodes = [
        {
            "id": "c1",
            "author": {"accountId": "worker-account-id"},
            "body": text_to_adf("<!-- ai-review-attempt -->\nattempt 1"),
            "created": "2026-11-28T00:00:00.000Z",
        },
        {
            "id": "c2",
            "author": {"accountId": "other-user"},
            "body": text_to_adf("<!-- ai-review-attempt --> spoof"),
            "created": "2026-11-28T01:00:00.000Z",
        },
    ]
    client = _routed_client(
        monkeypatch,
        {ISSUE_ROUTE: _issue_payload(), COMMENTS_ROUTE: {"comments": nodes, "total": 2}},
        [],
    )
    comments = client.list_issue_comments("REC-42")
    assert (
        markers.count_marker(
            comments, markers.MARKER_REVIEW_ATTEMPT, author_login="worker-account-id"
        )
        == 1
    )
    assert markers.count_marker(comments, markers.MARKER_REVIEW_ATTEMPT) == 2


def test_list_issue_comments_paginates_by_total(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[Any] = []
    first_page = [_comment(f"c{index}") for index in range(50)]
    second_page = [_comment(f"d{index}") for index in range(10)]

    def comments(req: Any) -> dict[str, Any]:
        if _comment_start_at(req) == 0:
            return {"comments": first_page, "startAt": 0, "total": 60}
        return {"comments": second_page, "startAt": 50, "total": 60}

    client = _routed_client(
        monkeypatch, {ISSUE_ROUTE: _issue_payload(), COMMENTS_ROUTE: comments}, calls
    )
    result = client.list_issue_comments("REC-42")
    assert [comment["id"] for comment in result] == [f"c{i}" for i in range(50)] + [
        f"d{i}" for i in range(10)
    ]
    start_ats = [_comment_start_at(req) for req in calls if _route_key(req) == COMMENTS_ROUTE]
    # `startAt` advances by the number of comments just returned.
    assert start_ats == [0, 50]


def test_list_issue_comments_total_zero_never_issues_second_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[Any] = []
    client = _routed_client(
        monkeypatch,
        {ISSUE_ROUTE: _issue_payload(), COMMENTS_ROUTE: {"comments": [], "total": 0}},
        calls,
    )
    assert client.list_issue_comments("REC-42") == []
    comment_calls = [req for req in calls if _route_key(req) == COMMENTS_ROUTE]
    assert len(comment_calls) == 1


def test_list_issue_comments_http_404_surfaces_as_tracker_not_found(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_urlopen(req: Any) -> Any:
        if _route_key(req) == COMMENTS_ROUTE:
            raise _http_error(req, 404, b"gone")
        return _FakeResponse(_issue_payload())

    client = _patch_client(monkeypatch, fake_urlopen)
    with pytest.raises(JiraNotFoundError, match="not found") as excinfo:
        client.list_issue_comments("REC-42")
    assert excinfo.value.status_code == 404
    assert isinstance(excinfo.value, TrackerNotFoundError)


def test_list_issue_comments_blank_ref_rejected() -> None:
    client = _client()
    for bad in ("", "   ", None):
        with pytest.raises(JiraNotFoundError, match="issue id is required"):
            client.list_issue_comments(bad)


@pytest.mark.parametrize("bad_total", [None, "5", 1.5, True, False, -1])
def test_list_issue_comments_rejects_invalid_total(
    monkeypatch: pytest.MonkeyPatch,
    bad_total: Any,
) -> None:
    client = _routed_client(
        monkeypatch,
        {ISSUE_ROUTE: _issue_payload(), COMMENTS_ROUTE: {"comments": [], "total": bad_total}},
        [],
    )
    with pytest.raises(JiraAPIError, match="total"):
        client.list_issue_comments("REC-42")


def test_list_issue_comments_rejects_non_list_comments(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _routed_client(
        monkeypatch,
        {ISSUE_ROUTE: _issue_payload(), COMMENTS_ROUTE: {"comments": "bad", "total": 0}},
        [],
    )
    with pytest.raises(JiraAPIError, match="comments must be a list"):
        client.list_issue_comments("REC-42")


def test_list_issue_comments_rejects_non_object_entries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _routed_client(
        monkeypatch,
        {ISSUE_ROUTE: _issue_payload(), COMMENTS_ROUTE: {"comments": ["nope"], "total": 1}},
        [],
    )
    with pytest.raises(JiraAPIError, match="non-object entry"):
        client.list_issue_comments("REC-42")


def test_list_issue_comments_total_regression_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def comments(req: Any) -> dict[str, Any]:
        if _comment_start_at(req) == 0:
            return {"comments": [_comment("c1")], "total": 10}
        return {"comments": [], "total": 8}

    client = _routed_client(
        monkeypatch, {ISSUE_ROUTE: _issue_payload(), COMMENTS_ROUTE: comments}, []
    )
    with pytest.raises(JiraAPIError, match="regressed"):
        client.list_issue_comments("REC-42")


def test_list_issue_comments_total_below_fetched_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def comments(req: Any) -> dict[str, Any]:
        if _comment_start_at(req) == 0:
            return {
                "comments": [_comment("c1"), _comment("c2"), _comment("c3")],
                "total": 10,
            }
        return {"comments": [], "total": 2}

    client = _routed_client(
        monkeypatch, {ISSUE_ROUTE: _issue_payload(), COMMENTS_ROUTE: comments}, []
    )
    with pytest.raises(JiraAPIError, match="dropped below 3 fetched"):
        client.list_issue_comments("REC-42")


def test_list_issue_comments_stuck_pagination_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[Any] = []
    client = _routed_client(
        monkeypatch,
        {ISSUE_ROUTE: _issue_payload(), COMMENTS_ROUTE: {"comments": [], "total": 5}},
        calls,
    )
    with pytest.raises(JiraAPIError, match="no progress"):
        client.list_issue_comments("REC-42")
    assert len([req for req in calls if _route_key(req) == COMMENTS_ROUTE]) == 1


def test_list_issue_comments_max_pages_cap_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[Any] = []

    def comments(req: Any) -> dict[str, Any]:
        # One comment per page against a total the loop can never reach.
        return {"comments": [_comment("stuck")], "total": 999}

    client = _routed_client(
        monkeypatch, {ISSUE_ROUTE: _issue_payload(), COMMENTS_ROUTE: comments}, calls
    )
    with pytest.raises(JiraAPIError, match="exceeded"):
        client.list_issue_comments("REC-42")
    assert len([req for req in calls if _route_key(req) == COMMENTS_ROUTE]) == (
        UrllibJiraClient.MAX_PAGES
    )


# ---------------------------------------------------------------------------
# `_request(..., allow_empty=True)`: 204 No Content vs strict failures
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("status", [200, 204])
def test_request_allow_empty_accepts_bodyless_response(
    monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    # `_FakeResponse(None, status=204)` produces a zero-byte body — the
    # 204 No Content shape label updates and transitions return.
    client = _patch_client(monkeypatch, lambda req: _FakeResponse(None, status=status))
    result = client._request(
        method="PUT", url=f"{BASE_URL}/rest/api/3/issue/REC-42", allow_empty=True
    )
    assert result is None


def test_request_allow_empty_still_fails_closed_on_invalid_json(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A non-empty body must still decode strictly, even with allow_empty.
    client = _patch_client(monkeypatch, lambda req: _FakeResponse(None, raw=b"{not-json"))
    with pytest.raises(JiraAPIError, match="invalid JSON"):
        client._request(method="PUT", url=f"{BASE_URL}/rest/api/3/issue/REC-42", allow_empty=True)


def test_request_allow_empty_still_fails_closed_on_non_object_json(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _patch_client(monkeypatch, lambda req: _FakeResponse([1, 2]))
    with pytest.raises(JiraAPIError, match="non-object JSON payload"):
        client._request(method="PUT", url=f"{BASE_URL}/rest/api/3/issue/REC-42", allow_empty=True)


def test_request_allow_empty_still_fails_closed_on_http_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_urlopen(req: Any) -> _FakeResponse:
        raise _http_error(req, 400, b"bad label")

    client = _patch_client(monkeypatch, fake_urlopen)
    with pytest.raises(JiraAPIError, match="HTTP 400") as excinfo:
        client._request(method="PUT", url=f"{BASE_URL}/rest/api/3/issue/REC-42", allow_empty=True)
    assert excinfo.value.status_code == 400


def test_request_without_allow_empty_still_rejects_empty_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The default stays strict (reads must never fabricate payloads).
    client = _patch_client(monkeypatch, lambda req: _FakeResponse(None, status=204))
    with pytest.raises(JiraAPIError, match="empty response"):
        client._request(method="GET", url=f"{BASE_URL}/rest/api/3/issue/REC-42")


# ---------------------------------------------------------------------------
# post_issue_comment
# ---------------------------------------------------------------------------


def test_post_issue_comment_posts_adf_and_returns_normalized_comment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[Any] = []
    comment = {
        "id": "c9",
        "author": {"accountId": "acc-worker"},
        "body": text_to_adf("working on it"),
        "created": "2026-12-01T00:00:00.000Z",
    }
    client = _routed_client(
        monkeypatch,
        {ISSUE_ROUTE: _issue_payload(), COMMENT_POST_ROUTE: comment},
        calls,
    )
    result = client.post_issue_comment("REC-42", "working on it")
    # Scope verification (get_issue) happens BEFORE the write.
    assert [_route_key(req) for req in calls] == [ISSUE_ROUTE, COMMENT_POST_ROUTE]
    assert calls[1].get_method() == "POST"
    assert calls[1].full_url == f"{BASE_URL}/rest/api/3/issue/REC-42/comment"
    assert _header(calls[1], "Content-Type") == "application/json"
    assert _body(calls[1]) == {"body": text_to_adf("working on it")}
    # markers.py reads exactly comment["user"]["login"], ["body"], ["created_at"].
    assert result["user"] == {"login": "acc-worker"}
    assert result["body"] == "working on it"
    assert result["created_at"] == "2026-12-01T00:00:00.000Z"


def test_post_issue_comment_multi_paragraph_body_travels_as_adf(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    body = "<!-- ai-review-attempt -->\nattempt 1/2\n\nsha abc123"
    calls: list[Any] = []
    client = _routed_client(
        monkeypatch,
        {ISSUE_ROUTE: _issue_payload(), COMMENT_POST_ROUTE: _comment("c1")},
        calls,
    )
    client.post_issue_comment("REC-42", body)
    assert _body(calls[1]) == {"body": text_to_adf(body)}
    # The posted ADF must round-trip back to the exact marker text.
    assert adf_to_text(_body(calls[1])["body"]) == body


@pytest.mark.parametrize("bad_body", ["", "   ", None, 42, []])
def test_post_issue_comment_rejects_blank_body_before_io(
    monkeypatch: pytest.MonkeyPatch,
    bad_body: Any,
) -> None:
    def fake_urlopen(req: Any) -> _FakeResponse:
        raise AssertionError("a blank body must fail closed before any network I/O")

    client = _patch_client(monkeypatch, fake_urlopen)
    with pytest.raises(JiraAPIError, match="non-empty body"):
        client.post_issue_comment("REC-42", bad_body)


def test_post_issue_comment_http_404_surfaces_as_tracker_not_found(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_urlopen(req: Any) -> Any:
        if _route_key(req) == COMMENT_POST_ROUTE:
            raise _http_error(req, 404, b"gone")
        return _FakeResponse(_issue_payload())

    client = _patch_client(monkeypatch, fake_urlopen)
    with pytest.raises(JiraNotFoundError, match="not found") as excinfo:
        client.post_issue_comment("REC-42", "body")
    assert excinfo.value.status_code == 404
    assert isinstance(excinfo.value, TrackerNotFoundError)


def test_post_issue_comment_verifies_scope_before_posting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fields = {**_issue_payload()["fields"], "project": {"key": "OTHER"}}
    calls: list[Any] = []
    client = _routed_client(
        monkeypatch,
        {ISSUE_ROUTE: _issue_payload(fields=fields), COMMENT_POST_ROUTE: _comment("c1")},
        calls,
    )
    with pytest.raises(JiraAPIError, match="refusing cross-project access"):
        client.post_issue_comment("REC-42", "body")
    # The write must never be issued after the scope guard fails.
    assert [_route_key(req) for req in calls] == [ISSUE_ROUTE]


def test_post_issue_comment_blank_ref_rejected() -> None:
    client = _client()
    for bad in ("", "   ", None):
        with pytest.raises(JiraNotFoundError, match="issue id is required"):
            client.post_issue_comment(bad, "body")


def test_post_issue_comment_empty_response_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # `allow_empty=False` is deliberate on the comment POST: an empty 200/201
    # must never be fabricated into a comment dict.
    calls: list[Any] = []
    client = _routed_client(
        monkeypatch,
        {ISSUE_ROUTE: _issue_payload(), COMMENT_POST_ROUTE: None},
        calls,
    )
    with pytest.raises(JiraAPIError, match="empty response"):
        client.post_issue_comment("REC-42", "body")
    assert [_route_key(req) for req in calls] == [ISSUE_ROUTE, COMMENT_POST_ROUTE]


# ---------------------------------------------------------------------------
# add_labels
# ---------------------------------------------------------------------------


def test_add_labels_puts_atomic_update_body(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[Any] = []
    client = _routed_client(
        monkeypatch,
        {ISSUE_ROUTE: _issue_payload(), ISSUE_PUT_ROUTE: None},
        calls,
    )
    assert client.add_labels("REC-42", ["ai-pr"]) is None
    assert [_route_key(req) for req in calls] == [ISSUE_ROUTE, ISSUE_PUT_ROUTE]
    assert calls[1].get_method() == "PUT"
    assert calls[1].full_url == f"{BASE_URL}/rest/api/3/issue/REC-42"
    assert _body(calls[1]) == {"update": {"labels": [{"add": "ai-pr"}]}}


def test_add_labels_strips_and_dedupes_order_preserving(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[Any] = []
    client = _routed_client(
        monkeypatch,
        {ISSUE_ROUTE: _issue_payload(), ISSUE_PUT_ROUTE: None},
        calls,
    )
    client.add_labels("REC-42", [" b ", "a", "b", "a"])
    assert _body(calls[1]) == {"update": {"labels": [{"add": "b"}, {"add": "a"}]}}


def test_add_labels_empty_list_is_zero_io_noop(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_urlopen(req: Any) -> _FakeResponse:
        raise AssertionError("an empty label list must be a zero-I/O no-op")

    client = _patch_client(monkeypatch, fake_urlopen)
    assert client.add_labels("REC-42", []) is None


@pytest.mark.parametrize("bad_labels", ["ai-pr", 42, None, ("a",), {"a"}])
def test_add_labels_rejects_non_list_before_io(
    monkeypatch: pytest.MonkeyPatch,
    bad_labels: Any,
) -> None:
    # A bare string would iterate per-character into bogus label names.
    def fake_urlopen(req: Any) -> _FakeResponse:
        raise AssertionError("validation must fail closed before any network I/O")

    client = _patch_client(monkeypatch, fake_urlopen)
    with pytest.raises(JiraAPIError, match="requires a list"):
        client.add_labels("REC-42", bad_labels)


@pytest.mark.parametrize("bad_labels", [[42], [None], ["a", 7]])
def test_add_labels_rejects_non_string_items_before_io(
    monkeypatch: pytest.MonkeyPatch,
    bad_labels: list[Any],
) -> None:
    def fake_urlopen(req: Any) -> _FakeResponse:
        raise AssertionError("validation must fail closed before any network I/O")

    client = _patch_client(monkeypatch, fake_urlopen)
    with pytest.raises(JiraAPIError, match="must be strings"):
        client.add_labels("REC-42", bad_labels)


@pytest.mark.parametrize("bad_labels", [[""], ["  "], ["a", "   "]])
def test_add_labels_rejects_blank_items_before_io(
    monkeypatch: pytest.MonkeyPatch,
    bad_labels: list[str],
) -> None:
    def fake_urlopen(req: Any) -> _FakeResponse:
        raise AssertionError("validation must fail closed before any network I/O")

    client = _patch_client(monkeypatch, fake_urlopen)
    with pytest.raises(JiraAPIError, match="non-empty"):
        client.add_labels("REC-42", bad_labels)


def test_add_labels_rejects_control_characters_before_io(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_urlopen(req: Any) -> _FakeResponse:
        raise AssertionError("validation must fail closed before any network I/O")

    client = _patch_client(monkeypatch, fake_urlopen)
    with pytest.raises(JiraAPIError, match="control characters"):
        client.add_labels("REC-42", ["ready\r\n-for-work"])


def test_add_labels_verifies_scope_before_put(monkeypatch: pytest.MonkeyPatch) -> None:
    fields = {**_issue_payload()["fields"], "project": {"key": "OTHER"}}
    calls: list[Any] = []
    client = _routed_client(
        monkeypatch,
        {ISSUE_ROUTE: _issue_payload(fields=fields), ISSUE_PUT_ROUTE: _FakeResponse(None)},
        calls,
    )
    with pytest.raises(JiraAPIError, match="refusing cross-project access"):
        client.add_labels("REC-42", ["ai-pr"])
    # The write must never be issued after the scope guard fails.
    assert [_route_key(req) for req in calls] == [ISSUE_ROUTE]


def test_add_labels_http_404_surfaces_as_tracker_not_found(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_urlopen(req: Any) -> Any:
        if _route_key(req) == ISSUE_PUT_ROUTE:
            raise _http_error(req, 404, b"gone")
        return _FakeResponse(_issue_payload())

    client = _patch_client(monkeypatch, fake_urlopen)
    with pytest.raises(JiraNotFoundError, match="not found") as excinfo:
        client.add_labels("REC-42", ["ai-pr"])
    assert excinfo.value.status_code == 404
    assert isinstance(excinfo.value, TrackerNotFoundError)


def test_add_labels_http_400_surfaces_as_plain_api_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Jira's no-spaces label rule is NOT special-cased client-side: the
    # server's HTTP 400 surfaces as plain JiraAPIError (Architecture Doc §3).
    def fake_urlopen(req: Any) -> Any:
        if _route_key(req) == ISSUE_PUT_ROUTE:
            raise _http_error(req, 400, b"Label 'has space' is invalid")
        return _FakeResponse(_issue_payload())

    client = _patch_client(monkeypatch, fake_urlopen)
    with pytest.raises(JiraAPIError, match="HTTP 400") as excinfo:
        client.add_labels("REC-42", ["has space"])
    assert not isinstance(excinfo.value, JiraNotFoundError)


# ---------------------------------------------------------------------------
# remove_label
# ---------------------------------------------------------------------------


def test_remove_label_puts_remove_operation(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[Any] = []
    client = _routed_client(
        monkeypatch,
        {ISSUE_ROUTE: _issue_payload(), ISSUE_PUT_ROUTE: None},
        calls,
    )
    assert client.remove_label("REC-42", "ai-pr") is None
    assert [_route_key(req) for req in calls] == [ISSUE_ROUTE, ISSUE_PUT_ROUTE]
    assert calls[1].get_method() == "PUT"
    assert _body(calls[1]) == {"update": {"labels": [{"remove": "ai-pr"}]}}


def test_remove_label_strips_label(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[Any] = []
    client = _routed_client(
        monkeypatch,
        {ISSUE_ROUTE: _issue_payload(), ISSUE_PUT_ROUTE: None},
        calls,
    )
    client.remove_label("REC-42", "  ai-pr  ")
    assert _body(calls[1]) == {"update": {"labels": [{"remove": "ai-pr"}]}}


@pytest.mark.parametrize("bad_label", ["", "   ", None, 42, []])
def test_remove_label_rejects_blank_or_non_string_before_io(
    monkeypatch: pytest.MonkeyPatch,
    bad_label: Any,
) -> None:
    def fake_urlopen(req: Any) -> _FakeResponse:
        raise AssertionError("validation must fail closed before any network I/O")

    client = _patch_client(monkeypatch, fake_urlopen)
    with pytest.raises(JiraAPIError, match="non-empty label name"):
        client.remove_label("REC-42", bad_label)


def test_remove_label_rejects_control_characters_before_io(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_urlopen(req: Any) -> _FakeResponse:
        raise AssertionError("validation must fail closed before any network I/O")

    client = _patch_client(monkeypatch, fake_urlopen)
    with pytest.raises(JiraAPIError, match="control characters"):
        client.remove_label("REC-42", "ai\r\n-pr")


def test_remove_label_verifies_scope_before_put(monkeypatch: pytest.MonkeyPatch) -> None:
    fields = {**_issue_payload()["fields"], "project": {"key": "OTHER"}}
    calls: list[Any] = []
    client = _routed_client(
        monkeypatch,
        {ISSUE_ROUTE: _issue_payload(fields=fields), ISSUE_PUT_ROUTE: _FakeResponse(None)},
        calls,
    )
    with pytest.raises(JiraAPIError, match="refusing cross-project access"):
        client.remove_label("REC-42", "ai-pr")
    # The write must never be issued after the scope guard fails.
    assert [_route_key(req) for req in calls] == [ISSUE_ROUTE]


def test_remove_label_http_404_surfaces_as_tracker_not_found(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_urlopen(req: Any) -> Any:
        if _route_key(req) == ISSUE_PUT_ROUTE:
            raise _http_error(req, 404, b"gone")
        return _FakeResponse(_issue_payload())

    client = _patch_client(monkeypatch, fake_urlopen)
    with pytest.raises(JiraNotFoundError, match="not found") as excinfo:
        client.remove_label("REC-42", "ai-pr")
    assert excinfo.value.status_code == 404
    assert isinstance(excinfo.value, TrackerNotFoundError)


# ---------------------------------------------------------------------------
# set_workflow_state
# ---------------------------------------------------------------------------


def test_set_workflow_state_gets_then_posts_transition(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # `_issue_payload()` defaults to status "In Progress"; the target here is
    # a different state, so both /transitions requests must be issued.
    calls: list[Any] = []
    client = _routed_client(
        monkeypatch,
        {
            ISSUE_ROUTE: _issue_payload(),
            TRANSITIONS_ROUTE: _transitions_payload(),
            TRANSITION_POST_ROUTE: None,
        },
        calls,
    )
    assert client.set_workflow_state("REC-42", "In Review") is None
    assert [_route_key(req) for req in calls] == [
        ISSUE_ROUTE,
        TRANSITIONS_ROUTE,
        TRANSITION_POST_ROUTE,
    ]
    assert calls[2].get_method() == "POST"
    assert calls[2].full_url == f"{BASE_URL}/rest/api/3/issue/REC-42/transitions"
    assert _body(calls[2]) == {"transition": {"id": "31"}}


def test_set_workflow_state_blank_state_name_is_zero_io_noop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_urlopen(req: Any) -> _FakeResponse:
        raise AssertionError("a blank state name must be a zero-I/O no-op")

    client = _patch_client(monkeypatch, fake_urlopen)
    for bad in ("", "   ", None):
        assert client.set_workflow_state("REC-42", bad) is None


def test_set_workflow_state_idempotent_noop_without_transitions_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The issue already sits in the target state (case-insensitive): the
    # short-circuit must happen after get_issue WITHOUT calling /transitions
    # (Jira workflows often omit self-transitions).
    calls: list[Any] = []
    client = _routed_client(
        monkeypatch,
        {
            ISSUE_ROUTE: _issue_payload(),
            TRANSITIONS_ROUTE: _transitions_payload(),
            TRANSITION_POST_ROUTE: _FakeResponse(None),
        },
        calls,
    )
    assert client.set_workflow_state("REC-42", "in progress") is None
    assert [_route_key(req) for req in calls] == [ISSUE_ROUTE]


def test_set_workflow_state_matches_to_name_case_insensitively_with_whitespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[Any] = []
    client = _routed_client(
        monkeypatch,
        {
            ISSUE_ROUTE: _issue_payload(),
            TRANSITIONS_ROUTE: _transitions_payload(),
            TRANSITION_POST_ROUTE: None,
        },
        calls,
    )
    client.set_workflow_state("REC-42", "  in review  ")
    assert _body(calls[2]) == {"transition": {"id": "31"}}


def test_set_workflow_state_to_name_takes_precedence_over_display_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Two-pass matching: pass 1 scans ALL `to.name`s before pass 2 ever
    # looks at transition `name`s — so `to.name` wins regardless of list
    # order (here the display-name match appears FIRST in the list).
    transitions = {
        "transitions": [
            {"id": "11", "name": "In Review", "to": {"name": "Done"}},
            {"id": "22", "name": "Start review", "to": {"name": "In Review"}},
        ]
    }
    calls: list[Any] = []
    client = _routed_client(
        monkeypatch,
        {
            ISSUE_ROUTE: _issue_payload(),
            TRANSITIONS_ROUTE: transitions,
            TRANSITION_POST_ROUTE: None,
        },
        calls,
    )
    client.set_workflow_state("REC-42", "In Review")
    assert _body(calls[2]) == {"transition": {"id": "22"}}


def test_set_workflow_state_falls_back_to_transition_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Some Jira workflows expose transitions whose `name` is the state the
    # caller wants but whose `to.name` differs (or is absent); with NO
    # to.name matching anywhere, the transition name resolves.
    transitions = {
        "transitions": [
            {"id": "31", "name": "In Review", "to": {"name": "Review Bucket"}},
        ]
    }
    calls: list[Any] = []
    client = _routed_client(
        monkeypatch,
        {
            ISSUE_ROUTE: _issue_payload(),
            TRANSITIONS_ROUTE: transitions,
            TRANSITION_POST_ROUTE: None,
        },
        calls,
    )
    client.set_workflow_state("REC-42", "In Review")
    assert _body(calls[2]) == {"transition": {"id": "31"}}


def test_set_workflow_state_unmatched_target_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # "Done" IS available but the caller asks for "Blocked"; the error must
    # list the available transition/target names and never issue the POST.
    calls: list[Any] = []
    client = _routed_client(
        monkeypatch,
        {
            ISSUE_ROUTE: _issue_payload(),
            TRANSITIONS_ROUTE: _transitions_payload(),
            TRANSITION_POST_ROUTE: _FakeResponse(None),
        },
        calls,
    )
    with pytest.raises(JiraAPIError, match="no transition to workflow state") as excinfo:
        client.set_workflow_state("REC-42", "Blocked")
    message = str(excinfo.value)
    assert "name='Go to review'" in message
    assert "to.name='In Review'" in message
    assert [_route_key(req) for req in calls] == [ISSUE_ROUTE, TRANSITIONS_ROUTE]


@pytest.mark.parametrize("bad_id", [None, "", "   ", 31])
def test_set_workflow_state_blank_or_non_string_transition_id_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
    bad_id: Any,
) -> None:
    transitions = {
        "transitions": [{"id": bad_id, "name": "Go to review", "to": {"name": "In Review"}}]
    }
    client = _routed_client(
        monkeypatch,
        {ISSUE_ROUTE: _issue_payload(), TRANSITIONS_ROUTE: transitions},
        [],
    )
    with pytest.raises(JiraAPIError, match="no usable id"):
        client.set_workflow_state("REC-42", "In Review")


def test_set_workflow_state_rejects_non_list_transitions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _routed_client(
        monkeypatch,
        {ISSUE_ROUTE: _issue_payload(), TRANSITIONS_ROUTE: {"transitions": "bad"}},
        [],
    )
    with pytest.raises(JiraAPIError, match="transitions list"):
        client.set_workflow_state("REC-42", "In Review")


def test_set_workflow_state_rejects_non_object_transition_entries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _routed_client(
        monkeypatch,
        {ISSUE_ROUTE: _issue_payload(), TRANSITIONS_ROUTE: {"transitions": ["nope"]}},
        [],
    )
    with pytest.raises(JiraAPIError, match="non-object entry"):
        client.set_workflow_state("REC-42", "In Review")


def test_set_workflow_state_transitions_get_404_surfaces_as_tracker_not_found(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_urlopen(req: Any) -> Any:
        if _route_key(req) == TRANSITIONS_ROUTE:
            raise _http_error(req, 404, b"gone")
        return _FakeResponse(_issue_payload())

    client = _patch_client(monkeypatch, fake_urlopen)
    with pytest.raises(JiraNotFoundError, match="not found") as excinfo:
        client.set_workflow_state("REC-42", "In Review")
    assert excinfo.value.status_code == 404
    assert isinstance(excinfo.value, TrackerNotFoundError)


def test_set_workflow_state_transition_post_404_surfaces_as_tracker_not_found(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_urlopen(req: Any) -> Any:
        if _route_key(req) == TRANSITION_POST_ROUTE:
            raise _http_error(req, 404, b"gone")
        if _route_key(req) == TRANSITIONS_ROUTE:
            return _FakeResponse(_transitions_payload())
        return _FakeResponse(_issue_payload())

    client = _patch_client(monkeypatch, fake_urlopen)
    with pytest.raises(JiraNotFoundError, match="not found") as excinfo:
        client.set_workflow_state("REC-42", "In Review")
    assert excinfo.value.status_code == 404


def test_set_workflow_state_verifies_scope_before_transitions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fields = {**_issue_payload()["fields"], "project": {"key": "OTHER"}}
    calls: list[Any] = []
    client = _routed_client(
        monkeypatch,
        {
            ISSUE_ROUTE: _issue_payload(fields=fields),
            TRANSITIONS_ROUTE: _transitions_payload(),
        },
        calls,
    )
    with pytest.raises(JiraAPIError, match="refusing cross-project access"):
        client.set_workflow_state("REC-42", "In Review")
    # No transition request may be issued after the scope guard fails.
    assert [_route_key(req) for req in calls] == [ISSUE_ROUTE]


def test_set_workflow_state_blank_ref_rejected() -> None:
    client = _client()
    for bad in ("", "   ", None):
        with pytest.raises(JiraNotFoundError, match="issue id is required"):
            client.set_workflow_state(bad, "In Review")
