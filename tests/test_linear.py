"""Tests for `UrllibLinearClient` cursor pagination, auth hardening, and fail-closed errors."""

from __future__ import annotations

import http.client
import io
import itertools
import json
import urllib.error
import urllib.request
from collections.abc import Callable
from typing import Any

import pytest

from recursion_foundry_ci._http import _SameOriginRedirectHandler
from recursion_foundry_ci.linear import (
    LinearAPIError,
    LinearNotFoundError,
    UrllibLinearClient,
)
from recursion_foundry_ci.tracker import (
    IssueTrackerClient,
    TrackerAPIError,
    TrackerNotFoundError,
)

ISSUE_UUID = "a1b2c3d4-e5f6-4789-a012-3456789abcde"
TEAM_LABEL_ID = "9f8e7d6c-1111-4222-8333-444455556666"
WORKSPACE_LABEL_ID = "0a1b2c3d-eeee-4fff-8aaa-bbbbccccdddd"
STATE_ID = "1a2b3c4d-5555-4666-8777-888899990000"
DONE_STATE_ID = "2b2b2b2b-5555-4666-8777-888899990000"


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


def _op_name(payload: dict[str, Any]) -> str:
    """Extract the named GraphQL operation (e.g. 'IssueById') from a request."""
    query = str(payload.get("query") or "")
    return query.split("(")[0].strip().split()[-1]


def _patch_client(
    monkeypatch: pytest.MonkeyPatch,
    fake_urlopen: Callable[[Any], _FakeResponse],
    *,
    api_key: str = "lin_api_test-key",
    team_key: str = "REC",
) -> UrllibLinearClient:
    client = UrllibLinearClient(api_key=api_key, team_key=team_key)
    monkeypatch.setattr(client, "_open", lambda req: fake_urlopen(req))
    return client


def _routed_client(
    monkeypatch: pytest.MonkeyPatch,
    routes: dict[str, Any],
    calls: list[tuple[Any, dict[str, Any]]],
    *,
    api_key: str = "lin_api_test-key",
    team_key: str = "REC",
) -> UrllibLinearClient:
    """Build a client whose `_open` seam dispatches by operation name.

    `routes` maps an operation name (`IssueById`, `IssueUpdate`, ...) to a
    canned decoded response body, or to a callable receiving the request
    payload for per-page routing. Every request is appended to `calls` as a
    `(request, payload)` pair for header/variable assertions.
    """

    def fake_urlopen(req: Any) -> _FakeResponse:
        payload = json.loads(req.data.decode("utf-8"))
        calls.append((req, payload))
        name = _op_name(payload)
        if name not in routes:
            raise AssertionError(f"Unexpected GraphQL operation: {name}")
        response = routes[name]
        if callable(response):
            response = response(payload)
        return _FakeResponse(response)

    return _patch_client(monkeypatch, fake_urlopen, api_key=api_key, team_key=team_key)


def _issue_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": ISSUE_UUID,
        "identifier": "REC-42",
        "title": "Issue 42",
        "description": "Body of issue 42",
        "url": "https://linear.example/REC-42",
        "team": {"key": "REC"},
        "state": {"name": "In Progress", "type": "started"},
        "labels": {"nodes": [{"name": "Ready for work"}]},
    }
    payload.update(overrides)
    return payload


def _ok_issue(payload: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"data": {"issue": _issue_payload() if payload is None else payload}}


def _conn(
    nodes: list[dict[str, Any]], *, has_next: bool = False, cursor: str | None = None
) -> dict[str, Any]:
    return {"nodes": nodes, "pageInfo": {"hasNextPage": has_next, "endCursor": cursor}}


def _labels_response() -> dict[str, Any]:
    return {
        "data": {
            "issueLabels": _conn(
                [
                    {"id": TEAM_LABEL_ID, "name": "ai-pr", "team": {"key": "REC"}},
                    {"id": WORKSPACE_LABEL_ID, "name": "epic", "team": None},
                ]
            )
        }
    }


def _states_response() -> dict[str, Any]:
    return {
        "data": {
            "workflowStates": _conn(
                [
                    {"id": STATE_ID, "name": "In Progress"},
                    {"id": DONE_STATE_ID, "name": "Done"},
                ]
            )
        }
    }


def _http_error(req: Any, code: int, body: bytes = b"boom") -> urllib.error.HTTPError:
    return urllib.error.HTTPError(req.full_url, code, "Error", {}, io.BytesIO(body))


# ---------------------------------------------------------------------------
# Protocol conformance, error hierarchy, construction hardening
# ---------------------------------------------------------------------------


def test_client_satisfies_runtime_checkable_protocol() -> None:
    client = UrllibLinearClient(api_key="lin_api_test-key", team_key="REC")
    assert isinstance(client, IssueTrackerClient)


def test_linear_error_hierarchy_shares_tracker_base() -> None:
    assert issubclass(LinearAPIError, TrackerAPIError)
    assert issubclass(LinearNotFoundError, TrackerNotFoundError)
    assert issubclass(LinearNotFoundError, LinearAPIError)
    err = LinearAPIError(
        "boom", status_code=502, url="https://x", body="b", errors=[{"message": "m"}]
    )
    assert (err.status_code, err.url, err.body) == (502, "https://x", "b")
    assert err.errors == [{"message": "m"}]
    assert LinearNotFoundError("gone").status_code == 404


def test_empty_token_rejected() -> None:
    with pytest.raises(LinearAPIError, match="API key is required"):
        UrllibLinearClient(api_key="   ", team_key="REC")


def test_empty_team_key_rejected_fail_closed() -> None:
    # A client without a team key cannot scope ready-issue listings or resolve
    # workflow states; refuse at construction instead of degrading silently.
    with pytest.raises(LinearAPIError, match="team_key is required"):
        UrllibLinearClient(api_key="lin_api_test-key", team_key="")


def test_http_api_url_rejected_fail_closed() -> None:
    # The API key must never be sent over plaintext transport.
    with pytest.raises(LinearAPIError, match="https://"):
        UrllibLinearClient(
            api_key="lin_api_test-key", team_key="REC", api_url="http://api.linear.example"
        )


@pytest.mark.parametrize("bad_key", [None, 123, ["lin_api_x"]])
def test_non_string_api_key_rejected_fail_closed(bad_key: Any) -> None:
    with pytest.raises(LinearAPIError, match="API key is required"):
        UrllibLinearClient(api_key=bad_key, team_key="REC")


def test_api_key_with_control_characters_rejected_fail_closed() -> None:
    # A CR/LF inside the Authorization header is a header-injection vector.
    with pytest.raises(LinearAPIError, match="control characters"):
        UrllibLinearClient(api_key="lin_api_a\r\nX-Injected: yes", team_key="REC")


def test_non_string_team_key_rejected_fail_closed() -> None:
    with pytest.raises(LinearAPIError, match="team_key is required"):
        UrllibLinearClient(api_key="lin_api_test-key", team_key=None)


@pytest.mark.parametrize(
    "bad_url", ["https://", "http://api.linear.example", None, "https://host\r\n"]
)
def test_invalid_api_url_rejected_fail_closed(bad_url: Any) -> None:
    # Hostless https:// URLs and control characters would fail later with
    # uncaught ValueError/InvalidURL inside urllib; reject in-hierarchy.
    with pytest.raises(LinearAPIError, match="https://"):
        UrllibLinearClient(api_key="lin_api_test-key", team_key="REC", api_url=bad_url)


def test_user_agent_with_control_characters_rejected_fail_closed() -> None:
    with pytest.raises(LinearAPIError, match="user agent"):
        UrllibLinearClient(
            api_key="lin_api_test-key", team_key="REC", user_agent="rf\r\nInjected: 1"
        )


# ---------------------------------------------------------------------------
# Auth header formatting and from_env
# ---------------------------------------------------------------------------


def test_personal_api_key_header_has_no_bearer_prefix(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[Any, dict[str, Any]]] = []
    client = _routed_client(monkeypatch, {"IssueById": _ok_issue()}, calls)
    client.get_issue("REC-42")
    # Personal/app API keys authenticate with the bare key, no Bearer prefix.
    assert calls[0][0].headers.get("Authorization") == "lin_api_test-key"


def test_oauth_token_header_gets_bearer_prefix(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[Any, dict[str, Any]]] = []
    client = _routed_client(
        monkeypatch, {"IssueById": _ok_issue()}, calls, api_key="oauth-token-xyz"
    )
    client.get_issue("REC-42")
    assert calls[0][0].headers.get("Authorization") == "Bearer oauth-token-xyz"


def test_prefixed_bearer_token_not_double_prefixed(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[Any, dict[str, Any]]] = []
    client = _routed_client(
        monkeypatch, {"IssueById": _ok_issue()}, calls, api_key="Bearer oauth-token-xyz"
    )
    client.get_issue("REC-42")
    assert calls[0][0].headers.get("Authorization") == "Bearer oauth-token-xyz"


def test_from_env_reads_token_and_env_url_overrides_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[Any, dict[str, Any]]] = []

    def fake_urlopen(req: Any) -> _FakeResponse:
        calls.append((req, json.loads(req.data.decode("utf-8"))))
        return _FakeResponse(_ok_issue())

    monkeypatch.setenv("LINEAR_API_KEY", "lin_api_env-key")
    monkeypatch.setenv("LINEAR_API_URL", "https://linear-env.example/graphql")
    client = UrllibLinearClient.from_env(
        team_key="REC", api_url="https://linear-config.example/graphql"
    )
    monkeypatch.setattr(client, "_open", lambda req: fake_urlopen(req))
    client.get_issue("REC-42")
    # `LINEAR_API_URL` (explicit env override) wins over the config api_url,
    # matching the GitHub client's `GITHUB_API_URL` override behavior.
    assert calls[0][0].full_url == "https://linear-env.example/graphql"
    assert calls[0][0].headers.get("Authorization") == "lin_api_env-key"


def test_from_env_falls_back_to_config_api_url(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[Any, dict[str, Any]]] = []

    def fake_urlopen(req: Any) -> _FakeResponse:
        calls.append((req, json.loads(req.data.decode("utf-8"))))
        return _FakeResponse(_ok_issue())

    monkeypatch.setenv("LINEAR_API_KEY", "lin_api_env-key")
    monkeypatch.delenv("LINEAR_API_URL", raising=False)
    client = UrllibLinearClient.from_env(
        team_key="REC", api_url="https://linear-config.example/graphql"
    )
    monkeypatch.setattr(client, "_open", lambda req: fake_urlopen(req))
    client.get_issue("REC-42")
    assert calls[0][0].full_url == "https://linear-config.example/graphql"


def test_opener_strips_authorization_on_cross_origin_redirect() -> None:
    client = UrllibLinearClient(api_key="lin_api_test-key", team_key="REC")
    handler = next(h for h in client._opener.handlers if isinstance(h, _SameOriginRedirectHandler))
    original = urllib.request.Request(
        "https://api.linear.example/graphql",
        headers={"Authorization": "lin_api_test-key"},
    )
    cross = handler.redirect_request(
        original, None, 301, "Moved", {}, "https://evil.example/graphql"
    )
    assert cross is not None
    assert "Authorization" not in cross.headers
    same = handler.redirect_request(
        original, None, 301, "Moved", {}, "https://api.linear.example/graphql"
    )
    assert same is not None
    assert same.headers.get("Authorization") == "lin_api_test-key"
    # Same host but https->http is a plaintext downgrade: the credential must
    # still be stripped.
    downgrade = handler.redirect_request(
        original, None, 302, "Found", {}, "http://api.linear.example/graphql"
    )
    assert downgrade is not None
    assert "Authorization" not in downgrade.headers


# ---------------------------------------------------------------------------
# Transport and GraphQL failure modes (fail-closed)
# ---------------------------------------------------------------------------


def test_http_errors_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_urlopen(req: Any) -> _FakeResponse:
        raise _http_error(req, 503, b"down")

    client = _patch_client(monkeypatch, fake_urlopen)
    with pytest.raises(LinearAPIError, match="HTTP 503"):
        client.get_issue("REC-42")


def test_http_404_surfaces_as_tracker_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_urlopen(req: Any) -> _FakeResponse:
        raise _http_error(req, 404, b'{"message":"not found"}')

    client = _patch_client(monkeypatch, fake_urlopen)
    with pytest.raises(LinearNotFoundError, match="HTTP 404") as excinfo:
        client.get_issue("REC-42")
    assert excinfo.value.status_code == 404
    assert isinstance(excinfo.value, TrackerNotFoundError)


def test_graphql_entity_not_found_error_surfaces_as_tracker_not_found(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    errors = [
        {
            "message": "Entity not found",
            "extensions": {"type": "EntityNotFoundError"},
        }
    ]

    def fake_urlopen(req: Any) -> _FakeResponse:
        return _FakeResponse({"data": {"issue": None}, "errors": errors})

    client = _patch_client(monkeypatch, fake_urlopen)
    with pytest.raises(LinearNotFoundError, match="not found") as excinfo:
        client.get_issue("REC-42")
    assert excinfo.value.status_code == 404
    assert isinstance(excinfo.value, LinearAPIError)
    # Scoped translation (inside get_issue) preserves the raw GraphQL errors
    # and URL context for diagnostics.
    assert excinfo.value.errors == errors
    assert excinfo.value.url == "https://api.linear.app/graphql"


def test_graphql_errors_raise_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    errors = [{"message": "rate limit exceeded"}]

    def fake_urlopen(req: Any) -> _FakeResponse:
        return _FakeResponse({"data": None, "errors": errors})

    client = _patch_client(monkeypatch, fake_urlopen)
    with pytest.raises(LinearAPIError, match="GraphQL error") as excinfo:
        client.get_issue("REC-42")
    assert not isinstance(excinfo.value, LinearNotFoundError)
    assert excinfo.value.errors == errors


def test_invalid_json_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_urlopen(req: Any) -> _FakeResponse:
        return _FakeResponse(None, raw=b"{not-json")

    client = _patch_client(monkeypatch, fake_urlopen)
    with pytest.raises(LinearAPIError, match="invalid JSON"):
        client.get_issue("REC-42")


def test_empty_response_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_urlopen(req: Any) -> _FakeResponse:
        return _FakeResponse(None)

    client = _patch_client(monkeypatch, fake_urlopen)
    with pytest.raises(LinearAPIError, match="empty response"):
        client.get_issue("REC-42")


def test_non_object_json_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_urlopen(req: Any) -> _FakeResponse:
        return _FakeResponse([1, 2])

    client = _patch_client(monkeypatch, fake_urlopen)
    with pytest.raises(LinearAPIError, match="non-object JSON payload"):
        client.get_issue("REC-42")


def test_missing_data_object_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_urlopen(req: Any) -> _FakeResponse:
        return _FakeResponse({"errors": []})

    client = _patch_client(monkeypatch, fake_urlopen)
    with pytest.raises(LinearAPIError, match="no GraphQL data object"):
        client.get_issue("REC-42")


def test_network_error_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_urlopen(req: Any) -> _FakeResponse:
        raise urllib.error.URLError("connection refused")

    client = _patch_client(monkeypatch, fake_urlopen)
    with pytest.raises(LinearAPIError, match="network error"):
        client.get_issue("REC-42")


def test_timeout_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_urlopen(req: Any) -> _FakeResponse:
        raise TimeoutError("timed out")

    client = _patch_client(monkeypatch, fake_urlopen)
    with pytest.raises(LinearAPIError, match="timed out"):
        client.get_issue("REC-42")


def test_http_400_with_entity_not_found_body_surfaces_as_not_found(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_urlopen(req: Any) -> _FakeResponse:
        # Linear's endpoint can put GraphQL errors inside an HTTP 400 body;
        # a missing entity there must still surface as not-found.
        raise _http_error(req, 400, b'{"errors": [{"message": "Entity not found: Issue"}]}')

    client = _patch_client(monkeypatch, fake_urlopen)
    with pytest.raises(LinearNotFoundError) as excinfo:
        client.get_issue("REC-42")
    assert excinfo.value.status_code == 404


def test_http_400_with_generic_graphql_errors_attaches_errors_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_urlopen(req: Any) -> _FakeResponse:
        raise _http_error(req, 400, b'{"errors": [{"message": "validation failed"}]}')

    client = _patch_client(monkeypatch, fake_urlopen)
    with pytest.raises(LinearAPIError, match="HTTP 400") as excinfo:
        client.get_issue("REC-42")
    assert not isinstance(excinfo.value, LinearNotFoundError)
    assert excinfo.value.errors == [{"message": "validation failed"}]
    assert excinfo.value.status_code == 400


def test_connection_dropped_mid_read_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_urlopen(req: Any) -> _FakeResponse:
        # http.client protocol failures (RemoteDisconnected, IncompleteRead,
        # BadStatusLine) are neither URLError nor TimeoutError.
        raise http.client.IncompleteRead(b"partial")

    client = _patch_client(monkeypatch, fake_urlopen)
    with pytest.raises(LinearAPIError, match="connection error"):
        client.get_issue("REC-42")


# ---------------------------------------------------------------------------
# get_issue normalization
# ---------------------------------------------------------------------------


def test_get_issue_normalizes_linear_payload(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[Any, dict[str, Any]]] = []
    client = _routed_client(monkeypatch, {"IssueById": _ok_issue()}, calls)
    issue = client.get_issue("REC-42")
    assert issue.id == ISSUE_UUID
    assert issue.identifier == "REC-42"
    assert issue.title == "Issue 42"
    assert issue.description == "Body of issue 42"
    assert issue.url == "https://linear.example/REC-42"
    assert issue.is_open is True
    assert issue.state_name == "In Progress"
    assert issue.state_type == "started"
    assert issue.labels == ("Ready for work",)
    payload = calls[0][1]
    assert "query IssueById" in payload["query"]
    assert payload["variables"] == {"id": "REC-42"}


@pytest.mark.parametrize("state_type", ["backlog", "unstarted", "started"])
def test_get_issue_non_terminal_state_types_are_open(
    monkeypatch: pytest.MonkeyPatch, state_type: str
) -> None:
    payload = _issue_payload(state={"name": state_type.title(), "type": state_type})
    client = _patch_client(monkeypatch, lambda req: _FakeResponse(_ok_issue(payload)))
    assert client.get_issue("REC-42").is_open is True


@pytest.mark.parametrize("state_type", ["shelved", "triage", {"x": 1}, 7, True])
def test_get_issue_unrecognized_state_types_fail_closed(
    monkeypatch: pytest.MonkeyPatch, state_type: Any
) -> None:
    # `is_open` is an ALLOWLIST: a future/unknown state type (or a non-string
    # hostile payload) must not reopen an issue.
    payload = _issue_payload(state={"name": "?", "type": state_type})
    client = _patch_client(monkeypatch, lambda req: _FakeResponse(_ok_issue(payload)))
    assert client.get_issue("REC-42").is_open is False


def test_get_issue_rejects_cross_team_issue_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # `issue(id:)` is workspace-global; without a team check a wrong-team
    # identifier (or foreign UUID) could be read and mutated cross-team.
    payload = _issue_payload(identifier="OTHER-7", team={"key": "OTHER"})
    client = _patch_client(monkeypatch, lambda req: _FakeResponse(_ok_issue(payload)))
    with pytest.raises(LinearAPIError, match="refusing cross-team access"):
        client.get_issue("OTHER-7")


@pytest.mark.parametrize("state_type", ["completed", "canceled", "duplicate"])
def test_get_issue_terminal_state_types_are_closed(
    monkeypatch: pytest.MonkeyPatch, state_type: str
) -> None:
    payload = _issue_payload(state={"name": state_type.title(), "type": state_type})
    client = _patch_client(monkeypatch, lambda req: _FakeResponse(_ok_issue(payload)))
    assert client.get_issue("REC-42").is_open is False


def test_get_issue_nulls_degrade_to_empty_strings_not_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = _issue_payload(
        id=None,
        identifier=None,
        title=None,
        description=None,
        url=None,
        state=None,
        labels=None,
    )
    client = _patch_client(monkeypatch, lambda req: _FakeResponse(_ok_issue(payload)))
    issue = client.get_issue("REC-42")
    assert issue.id == ""
    assert issue.identifier == ""
    assert issue.title == ""
    assert issue.description == ""
    assert issue.url == ""
    assert issue.state_name == ""
    assert issue.state_type == ""
    # An unparseable/absent state must not reopen an issue (fail-closed).
    assert issue.is_open is False
    assert issue.labels == ()


def test_get_issue_malformed_labels_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = _issue_payload(labels={"nodes": "nope"})
    client = _patch_client(monkeypatch, lambda req: _FakeResponse(_ok_issue(payload)))
    with pytest.raises(LinearAPIError, match="must be a list"):
        client.get_issue("REC-42")


def test_get_issue_null_issue_raises_tracker_not_found(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # `issue: null` without GraphQL errors is Linear's silent not-found.
    client = _patch_client(monkeypatch, lambda req: _FakeResponse({"data": {"issue": None}}))
    with pytest.raises(LinearNotFoundError, match="not found") as excinfo:
        client.get_issue("REC-42")
    assert excinfo.value.status_code == 404


def test_get_issue_rejects_blank_identifiers() -> None:
    client = UrllibLinearClient(api_key="lin_api_test-key", team_key="REC")
    for bad in ("", "   ", None, 42, []):
        with pytest.raises(LinearNotFoundError, match="issue id is required"):
            client.get_issue(bad)


def test_identifier_uuid_cache_serves_mutations_without_refetch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[Any, dict[str, Any]]] = []
    routes = {
        "IssueById": _ok_issue(),
        "IssueLabels": _labels_response(),
        "IssueUpdate": {"data": {"issueUpdate": {"success": True}}},
    }
    client = _routed_client(monkeypatch, routes, calls)
    client.get_issue("REC-42")
    client.add_labels("REC-42", ["ai-pr"])
    # The second reference of "REC-42" is served from the identifier cache:
    # only ONE IssueById round-trip is ever issued per identifier.
    assert len([1 for _, p in calls if _op_name(p) == "IssueById"]) == 1


def test_uuid_reference_is_team_verified_before_first_mutation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[Any, dict[str, Any]]] = []
    routes = {
        "IssueById": _ok_issue(),
        "IssueLabels": _labels_response(),
        "IssueUpdate": {"data": {"issueUpdate": {"success": True}}},
    }
    client = _routed_client(monkeypatch, routes, calls)
    client.remove_label(ISSUE_UUID, "ai-pr")
    # A UUID takes NO unchecked fast path: the first use of any reference is
    # verified through get_issue (team scope) before mutating.
    assert [_op_name(p) for _, p in calls] == ["IssueLabels", "IssueById", "IssueUpdate"]
    calls.clear()
    client.remove_label(ISSUE_UUID, "epic")
    # The verified UUID and the label ids are both cached: only the mutation
    # round-trip remains.
    assert [_op_name(p) for _, p in calls] == ["IssueUpdate"]


# ---------------------------------------------------------------------------
# list_ready_issues
# ---------------------------------------------------------------------------


def test_list_ready_issues_sends_team_label_and_state_filters(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[Any, dict[str, Any]]] = []
    client = _routed_client(monkeypatch, {"ReadyIssues": {"data": {"issues": _conn([])}}}, calls)
    client.list_ready_issues("Ready for work")
    variables = calls[0][1]["variables"]
    assert variables["filter"]["team"] == {"key": {"eq": "REC"}}
    assert variables["filter"]["labels"] == {"some": {"name": {"eq": "Ready for work"}}}
    assert variables["filter"]["state"] == {"type": {"nin": ["completed", "canceled", "duplicate"]}}
    assert variables["after"] is None


def test_list_ready_issues_filters_and_drops_closed_nodes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    nodes = [
        _issue_payload(identifier="REC-42", state={"name": "In Progress", "type": "started"}),
        # A closed-state node that slipped past the server-side filter is
        # re-filtered client-side (defense-in-depth, fail-closed direction).
        _issue_payload(identifier="REC-43", state={"name": "Done", "type": "completed"}),
        # An unparseable state must not reopen an issue.
        _issue_payload(identifier="REC-44", state=None),
    ]
    client = _patch_client(
        monkeypatch, lambda req: _FakeResponse({"data": {"issues": _conn(nodes)}})
    )
    ready = client.list_ready_issues("Ready for work")
    assert [issue.identifier for issue in ready] == ["REC-42"]


def test_list_ready_issues_rejects_blank_label() -> None:
    client = UrllibLinearClient(api_key="lin_api_test-key", team_key="REC")
    for bad_label in ("", "   ", None):
        with pytest.raises(LinearAPIError, match="non-empty ready-label"):
            client.list_ready_issues(bad_label)


def test_list_ready_issues_rejects_negative_limit_and_zero_limit_skips_io(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_urlopen(req: Any) -> _FakeResponse:
        raise AssertionError("limit=0 must short-circuit without network I/O")

    client = _patch_client(monkeypatch, fake_urlopen)
    with pytest.raises(LinearAPIError, match="non-negative"):
        client.list_ready_issues("Ready for work", limit=-1)
    assert client.list_ready_issues("Ready for work", limit=0) == []


def test_list_ready_issues_paginates_with_cursors(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[Any, dict[str, Any]]] = []
    pages = {
        None: _conn([_issue_payload()], has_next=True, cursor="cur-2"),
        "cur-2": _conn([_issue_payload(identifier="REC-43")], has_next=False),
    }

    def ready(payload: dict[str, Any]) -> dict[str, Any]:
        return {"data": {"issues": pages[payload["variables"]["after"]]}}

    client = _routed_client(monkeypatch, {"ReadyIssues": ready}, calls)
    ready = client.list_ready_issues("Ready for work")
    assert [issue.identifier for issue in ready] == ["REC-42", "REC-43"]
    afters = [p["variables"]["after"] for _, p in calls]
    assert afters == [None, "cur-2"]


def test_list_ready_issues_respects_limit_across_pages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[Any, dict[str, Any]]] = []

    def ready(payload: dict[str, Any]) -> dict[str, Any]:
        if payload["variables"]["after"] is None:
            nodes = [_issue_payload(), _issue_payload(identifier="REC-43")]
            return {"data": {"issues": _conn(nodes, has_next=True, cursor="cur-2")}}
        nodes = [_issue_payload(identifier="REC-44"), _issue_payload(identifier="REC-45")]
        return {"data": {"issues": _conn(nodes)}}

    client = _routed_client(monkeypatch, {"ReadyIssues": ready}, calls)
    ready = client.list_ready_issues("Ready for work", limit=3)
    assert [issue.identifier for issue in ready] == ["REC-42", "REC-43", "REC-44"]
    # Two pages fetched (second truncated at the cap), not four requests.
    assert len(calls) == 2


def test_list_ready_issues_max_pages_cap_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[Any, dict[str, Any]]] = []
    counter = itertools.count(1)

    def ready(payload: dict[str, Any]) -> dict[str, Any]:
        # Fresh cursor every page: only the page cap can stop the traversal.
        return {
            "data": {
                "issues": _conn([_issue_payload()], has_next=True, cursor=f"cur-{next(counter)}")
            }
        }

    client = _routed_client(monkeypatch, {"ReadyIssues": ready}, calls)
    with pytest.raises(LinearAPIError, match="exceeded"):
        # limit=100 keeps max_items unreachable (1 node/page), so only the
        # page cap can stop the traversal.
        client.list_ready_issues("Ready for work", limit=100)
    assert len(calls) == UrllibLinearClient.MAX_PAGES


def test_list_ready_issues_repeated_cursor_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def ready(payload: dict[str, Any]) -> dict[str, Any]:
        return {"data": {"issues": _conn([_issue_payload()], has_next=True, cursor="same-cursor")}}

    client = _routed_client(monkeypatch, {"ReadyIssues": ready}, [])
    with pytest.raises(LinearAPIError, match="repeated endCursor"):
        client.list_ready_issues("Ready for work")


def test_list_ready_issues_missing_end_cursor_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def ready(payload: dict[str, Any]) -> dict[str, Any]:
        return {"data": {"issues": _conn([_issue_payload()], has_next=True, cursor=None)}}

    client = _routed_client(monkeypatch, {"ReadyIssues": ready}, [])
    with pytest.raises(LinearAPIError, match="no endCursor"):
        client.list_ready_issues("Ready for work")


def test_list_ready_issues_rejects_non_dict_connection_leaf(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A non-dict connection leaf must fail closed inside the error hierarchy,
    # never escape as a bare AttributeError from the pagination traversal.
    client = _patch_client(monkeypatch, lambda req: _FakeResponse({"data": {"issues": "bad"}}))
    with pytest.raises(LinearAPIError, match="Expected connection object"):
        client.list_ready_issues("Ready for work")


def test_list_issue_comments_rejects_non_dict_connection_leaf(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    routes = {
        "IssueById": _ok_issue(),
        "IssueComments": {"data": {"issue": {"comments": []}}},
    }
    client = _routed_client(monkeypatch, routes, [])
    with pytest.raises(LinearAPIError, match="Expected connection object"):
        client.list_issue_comments("REC-42")


# ---------------------------------------------------------------------------
# list_issue_comments
# ---------------------------------------------------------------------------


def test_list_issue_comments_normalizes_marker_contract(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    nodes = [
        {
            "id": "c1",
            "body": "marker: approved",
            "createdAt": "2026-11-28T00:00:00Z",
            "url": "https://linear.example/c1",
            "user": {
                "id": "u1",
                "name": "Jane Doe",
                "displayName": None,
                "email": "j@example.com",
            },
            "botActor": None,
        },
        {
            "id": "c4",
            "body": "no email",
            "createdAt": None,
            "url": None,
            "user": {"id": "u2", "name": "Name", "displayName": "Display"},
            "botActor": None,
        },
        {
            "id": "c2",
            "body": "from app",
            "createdAt": None,
            "url": None,
            "user": None,
            "botActor": {"id": "b1", "name": "ci-worker[app]"},
        },
        # botActor wins even when a user object is present.
        {
            "id": "c5",
            "body": "app via bot",
            "createdAt": None,
            "url": None,
            "user": {"id": "u3", "name": "Human", "displayName": "Human D"},
            "botActor": {"id": "b2", "name": "ci-worker[app]"},
        },
        # Mutable display names must never shadow the immutable identity: a
        # spoofed displayName cannot become the marker author identity.
        {
            "id": "c6",
            "body": "spoof attempt",
            "createdAt": None,
            "url": None,
            "user": {
                "id": "u9",
                "name": "Bob",
                "displayName": "ci-worker[bot]",
                "email": "real@example.com",
            },
            "botActor": None,
        },
        {"id": "c3", "body": None, "createdAt": None, "url": None, "user": None, "botActor": None},
        # A name alone is no identity.
        {"id": "c7", "body": "x", "user": {"name": "ci-worker", "displayName": "ci-worker"}},
    ]
    calls: list[tuple[Any, dict[str, Any]]] = []
    routes = {
        "IssueById": _ok_issue(),
        "IssueComments": {"data": {"issue": {"comments": _conn(nodes)}}},
    }
    client = _routed_client(monkeypatch, routes, calls)
    comments = client.list_issue_comments("REC-42")
    # markers.py reads exactly comment["user"]["login"], ["body"], ["created_at"].
    assert comments[0]["user"] == {"login": "j@example.com"}
    assert comments[0]["body"] == "marker: approved"
    assert comments[0]["created_at"] == "2026-11-28T00:00:00Z"
    assert comments[1]["user"] == {"login": "u2"}
    # A comment credited to a bot is matched by the bot's name.
    assert comments[2]["user"] == {"login": "ci-worker[app]"}
    assert comments[3]["user"] == {"login": "ci-worker[app]"}
    assert comments[4]["user"] == {"login": "real@example.com"}
    assert comments[5]["user"] == {"login": ""}
    assert comments[5]["body"] == ""
    assert comments[5]["created_at"] == ""
    assert comments[6]["user"] == {"login": ""}


def test_list_issue_comments_paginates_with_cursors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[Any, dict[str, Any]]] = []

    def comments(payload: dict[str, Any]) -> dict[str, Any]:
        node = {"id": payload["variables"]["after"] or "c1", "body": "hi"}
        if payload["variables"]["after"] is None:
            return {"data": {"issue": {"comments": _conn([node], has_next=True, cursor="c2")}}}
        return {"data": {"issue": {"comments": _conn([node])}}}

    routes = {"IssueById": _ok_issue(), "IssueComments": comments}
    client = _routed_client(monkeypatch, routes, calls)
    comments_list = client.list_issue_comments("REC-42")
    assert [comment["id"] for comment in comments_list] == ["c1", "c2"]
    afters = [p["variables"]["after"] for _, p in calls if _op_name(p) == "IssueComments"]
    assert afters == [None, "c2"]


def test_list_issue_comments_rejects_non_object_entries_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    routes = {
        "IssueById": _ok_issue(),
        "IssueComments": {"data": {"issue": {"comments": _conn(["not-a-dict"])}}},
    }
    client = _routed_client(monkeypatch, routes, [])
    with pytest.raises(LinearAPIError, match="non-object entry"):
        client.list_issue_comments("REC-42")


def test_list_issue_comments_on_deleted_cached_issue_raises_not_found(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[Any, dict[str, Any]]] = []
    routes = {
        "IssueById": _ok_issue(),
        "IssueComments": {"data": {"issue": None}},
    }
    client = _routed_client(monkeypatch, routes, calls)
    client.get_issue("REC-42")  # caches identifier -> UUID
    # The issue is deleted AFTER caching: `issue: null` without GraphQL
    # errors must surface as not-found, not a generic envelope error.
    with pytest.raises(LinearNotFoundError, match="not found"):
        client.list_issue_comments("REC-42")


# ---------------------------------------------------------------------------
# Mutations: comments, labels, workflow states
# ---------------------------------------------------------------------------


def test_post_issue_comment_resolves_uuid_and_normalizes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[Any, dict[str, Any]]] = []
    comment_payload: dict[str, Any] = {
        "id": "c1",
        "body": "hi",
        "createdAt": "2026-11-28T01:00:00Z",
        "url": "https://linear.example/c1",
        "user": None,
        "botActor": {"id": "b1", "name": "ci-worker"},
    }
    routes = {
        "IssueById": _ok_issue(),
        "CommentCreate": {"data": {"commentCreate": {"success": True, "comment": comment_payload}}},
    }
    client = _routed_client(monkeypatch, routes, calls)
    comment = client.post_issue_comment("REC-42", "hi")
    assert comment["user"] == {"login": "ci-worker"}
    assert comment["body"] == "hi"
    assert comment["created_at"] == "2026-11-28T01:00:00Z"
    creates = [p for _, p in calls if _op_name(p) == "CommentCreate"]
    assert creates[0]["variables"]["input"] == {"issueId": ISSUE_UUID, "body": "hi"}

    # Posted and listed comments name the worker in the same way.
    comment_payload.update(user={"id": "u1", "email": "w@example.com"}, botActor=None)
    client._worker_author = "u1"
    assert client.post_issue_comment("REC-42", "hi")["user"] == {"login": "u1"}


def test_post_issue_comment_success_false_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    routes = {
        "IssueById": _ok_issue(),
        "CommentCreate": {"data": {"commentCreate": {"success": False, "comment": None}}},
    }
    client = _routed_client(monkeypatch, routes, [])
    with pytest.raises(LinearAPIError, match="commentCreate failed"):
        client.post_issue_comment("REC-42", "hi")


def test_post_issue_comment_requires_non_empty_body() -> None:
    client = UrllibLinearClient(api_key="lin_api_test-key", team_key="REC")
    with pytest.raises(LinearAPIError, match="non-empty body"):
        client.post_issue_comment("REC-42", "")
    with pytest.raises(LinearAPIError, match="non-empty body"):
        client.post_issue_comment("REC-42", "   ")


def test_add_labels_uses_added_label_ids_with_team_and_workspace_labels(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[Any, dict[str, Any]]] = []
    routes = {
        "IssueById": _ok_issue(),
        "IssueLabels": _labels_response(),
        "IssueUpdate": {"data": {"issueUpdate": {"success": True}}},
    }
    client = _routed_client(monkeypatch, routes, calls)
    client.add_labels("REC-42", ["ai-pr", "epic"])
    updates = [p["variables"] for _, p in calls if _op_name(p) == "IssueUpdate"]
    assert updates[0]["id"] == ISSUE_UUID
    assert updates[0]["input"] == {"addedLabelIds": [TEAM_LABEL_ID, WORKSPACE_LABEL_ID]}
    # Never a read-modify-write `labelIds` (would race concurrent editors).
    assert "labelIds" not in updates[0]["input"]
    assert "removedLabelIds" not in updates[0]["input"]


def test_team_labels_shadow_same_named_workspace_labels(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[Any, dict[str, Any]]] = []
    routes = {
        "IssueById": _ok_issue(),
        "IssueLabels": {
            "data": {
                "issueLabels": _conn(
                    [
                        {"id": "ws-label-id", "name": "Ready for work", "team": None},
                        {"id": "team-label-id", "name": "Ready for work", "team": {"key": "REC"}},
                    ]
                )
            }
        },
        "IssueUpdate": {"data": {"issueUpdate": {"success": True}}},
    }
    client = _routed_client(monkeypatch, routes, calls)
    client.add_labels("REC-42", ["Ready for work"])
    updates = [p["variables"] for _, p in calls if _op_name(p) == "IssueUpdate"]
    assert updates[0]["input"] == {"addedLabelIds": ["team-label-id"]}


def test_label_listing_filters_team_workspace_and_groups_server_side(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[Any, dict[str, Any]]] = []
    routes = {
        "IssueById": _ok_issue(),
        "IssueLabels": _labels_response(),
        "IssueUpdate": {"data": {"issueUpdate": {"success": True}}},
    }
    client = _routed_client(monkeypatch, routes, calls)
    client.add_labels("REC-42", ["ai-pr"])
    variables = [p["variables"] for _, p in calls if _op_name(p) == "IssueLabels"][0]
    # Server-side scoping keeps large workspaces inside MAX_PAGES and keeps
    # label groups (unassignable via addedLabelIds) out of the listing.
    assert variables["filter"] == {
        "isGroup": {"eq": False},
        "or": [{"team": {"key": {"eq": "REC"}}}, {"team": {"null": True}}],
    }


def test_malformed_and_foreign_team_labels_are_skipped_not_misclassified(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    routes = {
        "IssueById": _ok_issue(),
        "IssueLabels": {
            "data": {
                "issueLabels": _conn(
                    [
                        {"id": "lab-weird", "name": "weird", "team": {"key": None}},
                        {"id": "lab-foreign", "name": "foreign", "team": {"key": "OTHER"}},
                        {"id": TEAM_LABEL_ID, "name": "ai-pr", "team": {"key": "REC"}},
                    ]
                )
            }
        },
        "IssueUpdate": {"data": {"issueUpdate": {"success": True}}},
    }
    client = _routed_client(monkeypatch, routes, [])
    client.add_labels("REC-42", ["ai-pr"])  # team label resolves fine
    # A team dict with a null key is neither workspace nor ours; a foreign
    # team's label is not ours. Both must resolve to nothing, never to a
    # wrong id.
    with pytest.raises(LinearAPIError, match="does not exist"):
        client.add_labels("REC-42", ["weird"])
    with pytest.raises(LinearAPIError, match="does not exist"):
        client.add_labels("REC-42", ["foreign"])


def test_add_labels_unknown_label_fails_closed_without_mutation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[Any, dict[str, Any]]] = []
    routes = {
        "IssueById": _ok_issue(),
        "IssueLabels": _labels_response(),
        "IssueUpdate": {"data": {"issueUpdate": {"success": True}}},
    }
    client = _routed_client(monkeypatch, routes, calls)
    with pytest.raises(LinearAPIError, match="does not exist"):
        client.add_labels("REC-42", ["nonexistent-label"])
    # No mutation may be issued when label resolution fails.
    assert not [1 for _, p in calls if _op_name(p) == "IssueUpdate"]


def test_add_labels_empty_list_is_noop() -> None:
    client = UrllibLinearClient(api_key="lin_api_test-key", team_key="REC")
    assert client.add_labels("REC-42", []) is None


def test_add_labels_dedupes_repeated_names(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[Any, dict[str, Any]]] = []
    routes = {
        "IssueById": _ok_issue(),
        "IssueLabels": _labels_response(),
        "IssueUpdate": {"data": {"issueUpdate": {"success": True}}},
    }
    client = _routed_client(monkeypatch, routes, calls)
    client.add_labels("REC-42", ["ai-pr", "ai-pr", "epic"])
    updates = [p["variables"] for _, p in calls if _op_name(p) == "IssueUpdate"]
    assert updates[0]["input"] == {"addedLabelIds": [TEAM_LABEL_ID, WORKSPACE_LABEL_ID]}


def test_add_labels_rejects_bare_string_and_non_string_items(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[Any, dict[str, Any]]] = []
    routes = {
        "IssueById": _ok_issue(),
        "IssueLabels": _labels_response(),
        "IssueUpdate": {"data": {"issueUpdate": {"success": True}}},
    }
    client = _routed_client(monkeypatch, routes, calls)
    # A bare string would iterate per-character into bogus label names.
    with pytest.raises(LinearAPIError, match="requires a list"):
        client.add_labels("REC-42", "ai-pr")
    with pytest.raises(LinearAPIError, match="must be strings"):
        client.add_labels("REC-42", [42])
    assert calls == []  # guards fire before any transport activity


def test_mutation_entity_not_found_stays_generic_api_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    routes = {
        "IssueById": _ok_issue(),
        "IssueLabels": _labels_response(),
        # A deleted LABEL surfaces the same "Entity not found" GraphQL error
        # as a deleted issue; translating it globally would make callers
        # conclude the ISSUE is gone (status_code 404).
        "IssueUpdate": {"errors": [{"message": "Entity not found: IssueLabel"}]},
    }
    client = _routed_client(monkeypatch, routes, [])
    with pytest.raises(LinearAPIError, match="GraphQL error") as excinfo:
        client.add_labels("REC-42", ["ai-pr"])
    assert not isinstance(excinfo.value, LinearNotFoundError)
    assert excinfo.value.errors == [{"message": "Entity not found: IssueLabel"}]


def test_remove_label_uses_removed_label_ids(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[Any, dict[str, Any]]] = []
    routes = {
        "IssueById": _ok_issue(),
        "IssueLabels": _labels_response(),
        "IssueUpdate": {"data": {"issueUpdate": {"success": True}}},
    }
    client = _routed_client(monkeypatch, routes, calls)
    client.remove_label("REC-42", "ai-pr")
    updates = [p["variables"] for _, p in calls if _op_name(p) == "IssueUpdate"]
    assert updates[0]["input"] == {"removedLabelIds": [TEAM_LABEL_ID]}


def test_remove_label_with_cached_uuid_needs_no_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[Any, dict[str, Any]]] = []
    routes = {
        "IssueById": _ok_issue(),
        "IssueLabels": _labels_response(),
        "IssueUpdate": {"data": {"issueUpdate": {"success": True}}},
    }
    client = _routed_client(monkeypatch, routes, calls)
    client.get_issue("REC-42")  # caches identifier AND uuid -> UUID
    client.remove_label(ISSUE_UUID, "ai-pr")
    # Once the UUID is verified/cached, a UUID reference needs no IssueById.
    assert [_op_name(p) for _, p in calls] == ["IssueById", "IssueLabels", "IssueUpdate"]


def test_set_workflow_state_posts_resolved_state_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[Any, dict[str, Any]]] = []
    routes = {
        "IssueById": _ok_issue(),
        "TeamStates": _states_response(),
        "IssueUpdate": {"data": {"issueUpdate": {"success": True}}},
    }
    client = _routed_client(monkeypatch, routes, calls)
    client.set_workflow_state("REC-42", "Done")
    updates = [p["variables"] for _, p in calls if _op_name(p) == "IssueUpdate"]
    assert updates[0]["input"] == {"stateId": DONE_STATE_ID}
    states = [p for _, p in calls if _op_name(p) == "TeamStates"]
    assert states[0]["variables"]["filter"] == {"team": {"key": {"eq": "REC"}}}


def test_set_workflow_state_blank_name_is_noop() -> None:
    client = UrllibLinearClient(api_key="lin_api_test-key", team_key="REC")
    # An empty state mapping is disabled config: documented no-op, no requests.
    assert client.set_workflow_state("REC-42", "") is None
    assert client.set_workflow_state("REC-42", "   ") is None


def test_set_workflow_state_unknown_state_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[Any, dict[str, Any]]] = []
    routes = {
        "IssueById": _ok_issue(),
        "TeamStates": _states_response(),
        "IssueUpdate": {"data": {"issueUpdate": {"success": True}}},
    }
    client = _routed_client(monkeypatch, routes, calls)
    with pytest.raises(LinearAPIError, match="does not exist in team"):
        client.set_workflow_state("REC-42", "Wont Do")
    assert not [1 for _, p in calls if _op_name(p) == "IssueUpdate"]


def test_issue_update_success_false_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    routes = {
        "IssueById": _ok_issue(),
        "IssueLabels": _labels_response(),
        "IssueUpdate": {"data": {"issueUpdate": {"success": False}}},
    }
    client = _routed_client(monkeypatch, routes, [])
    with pytest.raises(LinearAPIError, match="issueUpdate failed"):
        client.add_labels("REC-42", ["ai-pr"])


def test_label_and_state_caches_are_reused_per_instance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[Any, dict[str, Any]]] = []
    routes = {
        "IssueById": _ok_issue(),
        "IssueLabels": _labels_response(),
        "TeamStates": _states_response(),
        "IssueUpdate": {"data": {"issueUpdate": {"success": True}}},
    }
    client = _routed_client(monkeypatch, routes, calls)
    client.add_labels("REC-42", ["ai-pr"])
    client.add_labels("REC-42", ["epic"])
    client.set_workflow_state("REC-42", "Done")
    client.set_workflow_state("REC-42", "In Progress")
    sequence = [_op_name(p) for _, p in calls]
    # Mutations resolve every name BEFORE writing: the first add_labels runs
    # IssueById (identifier -> UUID) + IssueLabels (name -> id) once, then
    # UUID, label, and state caches serve every later mutation.
    assert sequence == [
        "IssueLabels",
        "IssueById",
        "IssueUpdate",
        "IssueUpdate",
        "TeamStates",
        "IssueUpdate",
        "IssueUpdate",
    ]
