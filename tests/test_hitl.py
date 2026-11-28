"""Tests for pluggable HITL backends (zero import-time side effects, Telegram concurrency, etc.)."""

from __future__ import annotations

import sys
from typing import Any

import pytest

from recursion_foundry_ci.config import Config
from recursion_foundry_ci.hitl import (
    GitHubCommentBackend,
    HitlContext,
    HitlError,
    NoopBackend,
    TelegramBackend,
    WebhookBackend,
    create_hitl_backend,
    match_telegram_reply,
)
from tests.conftest import FakeGitHubClient


def test_hitl_module_has_zero_import_time_side_effects(monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess

    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    monkeypatch.delenv("HITL_WEBHOOK_URL", raising=False)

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
