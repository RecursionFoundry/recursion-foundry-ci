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
        [sys.executable, "-c", "import recursion_foundry_ci.hitl as h; assert hasattr(h, 'TelegramBackend')"],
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
                return {"ok": True, "result": [{"update_id": 1, "message": {"chat": {"id": 999}, "text": "unrelated"}}]}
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
