"""Tests for pluggable HITL backends (zero import-time side effects, Telegram concurrency, etc.)."""

from __future__ import annotations

import io
import sys
import urllib.error
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from recursion_foundry_ci.config import Config
from recursion_foundry_ci.hitl import (
    SLACK_MAX_PAGES,
    GitHubCommentBackend,
    HitlContext,
    HitlError,
    NoopBackend,
    SlackBackend,
    TelegramBackend,
    WebhookBackend,
    create_hitl_backend,
    generate_confirmation_code,
    match_slack_reply,
    match_telegram_reply,
)
from tests.conftest import FakeGitHubClient


def test_hitl_module_has_zero_import_time_side_effects(monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess

    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    monkeypatch.delenv("HITL_WEBHOOK_URL", raising=False)
    monkeypatch.delenv("SLACK_BOT_TOKEN", raising=False)
    monkeypatch.delenv("SLACK_CHANNEL_ID", raising=False)

    # Import in a fresh subprocess with no HITL env vars to prove zero import-time side effects.
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import recursion_foundry_ci.hitl as h; assert hasattr(h, 'TelegramBackend')",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def test_github_comment_backend_notify_and_ask(fake_client: FakeGitHubClient) -> None:
    backend = GitHubCommentBackend(client=fake_client, repo="org/repo", issue_number=15)
    ctx = HitlContext(workflow="W3", run_url="https://example/runs/1")

    res = backend.notify("Escalated after 7 rounds", context=ctx)
    assert res["delivered"] is True
    assert len(fake_client.posted_comments) == 1
    assert "Escalated after 7 rounds" in fake_client.posted_comments[0][2]

    with pytest.raises(HitlError, match="synchronous reply polling is not supported"):
        backend.ask("Need design decision?", context=ctx)
    assert len(fake_client.posted_comments) == 2


def test_telegram_match_reply_and_concurrent_unconfirmed_polling() -> None:
    # Direct reply match
    assert (
        match_telegram_reply(
            {
                "chat": {"id": 999},
                "text": "Proceed with option A",
                "reply_to_message": {"message_id": 50},
            },
            chat_id="999",
            question_message_id=50,
            code="ABCD",
        )
        == "Proceed with option A"
    )
    # 4-char code match (case-insensitive, trailing colon)
    assert (
        match_telegram_reply(
            {"chat": {"id": 999}, "text": "abcd: Use option B"},
            chat_id="999",
            question_message_id=50,
            code="ABCD",
        )
        == "Use option B"
    )
    # Wrong chat ID rejected
    assert (
        match_telegram_reply(
            {"chat": {"id": 111}, "text": "ABCD Use option B"},
            chat_id="999",
            question_message_id=50,
            code="ABCD",
        )
        is None
    )

    # Full ask flow: verify NO `offset` is sent on getUpdates, 409 retry works, code matches
    calls: list[tuple[str, dict[str, Any] | None]] = []
    poll_count = [0]
    now = [1000.0]

    def fake_http(url: str, *, payload: dict[str, Any] | None = None, timeout_s: int = 30) -> Any:
        calls.append((url, payload))
        if url.endswith("/sendMessage"):
            return {"ok": True, "result": {"message_id": 77}}
        if "/getUpdates" in url:
            assert "offset=" not in url, "getUpdates must NEVER send offset (concurrent safety)"
            poll_count[0] += 1
            if poll_count[0] == 1:
                raise RuntimeError("HTTP 409 Conflict")
            if poll_count[0] == 2:
                return {
                    "ok": True,
                    "result": [
                        {"update_id": 1, "message": {"chat": {"id": 999}, "text": "unrelated"}}
                    ],
                }
            return {
                "ok": True,
                "result": [
                    {"update_id": 1, "message": {"chat": {"id": 999}, "text": "unrelated"}},
                    {"update_id": 2, "message": {"chat": {"id": 999}, "text": "XK7M Ship it"}},
                ],
            }
        raise AssertionError(f"Unexpected URL: {url}")

    def sleep(dt: float) -> None:
        now[0] += dt

    tg = TelegramBackend(
        bot_token="fake-token",
        chat_id="999",
        http_call=fake_http,
        clock=lambda: now[0],
        sleep=sleep,
        code_generator=lambda: "XK7M",
        retry_sleep_s=5,
        skip_sleep_s=5,
    )
    reply = tg.ask("Ship it?", timeout_s=120)
    assert reply == "Ship it"
    assert poll_count[0] == 3


def test_webhook_and_noop_backends(sample_config: Config) -> None:
    sent: list[tuple[str, dict[str, Any] | None]] = []

    def fake_http(url: str, *, payload: dict[str, Any] | None = None, timeout_s: int = 30) -> Any:
        sent.append((url, payload))
        return {}

    wh = WebhookBackend(webhook_url="https://hooks.example.test/abc", http_call=fake_http)
    res = wh.notify("Build failed", context=HitlContext(workflow="W5"))
    assert res["delivered"] is True
    assert sent[0][0] == "https://hooks.example.test/abc"
    assert sent[0][1] is not None and "Build failed" in sent[0][1]["text"]

    noop = NoopBackend(canned_reply="yes")
    assert noop.notify("hello")["delivered"] is True
    assert noop.ask("ok?") == "yes"

    created = create_hitl_backend(sample_config, backend_override="noop")
    assert isinstance(created, NoopBackend)


def test_webhook_plain_text_ok_is_a_delivery_success(monkeypatch: pytest.MonkeyPatch) -> None:
    """Slack incoming webhooks answer plain-text 'ok' — JSON parsing must not
    turn every successful delivery into a reported failure (R-19)."""
    import urllib.request

    from recursion_foundry_ci.hitl import _default_http_json

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a: object):
            return None

        def read(self):
            return b"ok"

    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=30: _Resp())
    result = _default_http_json("https://hooks.example.test/abc", payload={"text": "hi"})
    assert result == {"raw": "ok"}

    wh = WebhookBackend(
        webhook_url="https://hooks.example.test/abc",
        http_call=lambda url, *, payload=None, timeout_s=30: {"raw": "ok"},
    )
    res = wh.notify("Build failed")
    assert res["delivered"] is True


def test_telegram_fatal_auth_errors_do_not_mask_until_timeout() -> None:
    """HTTP 401/403 from getUpdates must raise immediately, not retry until the
    question timeout silently escalates (R-19)."""
    import io
    import urllib.error

    poll_count = [0]

    def fake_http(url: str, *, payload: dict[str, Any] | None = None, timeout_s: int = 30) -> Any:
        poll_count[0] += 1
        if "getUpdates" in url:
            raise urllib.error.HTTPError(url, 401, "Unauthorized", {}, io.BytesIO(b"unauthorized"))
        return {"result": {"message_id": 1}}

    sleeps: list[float] = []
    tg = TelegramBackend(
        bot_token="fake-token",
        chat_id="999",
        http_call=fake_http,
        sleep=lambda s: sleeps.append(s),
        code_generator=lambda: "XK7M",
    )
    with pytest.raises(HitlError, match="permanently"):
        tg.ask("Question?", timeout_s=60)
    # Only one getUpdates poll attempt, then the fatal error — not a retry loop.
    # (poll_count also counts the question sendMessage.)
    assert poll_count[0] == 2


def test_telegram_allowed_user_ids_reject_other_senders() -> None:
    sent: list[dict[str, Any]] = []
    updates: list[list[dict[str, Any]]] = [
        [
            {
                "message": {
                    "chat": {"id": 999},
                    "from": {"id": 42},
                    "text": "XK7M intruder reply",
                }
            },
            {
                "message": {
                    "chat": {"id": 999},
                    "from": {"id": 777},
                    "text": "XK7M trusted reply",
                }
            },
        ]
    ]
    polls = [0]

    def fake_http(url: str, *, payload: dict[str, Any] | None = None, timeout_s: int = 30) -> Any:
        if "sendMessage" in url:
            sent.append(payload or {})
            return {"result": {"message_id": 1}}
        idx = polls[0]
        polls[0] += 1
        return {"result": updates[idx] if idx < len(updates) else []}

    sleeps: list[float] = []
    tg = TelegramBackend(
        bot_token="fake-token",
        chat_id="999",
        allowed_user_ids=[777],
        http_call=fake_http,
        sleep=lambda s: sleeps.append(s),
        code_generator=lambda: "XK7M",
    )
    reply = tg.ask("Ship it?", timeout_s=60)
    # The intruder's code-prefixed message was ignored; only the allowlisted user matched.
    assert reply == "trusted reply"


def test_telegram_message_length_capped_at_4096() -> None:
    sent: list[dict[str, Any]] = []

    def fake_http(url: str, *, payload: dict[str, Any] | None = None, timeout_s: int = 30) -> Any:
        sent.append(payload or {})
        return {"result": {"message_id": 1}}

    tg = TelegramBackend(
        bot_token="fake-token",
        chat_id="999",
        http_call=fake_http,
    )
    tg.notify("x" * 5000)
    assert len(sent[0]["text"]) <= 4096


# ---------------------------------------------------------------------------
# SlackBackend
# ---------------------------------------------------------------------------


def _slack_http_factory(
    *,
    post_ts: str = "1700000000.000100",
    replies: list[dict[str, Any]] | None = None,
    history: list[dict[str, Any]] | None = None,
    polls: list[int] | None = None,
    calls: list[tuple[str, dict[str, Any] | None, dict[str, str]]] | None = None,
):
    """Build a fake Slack Web API http_call for offline tests."""
    replies = replies if replies is not None else []
    history = history if history is not None else []
    polls = polls if polls is not None else []
    calls = calls if calls is not None else []

    def fake_http(
        url: str,
        *,
        payload: dict[str, Any] | None = None,
        timeout_s: int = 30,
        headers: dict[str, str] | None = None,
    ) -> Any:
        calls.append((url, payload, headers or {}))
        assert "Bearer fake-slack-token" in (headers or {}).get("Authorization", ""), (
            "Slack Web API calls must send the Authorization: Bearer header"
        )
        if "/chat.postMessage" in url:
            return {"ok": True, "ts": post_ts, "channel": "C123"}
        if "/conversations.replies" in url:
            polls.append(1)
            return {"ok": True, "messages": list(replies)}
        if "/conversations.history" in url:
            polls.append(1)
            return {"ok": True, "messages": list(history)}
        raise AssertionError(f"Unexpected URL: {url}")

    return fake_http


def test_slack_match_reply_variants() -> None:
    question_ts = "1700000000.000100"
    # Direct threaded reply
    assert (
        match_slack_reply(
            {"ts": "1700000000.000200", "thread_ts": question_ts, "user": "U1", "text": "Go ahead"},
            question_ts=question_ts,
            code="ABCD",
        )
        == "Go ahead"
    )
    # thread_broadcast (human reply also sent to channel) is accepted
    assert (
        match_slack_reply(
            {
                "ts": "1700000000.000200",
                "thread_ts": question_ts,
                "user": "U1",
                "subtype": "thread_broadcast",
                "text": "Ship it",
            },
            question_ts=question_ts,
            code="ABCD",
        )
        == "Ship it"
    )
    # Top-level channel message with code prefix (space, colon, newline separators,
    # with or without a trailing space after punctuation)
    assert (
        match_slack_reply(
            {"ts": "1700000000.000300", "user": "U1", "text": "abcd: Use option B"},
            question_ts=question_ts,
            code="ABCD",
        )
        == "Use option B"
    )
    assert (
        match_slack_reply(
            {"ts": "1700000000.000300", "user": "U1", "text": "ABCD:Use option B"},
            question_ts=question_ts,
            code="ABCD",
        )
        == "Use option B"
    )
    assert (
        match_slack_reply(
            {"ts": "1700000000.000300", "user": "U1", "text": "ABCD\nUse option B"},
            question_ts=question_ts,
            code="ABCD",
        )
        == "Use option B"
    )
    assert (
        match_slack_reply(
            {"ts": "1700000000.000300", "user": "U1", "text": "ABCD, Use option B"},
            question_ts=question_ts,
            code="ABCD",
        )
        == "Use option B"
    )
    # A longer token that merely starts with the code does not match.
    assert (
        match_slack_reply(
            {"ts": "1700000000.000300", "user": "U1", "text": "ABCD123 Use option B"},
            question_ts=question_ts,
            code="ABCD",
        )
        is None
    )
    # The root question message itself never matches
    assert (
        match_slack_reply(
            {"ts": question_ts, "user": "U1", "text": "ABCD self"},
            question_ts=question_ts,
            code="ABCD",
        )
        is None
    )
    # Bot messages never match (concurrent bot traffic in the channel)
    assert (
        match_slack_reply(
            {
                "ts": "1700000000.000400",
                "thread_ts": question_ts,
                "bot_id": "B1",
                "text": "ABCD bot noise",
            },
            question_ts=question_ts,
            code="ABCD",
        )
        is None
    )
    # Edit/deleted tombstones never match
    assert (
        match_slack_reply(
            {
                "ts": "1700000000.000500",
                "subtype": "message_changed",
                "text": "ABCD edited",
            },
            question_ts=question_ts,
            code="ABCD",
        )
        is None
    )
    # Deleted-message placeholder ("tombstone") never matches, even in-thread
    assert (
        match_slack_reply(
            {
                "ts": "1700000000.000550",
                "thread_ts": question_ts,
                "user": "U1",
                "subtype": "tombstone",
                "text": "This message was deleted.",
            },
            question_ts=question_ts,
            code="ABCD",
        )
        is None
    )
    # Edited messages surface from conversations.* as the NORMAL message object
    # (updated text, original user/ts, plus `edited` metadata) — they match with
    # no special casing, so a human who fixes a typo after answering is not lost.
    assert (
        match_slack_reply(
            {
                "ts": "1700000000.000200",
                "thread_ts": question_ts,
                "user": "U1",
                "text": "Go ahead (fixed typo)",
                "edited": {"user": "U1", "ts": "1700000000.000250"},
            },
            question_ts=question_ts,
            code="ABCD",
        )
        == "Go ahead (fixed typo)"
    )
    # Allowed-user filtering: intruder rejected, allowlisted user accepted
    intruder_msg = {
        "ts": "1700000000.000600",
        "thread_ts": question_ts,
        "user": "U42",
        "text": "intruder",
    }
    trusted_msg = {
        "ts": "1700000000.000700",
        "thread_ts": question_ts,
        "user": "U777",
        "text": "trusted",
    }
    match_kwargs: dict[str, Any] = {"question_ts": question_ts, "code": "ABCD"}
    assert match_slack_reply(intruder_msg, allowed_user_ids=["U777"], **match_kwargs) is None
    assert match_slack_reply(trusted_msg, allowed_user_ids=["U777"], **match_kwargs) == "trusted"


def test_slack_notify_posts_plain_text_with_bearer_header() -> None:
    calls: list[tuple[str, dict[str, Any] | None, dict[str, str]]] = []
    fake_http = _slack_http_factory(calls=calls)
    slack = SlackBackend(
        bot_token="fake-slack-token",
        channel_id="C123",
        http_call=fake_http,
    )
    res = slack.notify(
        "Watchdog flagged #7", context=HitlContext(workflow="W6", run_url="https://example/runs/1")
    )
    assert res == {
        "backend": "slack",
        "delivered": True,
        "channel": "C123",
        "ts": "1700000000.000100",
    }
    url, payload, headers = calls[0]
    assert "/chat.postMessage" in url
    assert payload is not None and payload["channel"] == "C123"
    assert "Watchdog flagged #7" in payload["text"]
    assert "Agent notification" in payload["text"]
    assert "W6" in payload["text"]
    assert headers["Authorization"] == "Bearer fake-slack-token"
    # Plain text only: no Block Kit blocks key.
    assert "blocks" not in (payload or {})


def test_slack_ask_thread_reply_and_channel_code_fallback() -> None:
    question_ts = "1700000000.000100"
    # Poll cycle 1: history (newest-first) has an unrelated message, then a
    # code-prefixed reply. Reversal must make the earliest valid reply win.
    history_poll_1 = [
        {"ts": "1700000000.000400", "user": "U1", "text": "ZZZZ later code reply"},
        {"ts": "1700000000.000300", "user": "U1", "text": "XK7M Ship it"},
        {"ts": "1700000000.000200", "user": "U1", "text": "unrelated chatter"},
    ]
    replies_poll_1 = [
        # replies includes the root message (must be ignored via ts == question_ts)
        {"ts": question_ts, "thread_ts": question_ts, "bot_id": "B0", "text": "root"},
    ]
    call_count = [0]

    def fake_http(
        url: str,
        *,
        payload: dict[str, Any] | None = None,
        timeout_s: int = 30,
        headers: dict[str, str] | None = None,
    ) -> Any:
        call_count[0] += 1
        if "/chat.postMessage" in url:
            assert "XK7M" in (payload or {}).get("text", ""), "Question must include the code"
            return {"ok": True, "ts": question_ts}
        if "/conversations.replies" in url:
            return {"ok": True, "messages": replies_poll_1}
        if "/conversations.history" in url:
            # The second poll cycle delivers the matching code reply.
            if call_count[0] > 4:
                return {
                    "ok": True,
                    "messages": [{"ts": "1700000000.000600", "user": "U1", "text": "XK7M Ship it"}],
                }
            return {"ok": True, "messages": history_poll_1}
        raise AssertionError(f"Unexpected URL: {url}")

    sleeps: list[float] = []

    def sleep(dt: float) -> None:
        sleeps.append(dt)

    slack = SlackBackend(
        bot_token="fake-slack-token",
        channel_id="C123",
        http_call=fake_http,
        sleep=sleep,
        code_generator=lambda: "XK7M",
        poll_interval_s=2,
        retry_sleep_s=2,
    )
    reply = slack.ask("Ship it?", timeout_s=60)
    assert reply == "Ship it"


def test_slack_ask_thread_reply_wins_over_channel_code() -> None:
    question_ts = "1700000000.000100"
    # Both a threaded reply and an older channel code reply exist in one poll:
    # thread replies are checked first.
    replies = [
        {"ts": question_ts, "text": "root"},
        {
            "ts": "1700000000.000900",
            "thread_ts": question_ts,
            "user": "U1",
            "text": "thread reply",
        },
    ]
    history = [
        {"ts": "1700000000.000500", "user": "U1", "text": "XK7M channel reply"},
    ]
    fake_http = _slack_http_factory(replies=replies, history=history, post_ts=question_ts)
    slack = SlackBackend(
        bot_token="fake-slack-token",
        channel_id="C123",
        http_call=fake_http,
        sleep=lambda s: None,
        code_generator=lambda: "XK7M",
    )
    assert slack.ask("Question?", timeout_s=30) == "thread reply"


def test_slack_ask_allowed_user_ids_reject_other_senders() -> None:
    question_ts = "1700000000.000100"
    replies = [
        {"ts": question_ts, "text": "root"},
        {
            "ts": "1700000000.000200",
            "thread_ts": question_ts,
            "user": "U42",
            "text": "intruder reply",
        },
        {
            "ts": "1700000000.000300",
            "thread_ts": question_ts,
            "user": "U777",
            "text": "trusted reply",
        },
    ]
    fake_http = _slack_http_factory(replies=replies, post_ts=question_ts)
    slack = SlackBackend(
        bot_token="fake-slack-token",
        channel_id="C123",
        allowed_user_ids=["U777"],
        http_call=fake_http,
        sleep=lambda s: None,
    )
    assert slack.ask("Ship it?", timeout_s=30) == "trusted reply"


def test_slack_fatal_api_errors_fail_fast() -> None:
    calls: list[tuple[str, dict[str, Any] | None, dict[str, str]]] = []

    def fake_http(
        url: str,
        *,
        payload: dict[str, Any] | None = None,
        timeout_s: int = 30,
        headers: dict[str, str] | None = None,
    ) -> Any:
        calls.append((url, payload, headers or {}))
        return {"ok": False, "error": "invalid_auth"}

    slack = SlackBackend(
        bot_token="fake-slack-token",
        channel_id="C123",
        http_call=fake_http,
        retry_sleep_s=1,
    )
    with pytest.raises(HitlError, match="permanently"):
        slack.notify("hello")
    with pytest.raises(HitlError, match="permanently"):
        slack.ask("Question?", timeout_s=60)
    # No retry loop: one postMessage attempt for notify + one for ask.
    assert len(calls) == 2


def test_slack_missing_scope_and_channel_errors_fail_fast() -> None:
    for error in ("missing_scope", "channel_not_found", "not_in_channel", "is_archived"):

        def fake_http(
            url: str,
            *,
            payload: dict[str, Any] | None = None,
            timeout_s: int = 30,
            headers: dict[str, str] | None = None,
            _error: str = error,
        ) -> Any:
            return {"ok": False, "error": _error}

        slack = SlackBackend(
            bot_token="fake-slack-token",
            channel_id="C123",
            http_call=fake_http,
        )
        with pytest.raises(HitlError, match="permanently"):
            slack.notify("hello")


def test_slack_transient_api_errors_retry_until_reply() -> None:
    question_ts = "1700000000.000100"
    polls = [0]

    def fake_http(
        url: str,
        *,
        payload: dict[str, Any] | None = None,
        timeout_s: int = 30,
        headers: dict[str, str] | None = None,
    ) -> Any:
        if "/chat.postMessage" in url:
            return {"ok": True, "ts": question_ts}
        if "/conversations.replies" in url:
            polls[0] += 1
            if polls[0] == 1:
                return {"ok": False, "error": "internal_error"}
            return {
                "ok": True,
                "messages": [
                    {
                        "ts": "1700000000.000200",
                        "thread_ts": question_ts,
                        "user": "U1",
                        "text": "recovered reply",
                    }
                ],
            }
        if "/conversations.history" in url:
            return {"ok": True, "messages": []}
        raise AssertionError(f"Unexpected URL: {url}")

    slack = SlackBackend(
        bot_token="fake-slack-token",
        channel_id="C123",
        http_call=fake_http,
        sleep=lambda s: None,
        code_generator=lambda: "XK7M",
        retry_sleep_s=1,
        poll_interval_s=1,
    )
    assert slack.ask("Question?", timeout_s=60) == "recovered reply"
    assert polls[0] == 2


def test_slack_http_429_honors_retry_after() -> None:
    question_ts = "1700000000.000100"
    polls = [0]
    sleeps: list[float] = []

    def fake_http(
        url: str,
        *,
        payload: dict[str, Any] | None = None,
        timeout_s: int = 30,
        headers: dict[str, str] | None = None,
    ) -> Any:
        if "/chat.postMessage" in url:
            return {"ok": True, "ts": question_ts}
        if "/conversations.replies" in url:
            polls[0] += 1
            if polls[0] == 1:
                raise urllib.error.HTTPError(
                    url, 429, "Too Many Requests", {"Retry-After": "7"}, io.BytesIO(b"")
                )
            return {
                "ok": True,
                "messages": [
                    {
                        "ts": "1700000000.000200",
                        "thread_ts": question_ts,
                        "user": "U1",
                        "text": "after backoff",
                    }
                ],
            }
        if "/conversations.history" in url:
            return {"ok": True, "messages": []}
        raise AssertionError(f"Unexpected URL: {url}")

    slack = SlackBackend(
        bot_token="fake-slack-token",
        channel_id="C123",
        http_call=fake_http,
        sleep=sleeps.append,
        code_generator=lambda: "XK7M",
    )
    assert slack.ask("Question?", timeout_s=300) == "after backoff"
    assert 7.0 in sleeps, "HTTP 429 must sleep for the Retry-After duration"


def test_slack_fatal_http_codes_do_not_mask_until_timeout() -> None:
    question_ts = "1700000000.000100"

    def fake_http(
        url: str,
        *,
        payload: dict[str, Any] | None = None,
        timeout_s: int = 30,
        headers: dict[str, str] | None = None,
    ) -> Any:
        if "/chat.postMessage" in url:
            return {"ok": True, "ts": question_ts}
        if "/conversations.replies" in url:
            raise urllib.error.HTTPError(url, 403, "Forbidden", {}, io.BytesIO(b"forbidden"))
        raise AssertionError(f"Unexpected URL: {url}")

    polls = [0]

    def counted_http(*args: Any, **kwargs: Any) -> Any:
        polls[0] += 1
        return fake_http(*args, **kwargs)

    slack = SlackBackend(
        bot_token="fake-slack-token",
        channel_id="C123",
        http_call=counted_http,
        retry_sleep_s=1,
    )
    with pytest.raises(HitlError, match="permanently"):
        slack.ask("Question?", timeout_s=120)
    # Only one conversations.replies poll attempt, then the fatal error — not a
    # retry loop. (poll_count also counts the question postMessage.)
    assert polls[0] == 2


def test_slack_poll_paginates_history_when_has_more() -> None:
    """A busy channel can push an early code-prefixed reply off the newest
    history page; cursor-following must reach the older page and match it."""
    question_ts = "1700000000.000100"
    history_pages = [
        # Page 1: newest-first, matching reply already scrolled off...
        {
            "ok": True,
            "has_more": True,
            "response_metadata": {"next_cursor": "cursor-1"},
            "messages": [
                {"ts": "1700000000.001000", "user": "U2", "text": "unrelated newer chatter"}
            ],
        },
        # Page 2: older messages — the code reply survived here.
        {
            "ok": True,
            "has_more": False,
            "response_metadata": {"next_cursor": ""},
            "messages": [
                {"ts": "1700000000.000150", "user": "U1", "text": "XK7M Ship it"},
            ],
        },
    ]
    history_calls: list[dict[str, Any]] = []

    def fake_http(
        url: str,
        *,
        payload: dict[str, Any] | None = None,
        timeout_s: int = 30,
        headers: dict[str, str] | None = None,
    ) -> Any:
        if "/chat.postMessage" in url:
            return {"ok": True, "ts": question_ts}
        if "/conversations.replies" in url:
            return {"ok": True, "messages": []}
        if "/conversations.history" in url:
            params = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
            history_calls.append(params)
            return history_pages[len(history_calls) - 1]
        raise AssertionError(f"Unexpected URL: {url}")

    slack = SlackBackend(
        bot_token="fake-slack-token",
        channel_id="C123",
        http_call=fake_http,
        sleep=lambda s: None,
        code_generator=lambda: "XK7M",
    )
    assert slack.ask("Ship it?", timeout_s=120) == "Ship it"
    assert len(history_calls) == 2
    assert "cursor" not in history_calls[0]
    assert history_calls[1]["cursor"] == "cursor-1"
    assert history_calls[0]["limit"] == "200"
    assert history_calls[0]["oldest"] == question_ts


def test_slack_pagination_bounded_poll_cycle_api_traffic() -> None:
    """A message flood must not turn one poll cycle into unbounded API traffic:
    pagination stops after SLACK_MAX_PAGES even if has_more stays true."""
    question_ts = "1700000000.000100"
    replies_calls = [0]
    history_calls = [0]

    def fake_http(
        url: str,
        *,
        payload: dict[str, Any] | None = None,
        timeout_s: int = 30,
        headers: dict[str, str] | None = None,
    ) -> Any:
        if "/chat.postMessage" in url:
            return {"ok": True, "ts": question_ts}
        if "/conversations.replies" in url:
            replies_calls[0] += 1
            return {"ok": True, "messages": []}
        if "/conversations.history" in url:
            history_calls[0] += 1
            return {
                "ok": True,
                "has_more": True,
                "response_metadata": {"next_cursor": "cursor-forever"},
                "messages": [{"ts": "1700000000.000900", "user": "U9", "text": "flood"}],
            }
        raise AssertionError(f"Unexpected URL: {url}")

    now = [1000.0]
    slack = SlackBackend(
        bot_token="fake-slack-token",
        channel_id="C123",
        http_call=fake_http,
        clock=lambda: now[0],
        sleep=lambda s: now.__setitem__(0, now[0] + s),
        code_generator=lambda: "XK7M",
        poll_interval_s=1,
    )
    with pytest.raises(HitlError, match="Timed out"):
        slack.ask("Question?", timeout_s=1)
    assert history_calls[0] == SLACK_MAX_PAGES, (
        "Flooded history must be capped at SLACK_MAX_PAGES per poll cycle"
    )


def test_generate_confirmation_code_always_contains_a_digit() -> None:
    codes = {generate_confirmation_code() for _ in range(500)}
    assert all(any(char.isdigit() for char in code) for code in codes), (
        "Word-like codes (PASS, TEST, ASAP) must be impossible: digits required"
    )
    assert all(len(code) == 4 for code in codes)
    assert all(set(code) <= set("ABCDEFGHJKMNPQRSTUVWXYZ23456789") for code in codes)


def test_slack_ask_warns_on_stderr_when_allowlist_empty(capsys: pytest.CaptureFixture) -> None:
    question_ts = "1700000000.000100"
    replies = [
        {"ts": question_ts, "text": "root"},
        {
            "ts": "1700000000.000200",
            "thread_ts": question_ts,
            "user": "U1",
            "text": "reply",
        },
    ]
    fake_http = _slack_http_factory(replies=replies, post_ts=question_ts)
    slack = SlackBackend(
        bot_token="fake-slack-token",
        channel_id="C123",
        http_call=fake_http,
        sleep=lambda s: None,
    )
    assert slack.ask("Question?", timeout_s=30) == "reply"
    stderr = capsys.readouterr().err
    assert "slack_allowed_user_ids" in stderr
    assert "ANY channel member" in stderr

    # No warning when the allowlist is configured (the reply sender U1 is allowlisted).
    slack_hardened = SlackBackend(
        bot_token="fake-slack-token",
        channel_id="C123",
        allowed_user_ids=["U1"],
        http_call=fake_http,
        sleep=lambda s: None,
    )
    assert slack_hardened.ask("Question?", timeout_s=30) == "reply"
    assert capsys.readouterr().err == ""


def test_slack_timeout_posts_threaded_escalation_notice() -> None:
    question_ts = "1700000000.000100"
    now = [1000.0]
    posted: list[dict[str, Any]] = []
    calls: list[tuple[str, dict[str, Any] | None, dict[str, str]]] = []

    def fake_http(
        url: str,
        *,
        payload: dict[str, Any] | None = None,
        timeout_s: int = 30,
        headers: dict[str, str] | None = None,
    ) -> Any:
        calls.append((url, payload, headers or {}))
        if "/chat.postMessage" in url:
            posted.append(payload or {})
            return {"ok": True, "ts": question_ts}
        if "/conversations.replies" in url:
            return {"ok": True, "messages": [{"ts": question_ts, "text": "root"}]}
        if "/conversations.history" in url:
            return {"ok": True, "messages": []}
        raise AssertionError(f"Unexpected URL: {url}")

    slack = SlackBackend(
        bot_token="fake-slack-token",
        channel_id="C123",
        http_call=fake_http,
        clock=lambda: now[0],
        sleep=lambda s: now.__setitem__(0, now[0] + s),
        code_generator=lambda: "XK7M",
        poll_interval_s=1,
    )
    with pytest.raises(HitlError, match="Timed out"):
        slack.ask("Question?", timeout_s=1, context=HitlContext(workflow="W1"))
    timeout_post = posted[-1]
    assert timeout_post["thread_ts"] == question_ts, "Timeout notice must be threaded"
    assert "timed out" in timeout_post["text"].lower()


def test_slack_fatal_api_error_during_polling_escalates_immediately() -> None:
    """A permanent Slack error surfacing from conversations.* polling (e.g. the
    bot was kicked from the channel mid-wait) must raise immediately instead of
    being swallowed by the transient-error retry loop until the timeout."""
    question_ts = "1700000000.000100"
    polls = [0]

    def fake_http(
        url: str,
        *,
        payload: dict[str, Any] | None = None,
        timeout_s: int = 30,
        headers: dict[str, str] | None = None,
    ) -> Any:
        if "/chat.postMessage" in url:
            return {"ok": True, "ts": question_ts}
        if "/conversations.replies" in url:
            polls[0] += 1
            return {"ok": False, "error": "not_in_channel"}
        if "/conversations.history" in url:
            return {"ok": True, "messages": []}
        raise AssertionError(f"Unexpected URL: {url}")

    slack = SlackBackend(
        bot_token="fake-slack-token",
        channel_id="C123",
        http_call=fake_http,
        retry_sleep_s=1,
    )
    with pytest.raises(HitlError, match="permanently"):
        slack.ask("Question?", timeout_s=300)
    assert polls[0] == 1, "Fatal Slack API errors must not retry until the question timeout"


def test_slack_missing_credentials_raise_lazily(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SLACK_BOT_TOKEN", raising=False)
    monkeypatch.delenv("SLACK_CHANNEL_ID", raising=False)
    slack = SlackBackend(http_call=_slack_http_factory())
    with pytest.raises(HitlError, match="SLACK_BOT_TOKEN"):
        slack.notify("hello")
    with pytest.raises(HitlError, match="SLACK_CHANNEL_ID"):
        SlackBackend(bot_token="t").notify("hello")


def test_slack_message_length_capped_at_4000() -> None:
    sent: list[dict[str, Any]] = []
    fake_http = _slack_http_factory()
    original = fake_http

    def capturing_http(
        url: str,
        *,
        payload: dict[str, Any] | None = None,
        timeout_s: int = 30,
        headers: dict[str, str] | None = None,
    ) -> Any:
        sent.append(payload or {})
        return original(url, payload=payload, timeout_s=timeout_s, headers=headers)

    slack = SlackBackend(
        bot_token="fake-slack-token",
        channel_id="C123",
        http_call=capturing_http,
    )
    slack.notify("x" * 5000)
    assert len(sent[0]["text"]) <= 4000


def test_create_hitl_backend_slack_uses_config_allowlist(sample_config: Config) -> None:
    from recursion_foundry_ci.config import HitlConfig

    cfg = Config(
        hitl=HitlConfig(
            backend="slack",
            question_timeout_seconds=60,
            slack_allowed_user_ids=("U777",),
        )
    )
    backend = create_hitl_backend(cfg, backend_override="slack")
    assert isinstance(backend, SlackBackend)
    assert backend._allowed_user_ids == ("U777",)


# ---------------------------------------------------------------------------
# String issue identifiers in HITL (REC-37 / Phase 2)
# ---------------------------------------------------------------------------


def test_hitl_context_from_env_normalizes_issue_identifiers() -> None:
    # int stays int.
    assert HitlContext.from_env(issue_number=15).issue_number == 15
    assert HitlContext.from_env(issue_number=15).issue_id is None
    # Canonical decimal string normalizes to int (GitHub consumers unchanged).
    ctx_num = HitlContext.from_env(issue_number="42")
    assert ctx_num.issue_number == 42
    assert ctx_num.issue_id is None
    # Non-numeric identifier keeps the string form.
    ctx_str = HitlContext.from_env(issue_number="REC-42")
    assert ctx_str.issue_number is None
    assert ctx_str.issue_id == "REC-42"
    # Empty/blank strings stay None.
    assert HitlContext.from_env(issue_number="").issue_number is None
    assert HitlContext.from_env(issue_number="").issue_id is None


def test_github_comment_backend_rejects_non_numeric_issue_identifiers(
    fake_client: FakeGitHubClient,
) -> None:
    # Canonical decimal string works (normalized to numeric GitHub target).
    backend_num = GitHubCommentBackend(client=fake_client, repo="org/repo", issue_number="42")
    backend_num.notify("Escalation")
    assert fake_client.posted_comments[0][1] == 42

    # A Linear identifier must fail closed, never silently hit a numeric endpoint.
    backend_str = GitHubCommentBackend(client=fake_client, repo="org/repo", issue_number="REC-42")
    with pytest.raises(HitlError, match="numeric GitHub issue or PR number"):
        backend_str.notify("Escalation")
    # ...including when it arrives via the context instead of the constructor.
    with pytest.raises(HitlError, match="numeric GitHub issue or PR number"):
        backend = GitHubCommentBackend(client=fake_client, repo="org/repo")
        backend.notify("Escalation", context=HitlContext(issue_id="REC-42"))
    assert len(fake_client.posted_comments) == 1


def test_webhook_backend_payload_carries_string_issue_ids() -> None:
    captured: list[dict[str, Any]] = []

    def fake_http(url: str, *, payload: dict[str, Any], timeout_s: float) -> None:
        captured.append(payload)

    backend = WebhookBackend(webhook_url="https://hooks.example.test/abc", http_call=fake_http)
    backend.notify(
        "Escalated",
        context=HitlContext(workflow="W1", issue_number=None, issue_id="REC-42"),
    )
    ctx = captured[0]["context"]
    assert ctx["issue_number"] is None
    assert ctx["issue_id"] == "REC-42"

    # Numeric contexts keep emitting the int (and issue_id stays None).
    backend.notify("Escalated", context=HitlContext(issue_number=7))
    ctx_num = captured[1]["context"]
    assert ctx_num["issue_number"] == 7
    assert ctx_num["issue_id"] is None


def test_create_hitl_backend_accepts_string_issue_numbers(sample_config: Config) -> None:
    backend = create_hitl_backend(sample_config, backend_override="noop", issue_number="REC-42")
    assert isinstance(backend, NoopBackend)
    backend.notify("msg")
    assert backend.notifications == ["msg"]


def test_create_hitl_backend_issue_id_kwarg_github_comment(sample_config: Config) -> None:
    # Numeric string via `issue_id` reaches the GitHub backend fine.
    backend = create_hitl_backend(sample_config, backend_override="github_comment", issue_id="42")
    assert isinstance(backend, GitHubCommentBackend)
    # Non-numeric identifier still fails closed at resolve time.
    backend_str = create_hitl_backend(
        sample_config, backend_override="github_comment", issue_id="REC-42"
    )
    with pytest.raises(HitlError, match="numeric GitHub issue or PR number"):
        backend_str.notify("Escalation")
