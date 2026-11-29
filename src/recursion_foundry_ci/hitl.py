"""Pluggable Human-in-the-Loop (HITL) module with zero import-time side effects.

Backends:
- `github_comment` (zero-config default): posts notifications/questions on the PR/issue.
- `slack`: Slack Web API (`chat.postMessage`) with thread-reply or 4-char
  confirmation-code matching via `conversations.replies` / `conversations.history`.
- `telegram`: concurrent-safe unconfirmed `getUpdates` polling with `reply_to_message`
  or 4-char one-time confirmation code matching.
- `webhook`: generic JSON POST (Slack, Discord, custom HTTP webhooks).
- `noop`: silent backend for dry-runs and tests.
"""

from __future__ import annotations

import contextlib
import json
import os
import random
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from recursion_foundry_ci.config import Config
from recursion_foundry_ci.github import GitHubClient, UrllibGitHubClient
from recursion_foundry_ci.tracker import _DECIMAL_ISSUE_ID_RE

DEFAULT_QUESTION_TIMEOUT_S = 5400
TELEGRAM_POLL_CYCLE_S = 20
TELEGRAM_RETRY_SLEEP_S = 15
TELEGRAM_SKIP_SLEEP_S = 10
TELEGRAM_CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"  # no I, L, O, U, 0, 1
TELEGRAM_MESSAGE_MAX_CHARS = 4096
SLACK_MESSAGE_MAX_CHARS = 4000
SLACK_POLL_INTERVAL_S = 15
SLACK_RETRY_SLEEP_S = 15
SLACK_PAGE_LIMIT = 200
# Upper bound on conversations.* pagination per poll cycle: Slack pages ~100-200
# messages per response; a flooded channel must not turn one poll into
# unbounded API traffic (each page is still bounded by `oldest=question_ts`).
SLACK_MAX_PAGES = 5
# HTTP statuses that are permanent failures for polling (auth/permission) and
# must surface immediately instead of being retried until the question timeout.
_FATAL_HTTP_CODES = {401, 403, 404}
# Slack Web API answers HTTP 200 with {"ok": false, "error": "..."} for most
# failures, so these string codes (not HTTP statuses) decide fatal vs retryable.
# Auth/token/scope/channel misconfigurations are permanent: retrying them until
# the question timeout would silently mask a broken token or bot setup.
SLACK_FATAL_ERRORS = frozenset(
    {
        "invalid_auth",
        "not_authed",
        "token_revoked",
        "token_expired",
        "account_inactive",
        "missing_scope",
        "not_allowed_token_type",
        "team_access_not_granted",
        "org_login_required",
        "access_denied",
        "ekm_access_denied",
        "enterprise_is_restricted",
        "channel_not_found",
        "not_in_channel",
        "is_archived",
        "method_not_supported_for_channel_type",
    }
)
# Any `ok: false` error code NOT in SLACK_FATAL_ERRORS (e.g. `ratelimited`,
# `internal_error`, `service_unavailable`) is treated as transient and retried
# until the question timeout — an unknown error code must never fail a wait.


class HitlError(RuntimeError):
    """Raised when a HITL backend cannot deliver a message or times out."""


@dataclass(frozen=True)
class HitlContext:
    workflow: str = ""
    run_url: str = ""
    target_url: str = ""
    repo: str = ""
    issue_number: int | None = None
    # String issue identifier (`"REC-42"` for Linear); the GitHub-comment
    # backend requires the numeric form, other backends accept either.
    issue_id: str | None = None

    @classmethod
    def from_env(
        cls,
        *,
        repo: str | None = None,
        issue_number: int | str | None = None,
        target_url: str | None = None,
    ) -> HitlContext:
        workflow = os.environ.get("GITHUB_WORKFLOW", "").strip()
        run_id = os.environ.get("GITHUB_RUN_ID", "").strip()
        server_url = os.environ.get("GITHUB_SERVER_URL", "https://github.com").strip()
        env_repo = (repo or os.environ.get("GITHUB_REPOSITORY", "")).strip()
        run_url = (
            f"{server_url.rstrip('/')}/{env_repo}/actions/runs/{run_id}"
            if run_id and server_url and env_repo
            else ""
        )
        resolved_target = (target_url or os.environ.get("PR_URL", "")).strip()
        normalized_number: int | None = None
        normalized_id: str | None = None
        if issue_number is not None:
            if isinstance(issue_number, int):
                normalized_number = issue_number
            elif isinstance(issue_number, str) and issue_number.strip():
                if _DECIMAL_ISSUE_ID_RE.fullmatch(issue_number.strip()):
                    # Canonical decimal string ("42"): normalize to int so
                    # GitHub-side consumers see the numeric form unchanged.
                    normalized_number = int(issue_number.strip())
                else:
                    # Non-numeric identifier ("REC-42"): keep the string form.
                    normalized_id = issue_number.strip()
        return cls(
            workflow=workflow,
            run_url=run_url,
            target_url=resolved_target,
            repo=env_repo,
            issue_number=normalized_number,
            issue_id=normalized_id,
        )

    def format_lines(self) -> str:
        parts: list[str] = []
        if self.workflow:
            parts.append(f"Workflow: {self.workflow}")
        if self.run_url:
            parts.append(f"Run: {self.run_url}")
        if self.target_url:
            parts.append(f"PR/Issue: {self.target_url}")
        return "\n".join(parts)


@runtime_checkable
class HitlBackend(Protocol):
    def notify(self, message: str, *, context: HitlContext | None = None) -> dict[str, Any]: ...

    def ask(
        self,
        question: str,
        *,
        timeout_s: int = DEFAULT_QUESTION_TIMEOUT_S,
        context: HitlContext | None = None,
    ) -> str: ...


class NoopBackend:
    """Silent backend for dry-runs, local development, and tests."""

    def __init__(self, *, canned_reply: str = "") -> None:
        self.notifications: list[str] = []
        self.questions: list[str] = []
        self._canned_reply = canned_reply

    def notify(self, message: str, *, context: HitlContext | None = None) -> dict[str, Any]:
        self.notifications.append(message)
        return {"backend": "noop", "delivered": True, "message": message}

    def ask(
        self,
        question: str,
        *,
        timeout_s: int = DEFAULT_QUESTION_TIMEOUT_S,
        context: HitlContext | None = None,
    ) -> str:
        self.questions.append(question)
        if self._canned_reply:
            return self._canned_reply
        raise HitlError("NoopBackend does not support interactive ask without a canned_reply")


class GitHubCommentBackend:
    """Zero-config default HITL backend that posts escalation/question comments on an issue/PR."""

    def __init__(
        self,
        client: GitHubClient | None = None,
        *,
        repo: str | None = None,
        issue_number: int | str | None = None,
    ) -> None:
        self._client = client
        self._repo = repo
        self._issue_number = issue_number

    def _resolve_target(self, context: HitlContext | None) -> tuple[GitHubClient, str, int]:
        repo = (
            self._repo
            or (context.repo if context else "")
            or os.environ.get("GITHUB_REPOSITORY", "")
        ).strip()
        raw_issue = (
            self._issue_number
            if self._issue_number is not None
            else (context.issue_number if context else None)
        )
        if raw_issue is None and context is not None and context.issue_id is not None:
            # Context carried a string identifier (e.g. a Linear "REC-42");
            # route it through the same strict numeric validation below so a
            # non-GitHub ID fails closed instead of hitting a wrong endpoint.
            raw_issue = context.issue_id
        issue_num: int | None = None
        if raw_issue is not None:
            if isinstance(raw_issue, int):
                issue_num = raw_issue
            else:
                stripped = str(raw_issue).strip()
                if _DECIMAL_ISSUE_ID_RE.fullmatch(stripped):
                    issue_num = int(stripped)
                else:
                    # GitHub Issues API only addresses numeric issues/PRs; a
                    # Linear identifier ("REC-42") must not silently hit a
                    # wrong (or nonexistent) numeric endpoint.
                    raise HitlError(
                        "GitHubCommentBackend requires a numeric GitHub issue or PR number, "
                        f"got non-numeric issue identifier {stripped!r}"
                    )
        if not repo:
            raise HitlError("GitHubCommentBackend requires a repository (owner/name)")
        if issue_num is None:
            raise HitlError("GitHubCommentBackend requires an issue or PR number")
        client = self._client or UrllibGitHubClient.from_env()
        return client, repo, issue_num

    def notify(self, message: str, *, context: HitlContext | None = None) -> dict[str, Any]:
        client, repo, issue_num = self._resolve_target(context)
        ctx_text = context.format_lines() if context else ""
        body = f"**Agent notification**\n\n{message}"
        if ctx_text:
            body += f"\n\n{ctx_text}"
        comment = client.post_issue_comment(repo, issue_num, body)
        return {
            "backend": "github_comment",
            "delivered": True,
            "repo": repo,
            "issue_number": issue_num,
            "comment_id": comment.get("id"),
        }

    def ask(
        self,
        question: str,
        *,
        timeout_s: int = DEFAULT_QUESTION_TIMEOUT_S,
        context: HitlContext | None = None,
    ) -> str:
        client, repo, issue_num = self._resolve_target(context)
        ctx_text = context.format_lines() if context else ""
        body = (
            "**Agent needs human input**\n\n"
            f"{question}\n\n"
            "_This repository uses the `github_comment` HITL backend, which cannot block for "
            "live replies. Please respond and resume the workflow manually._"
        )
        if ctx_text:
            body += f"\n\n{ctx_text}"
        client.post_issue_comment(repo, issue_num, body)
        raise HitlError(
            "Posted question as a GitHub comment; synchronous reply polling is not supported "
            "by github_comment backend."
        )


def generate_confirmation_code(length: int = 4) -> str:
    """Generate an unambiguous uppercase confirmation code (no I, L, O, U, 0, 1).

    At least one character is always a digit so a generated code can never
    coincide with a natural-language word or acronym (PASS, TEST, ASAP) that
    coincidental channel chatter might start with.
    """
    rng = random.SystemRandom()
    while True:
        code = "".join(rng.choice(TELEGRAM_CODE_ALPHABET) for _ in range(length))
        if any(char.isdigit() for char in code):
            return code


def _extract_code_prefixed_reply(text: str, code: str) -> str | None:
    """Return the reply text if `text` starts with `<CODE> <reply>`, else None.

    Accepts whitespace (space/newline/tab) and light punctuation (`.,:;!?`)
    separators between the code and the reply, with or without a trailing
    space — `ABCD reply`, `ABCD: reply`, `ABCD:reply`, and `ABCD\\nreply` all
    match. A longer token that merely starts with the code (`ABCD12 ...`)
    does not.
    """
    pattern = re.compile(
        rf"^{re.escape(code)}(?:\s*[.,:;!?]*\s+|[.,:;!?]+)(\S.*)$",
        re.IGNORECASE | re.DOTALL,
    )
    match = pattern.match(text.strip())
    return match.group(1).strip() if match else None


def match_telegram_reply(
    message: dict[str, Any],
    *,
    chat_id: str,
    question_message_id: int,
    code: str,
    allowed_user_ids: Sequence[int] | None = None,
) -> str | None:
    """Return reply text if `message` answers the question from `chat_id`, else None.

    Matches either:
    - direct Telegram `reply_to_message.message_id == question_message_id`, OR
    - message text starting with `<CODE> <reply>` (case-insensitive, any whitespace
      or light punctuation separator).

    When `allowed_user_ids` is non-empty, only messages from those Telegram user
    IDs are accepted (chat-level membership alone is not authentication in groups).
    """
    chat = message.get("chat")
    actual_chat_id = str(chat.get("id", "")) if isinstance(chat, dict) else ""
    if actual_chat_id != str(chat_id):
        return None
    if allowed_user_ids:
        sender = message.get("from")
        sender_id = sender.get("id") if isinstance(sender, dict) else None
        if not isinstance(sender_id, int) or sender_id not in allowed_user_ids:
            return None
    text = str(message.get("text") or "").strip()
    if not text:
        return None
    reply_to = message.get("reply_to_message")
    if isinstance(reply_to, dict) and reply_to.get("message_id") == question_message_id:
        return text
    return _extract_code_prefixed_reply(text, code)


def _default_http_json(
    url: str,
    *,
    payload: dict[str, Any] | None = None,
    timeout_s: int = 30,
    headers: dict[str, str] | None = None,
) -> Any:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, method="POST" if data is not None else "GET")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
        raw = resp.read()
    if not raw:
        return {}
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        # Many webhooks (e.g. Slack incoming webhooks) answer plain-text "ok" on
        # success — that is a DELIVERY SUCCESS, not a failure. Return the raw body.
        return {"raw": raw.decode("utf-8", errors="replace")}


class TelegramBackend:
    """Concurrent-safe Telegram Bot API HITL backend (lazy env loading).

    Updates are NEVER confirmed (no `offset` parameter is sent to `getUpdates`) so
    multiple concurrent CI jobs polling the same bot never steal or drop each other's
    replies.
    """

    def __init__(
        self,
        *,
        bot_token: str | None = None,
        chat_id: str | None = None,
        allowed_user_ids: Sequence[int] | None = None,
        api_base_url: str = "https://api.telegram.org",
        http_call: Callable[..., Any] = _default_http_json,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
        code_generator: Callable[[], str] = generate_confirmation_code,
        poll_cycle_s: int = TELEGRAM_POLL_CYCLE_S,
        retry_sleep_s: int = TELEGRAM_RETRY_SLEEP_S,
        skip_sleep_s: int = TELEGRAM_SKIP_SLEEP_S,
    ) -> None:
        self._bot_token = bot_token
        self._chat_id = chat_id
        self._allowed_user_ids: tuple[int, ...] = tuple(allowed_user_ids or ())
        self._api_base_url = api_base_url.rstrip("/")
        self._http_call = http_call
        self._clock = clock
        self._sleep = sleep
        self._code_generator = code_generator
        self._poll_cycle_s = poll_cycle_s
        self._retry_sleep_s = retry_sleep_s
        self._skip_sleep_s = skip_sleep_s

    def _credentials(self) -> tuple[str, str]:
        token = (self._bot_token or os.environ.get("TELEGRAM_BOT_TOKEN", "")).strip()
        chat_id = (self._chat_id or os.environ.get("TELEGRAM_CHAT_ID", "")).strip()
        if not token:
            raise HitlError("Required environment variable TELEGRAM_BOT_TOKEN is not set")
        if not chat_id:
            raise HitlError("Required environment variable TELEGRAM_CHAT_ID is not set")
        return token, chat_id

    def _api(
        self,
        method: str,
        *,
        payload: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        http_timeout: int = 30,
    ) -> dict[str, Any]:
        token, _ = self._credentials()
        url = f"{self._api_base_url}/bot{token}/{method}"
        if params:
            url += "?" + urllib.parse.urlencode(params)
        result = self._http_call(url, payload=payload, timeout_s=http_timeout)
        if not isinstance(result, dict):
            raise HitlError(f"Unexpected Telegram API response for {method}")
        return result

    def _send_message(self, text: str) -> int:
        _, chat_id = self._credentials()
        # Plain text on purpose — no parse_mode so Markdown characters in agent text
        # never trigger HTTP 400 errors. Telegram rejects messages over 4096 chars.
        if len(text) > TELEGRAM_MESSAGE_MAX_CHARS:
            text = text[: TELEGRAM_MESSAGE_MAX_CHARS - 1] + "…"
        result = self._api("sendMessage", payload={"chat_id": chat_id, "text": text})
        try:
            return int(result["result"]["message_id"])
        except (KeyError, TypeError, ValueError) as exc:
            raise HitlError(f"Telegram sendMessage returned malformed result: {result!r}") from exc

    def _get_updates(self, long_poll_timeout: int) -> list[dict[str, Any]]:
        # Deliberately omit `offset` so concurrent runners never consume each other's replies.
        result = self._api(
            "getUpdates",
            params={
                "timeout": long_poll_timeout,
                "allowed_updates": json.dumps(["message"]),
            },
            http_timeout=long_poll_timeout + 10,
        )
        updates = result.get("result", [])
        return updates if isinstance(updates, list) else []

    def notify(self, message: str, *, context: HitlContext | None = None) -> dict[str, Any]:
        ctx_text = context.format_lines() if context else ""
        text = f"Agent notification\n\n{message}"
        if ctx_text:
            text += f"\n\n{ctx_text}"
        try:
            msg_id = self._send_message(text)
        except Exception as exc:
            raise HitlError(f"Failed to send Telegram notification: {exc}") from exc
        return {"backend": "telegram", "delivered": True, "message_id": msg_id}

    def ask(
        self,
        question: str,
        *,
        timeout_s: int = DEFAULT_QUESTION_TIMEOUT_S,
        context: HitlContext | None = None,
    ) -> str:
        _, chat_id = self._credentials()
        code = self._code_generator()
        ctx_text = context.format_lines() if context else ""
        text = (
            "Agent needs input\n\n"
            f"{question}\n\n"
            "How to answer:\n"
            "- reply directly to this message, or\n"
            f"- start your message with the code {code}\n"
        )
        if ctx_text:
            text += f"\n{ctx_text}"

        try:
            question_id = self._send_message(text)
        except Exception as exc:
            raise HitlError(f"Could not send question to Telegram: {exc}") from exc

        deadline = self._clock() + timeout_s
        while True:
            remaining = deadline - self._clock()
            if remaining <= 0:
                break
            poll_timeout = max(1, min(self._poll_cycle_s, int(remaining)))
            try:
                updates = self._get_updates(poll_timeout)
            except urllib.error.HTTPError as exc:
                if exc.code in _FATAL_HTTP_CODES:
                    # Auth/permission failures are permanent: retrying silently for
                    # the full window masks a broken token until the timeout fires.
                    raise HitlError(
                        f"Telegram getUpdates failed permanently (HTTP {exc.code}); "
                        "check TELEGRAM_BOT_TOKEN."
                    ) from exc
                # Transient errors include 409 Conflict from another concurrent poller.
                self._sleep(self._retry_sleep_s)
                continue
            except Exception:
                # Network hiccups etc. — retry until the deadline.
                self._sleep(self._retry_sleep_s)
                continue

            saw_updates = bool(updates)
            for update in updates:
                msg = update.get("message")
                if not isinstance(msg, dict):
                    continue
                reply = match_telegram_reply(
                    msg,
                    chat_id=chat_id,
                    question_message_id=question_id,
                    code=code,
                    allowed_user_ids=self._allowed_user_ids or None,
                )
                if reply is not None:
                    return reply

            if saw_updates:
                self._sleep(self._skip_sleep_s)

        timeout_text = (
            "Agent timed out waiting for input\n\nNo response received. Escalating to needs-human."
        )
        if ctx_text:
            timeout_text += f"\n\n{ctx_text}"
        with contextlib.suppress(Exception):
            self._send_message(timeout_text)
        raise HitlError(f"Timed out after {timeout_s}s waiting for Telegram reply")


class _SlackAPIFatalError(HitlError):
    """Permanent Slack Web API failure (auth/token/scope/channel misconfiguration)."""


class _SlackTransientError(Exception):
    """Internal marker for retryable Slack Web API failures."""


def match_slack_reply(
    message: dict[str, Any],
    *,
    question_ts: str,
    code: str,
    allowed_user_ids: Sequence[str] | None = None,
) -> str | None:
    """Return reply text if `message` answers the Slack question, else None.

    Matches either:
    - any human reply inside the question thread (`thread_ts == question_ts`), OR
    - a top-level channel message starting with `<CODE> <reply>` (case-insensitive,
      light punctuation separator).

    The root question message (`ts == question_ts`), bot messages, deleted-message
    tombstones, and edit-tombstone wrappers never match; human `thread_broadcast`
    replies are accepted. Edited messages are NOT tombstoned by the Web API —
    `conversations.*` returns the normal message object with updated `text` and
    an `edited` metadata field — so edited replies match with no special casing.

    When `allowed_user_ids` is non-empty, only messages from those Slack user IDs
    are accepted (channel membership alone is not authentication).
    """
    ts = str(message.get("ts") or "")
    if not ts or ts == question_ts:
        return None
    if allowed_user_ids:
        user = str(message.get("user") or "")
        if not user or user not in allowed_user_ids:
            return None
    if message.get("bot_id") or message.get("subtype") == "bot_message":
        return None
    # Deleted messages surface as "tombstone" placeholders ("This message was
    # deleted."); edit/delete wrapper shapes ("message_changed"/"message_deleted")
    # are Events-API constructs the Web API does not return, but skipping them
    # defensively costs nothing.
    if message.get("subtype") in {"tombstone", "message_changed", "message_deleted"}:
        return None
    text = str(message.get("text") or "").strip()
    if not text:
        return None
    if str(message.get("thread_ts") or "") == question_ts:
        return text
    return _extract_code_prefixed_reply(text, code)


class SlackBackend:
    """Slack Web API HITL backend (lazy env loading, stdlib HTTP only).

    `notify()` posts via `chat.postMessage`. `ask()` posts the question and
    synchronously polls `conversations.replies` (thread replies) plus
    `conversations.history` (top-level `<CODE> <reply>` fallback), mirroring the
    reply-or-code model used by `TelegramBackend`. Both reads are non-destructive
    (history is never acknowledged/consumed), so concurrent CI jobs polling the
    same channel never steal or drop each other's replies.
    """

    def __init__(
        self,
        *,
        bot_token: str | None = None,
        channel_id: str | None = None,
        allowed_user_ids: Sequence[str] | None = None,
        api_base_url: str = "https://slack.com/api",
        http_call: Callable[..., Any] = _default_http_json,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
        code_generator: Callable[[], str] = generate_confirmation_code,
        poll_interval_s: int = SLACK_POLL_INTERVAL_S,
        retry_sleep_s: int = SLACK_RETRY_SLEEP_S,
    ) -> None:
        self._bot_token = bot_token
        self._channel_id = channel_id
        self._allowed_user_ids: tuple[str, ...] = tuple(allowed_user_ids or ())
        self._api_base_url = api_base_url.rstrip("/")
        self._http_call = http_call
        self._clock = clock
        self._sleep = sleep
        self._code_generator = code_generator
        self._poll_interval_s = poll_interval_s
        self._retry_sleep_s = retry_sleep_s

    def _credentials(self) -> tuple[str, str]:
        token = (self._bot_token or os.environ.get("SLACK_BOT_TOKEN", "")).strip()
        channel_id = (self._channel_id or os.environ.get("SLACK_CHANNEL_ID", "")).strip()
        if not token:
            raise HitlError("Required environment variable SLACK_BOT_TOKEN is not set")
        if not channel_id:
            raise HitlError("Required environment variable SLACK_CHANNEL_ID is not set")
        return token, channel_id

    def _api(
        self,
        method: str,
        *,
        payload: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        http_timeout: int = 30,
    ) -> dict[str, Any]:
        token, _ = self._credentials()
        url = f"{self._api_base_url}/{method}"
        if params:
            url += "?" + urllib.parse.urlencode(params)
        result = self._http_call(
            url,
            payload=payload,
            timeout_s=http_timeout,
            headers={"Authorization": f"Bearer {token}"},
        )
        if not isinstance(result, dict):
            raise _SlackAPIFatalError(f"Unexpected Slack API response for {method}")
        if result.get("ok") is False:
            error = str(result.get("error") or "unknown_error")
            if error in SLACK_FATAL_ERRORS:
                raise _SlackAPIFatalError(
                    f"Slack {method} failed permanently ({error}); check SLACK_BOT_TOKEN, "
                    "SLACK_CHANNEL_ID, and the bot's OAuth scopes / channel invitation."
                )
            raise _SlackTransientError(f"Slack {method} error: {error}")
        return result

    def _paginate_conversations(self, method: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        """Collect all pages of a `conversations.*` method, following cursors.

        Slack returns ~100-200 messages per page; without cursor-following, a
        busy channel pushes early code-prefixed replies off the newest page
        permanently (they would only reappear via `oldest`-bounded pages we
        never fetch). Page count is bounded to keep one poll cycle cheap even
        under a message flood; every page still respects the caller's
        `oldest=question_ts` bound.
        """
        messages: list[dict[str, Any]] = []
        cursor = ""
        for _page in range(SLACK_MAX_PAGES):
            page_params = dict(params)
            page_params["limit"] = SLACK_PAGE_LIMIT
            if cursor:
                page_params["cursor"] = cursor
            result = self._api(method, params=page_params)
            page = result.get("messages")
            if isinstance(page, list):
                messages.extend(msg for msg in page if isinstance(msg, dict))
            metadata = result.get("response_metadata")
            next_cursor = (
                str(metadata.get("next_cursor") or "") if isinstance(metadata, dict) else ""
            )
            if not result.get("has_more") or not next_cursor:
                break
            cursor = next_cursor
        return messages

    def _poll_messages(self, channel_id: str, question_ts: str) -> list[dict[str, Any]]:
        """Fetch thread replies + channel history for one poll cycle.

        `conversations.replies` is chronological (including the root message,
        filtered by `match_slack_reply`); `conversations.history` is newest-first,
        so it is reversed before scanning. Thread replies are checked before
        channel-code replies.
        """
        replies = self._paginate_conversations(
            "conversations.replies",
            params={"channel": channel_id, "ts": question_ts, "oldest": question_ts},
        )
        history = self._paginate_conversations(
            "conversations.history",
            params={"channel": channel_id, "oldest": question_ts},
        )
        messages: list[dict[str, Any]] = list(replies)
        messages.extend(reversed(history))
        return messages

    def _send_message(self, text: str, *, thread_ts: str | None = None) -> str:
        _, channel_id = self._credentials()
        # Plain text on purpose — no mrkdwn parsing hazards on arbitrary agent
        # output. Slack rejects messages over ~40k chars; we cap far lower so
        # Slack never auto-splits a single logical notification into pieces.
        if len(text) > SLACK_MESSAGE_MAX_CHARS:
            text = text[: SLACK_MESSAGE_MAX_CHARS - 1] + "…"
        payload: dict[str, Any] = {"channel": channel_id, "text": text}
        if thread_ts:
            payload["thread_ts"] = thread_ts
        result = self._api("chat.postMessage", payload=payload)
        message = result.get("message")
        ts = str(result.get("ts") or (message.get("ts") if isinstance(message, dict) else "") or "")
        if not ts:
            raise HitlError(f"Slack chat.postMessage returned malformed result: {result!r}")
        return ts

    def notify(self, message: str, *, context: HitlContext | None = None) -> dict[str, Any]:
        ctx_text = context.format_lines() if context else ""
        text = f"Agent notification\n\n{message}"
        if ctx_text:
            text += f"\n\n{ctx_text}"
        try:
            _, channel_id = self._credentials()
            ts = self._send_message(text)
        except _SlackAPIFatalError:
            raise
        except Exception as exc:
            raise HitlError(f"Failed to send Slack notification: {exc}") from exc
        return {"backend": "slack", "delivered": True, "channel": channel_id, "ts": ts}

    def ask(
        self,
        question: str,
        *,
        timeout_s: int = DEFAULT_QUESTION_TIMEOUT_S,
        context: HitlContext | None = None,
    ) -> str:
        _, channel_id = self._credentials()
        if not self._allowed_user_ids:
            # Fail-open notice (matches the threat model's "spoofed human
            # approvals" risk for HITL credentials): with no allowlist, any
            # channel member can answer. The confirmation code is not
            # authentication — it is printed in the question itself, so it only
            # disambiguates concurrent jobs. stderr keeps `validate-config`
            # JSON output (parsed by CI) clean.
            print(
                "WARNING: [hitl].slack_allowed_user_ids is empty; ANY channel member "
                "can answer hitl-ask questions. Set it in .agentic-ci.toml to restrict "
                "responders to specific Slack member IDs.",
                file=sys.stderr,
            )
        code = self._code_generator()
        ctx_text = context.format_lines() if context else ""
        text = (
            "Agent needs input\n\n"
            f"{question}\n\n"
            "How to answer:\n"
            "- reply in this thread, or\n"
            f"- post a message in the channel starting with the code {code}\n"
        )
        if ctx_text:
            text += f"\n{ctx_text}"

        try:
            question_ts = self._send_message(text)
        except Exception as exc:
            raise HitlError(f"Could not send question to Slack: {exc}") from exc

        deadline = self._clock() + timeout_s
        while True:
            remaining = deadline - self._clock()
            if remaining <= 0:
                break
            try:
                messages = self._poll_messages(channel_id, question_ts)
            except urllib.error.HTTPError as exc:
                if exc.code == 429:
                    # Slack rate limiting: honor Retry-After (seconds), clamped to
                    # the remaining question window.
                    retry_after = 1.0
                    with contextlib.suppress(TypeError, ValueError):
                        retry_after = max(1.0, float(exc.headers.get("Retry-After", "1")))
                    self._sleep(min(retry_after, max(1.0, remaining)))
                    continue
                if exc.code in _FATAL_HTTP_CODES:
                    # Auth/permission failures are permanent: retrying silently for
                    # the full window masks a broken token until the timeout fires.
                    raise HitlError(
                        f"Slack conversations polling failed permanently (HTTP {exc.code}); "
                        "check SLACK_BOT_TOKEN / SLACK_CHANNEL_ID."
                    ) from exc
                self._sleep(min(self._retry_sleep_s, max(1.0, remaining)))
                continue
            except _SlackAPIFatalError:
                raise
            except _SlackTransientError:
                # Retryable Slack API errors (ratelimited, internal_error, ...).
                self._sleep(min(self._retry_sleep_s, max(1.0, remaining)))
                continue
            except Exception:
                # Network hiccups etc. — retry until the deadline.
                self._sleep(min(self._retry_sleep_s, max(1.0, remaining)))
                continue

            for msg in messages:
                reply = match_slack_reply(
                    msg,
                    question_ts=question_ts,
                    code=code,
                    allowed_user_ids=self._allowed_user_ids or None,
                )
                if reply is not None:
                    return reply

            self._sleep(min(self._poll_interval_s, max(1.0, remaining)))

        timeout_text = (
            "Agent timed out waiting for input\n\nNo response received. Escalating to needs-human."
        )
        if ctx_text:
            timeout_text += f"\n\n{ctx_text}"
        with contextlib.suppress(Exception):
            self._send_message(timeout_text, thread_ts=question_ts)
        raise HitlError(f"Timed out after {timeout_s}s waiting for Slack reply")


class WebhookBackend:
    """Generic JSON POST webhook backend (compatible with Slack/Discord/custom endpoints)."""

    def __init__(
        self,
        *,
        webhook_url: str | None = None,
        http_call: Callable[..., Any] = _default_http_json,
        timeout_s: int = 30,
    ) -> None:
        self._webhook_url = webhook_url
        self._http_call = http_call
        self._timeout_s = timeout_s

    def _resolve_url(self) -> str:
        url = (self._webhook_url or os.environ.get("HITL_WEBHOOK_URL", "")).strip()
        if not url:
            raise HitlError("Required environment variable HITL_WEBHOOK_URL is not set")
        return url

    def notify(self, message: str, *, context: HitlContext | None = None) -> dict[str, Any]:
        url = self._resolve_url()
        ctx_text = context.format_lines() if context else ""
        full_text = f"{message}\n\n{ctx_text}" if ctx_text else message
        payload = {
            "text": full_text,
            "content": full_text,
            "event": "notification",
            "message": message,
            "context": {
                "workflow": context.workflow if context else "",
                "run_url": context.run_url if context else "",
                "target_url": context.target_url if context else "",
                "repo": context.repo if context else "",
                "issue_number": context.issue_number if context else None,
                "issue_id": context.issue_id if context else None,
            },
        }
        try:
            self._http_call(url, payload=payload, timeout_s=self._timeout_s)
        except Exception as exc:
            raise HitlError(f"Webhook notification failed: {exc}") from exc
        return {"backend": "webhook", "delivered": True}

    def ask(
        self,
        question: str,
        *,
        timeout_s: int = DEFAULT_QUESTION_TIMEOUT_S,
        context: HitlContext | None = None,
    ) -> str:
        self.notify(f"Agent needs input: {question}", context=context)
        raise HitlError(
            "Sent question via webhook; synchronous reply polling is not supported by webhook backend."
        )


def create_hitl_backend(
    config: Config,
    *,
    backend_override: str | None = None,
    github_client: GitHubClient | None = None,
    repo: str | None = None,
    issue_number: int | str | None = None,
    issue_id: str | None = None,
) -> HitlBackend:
    """Factory that constructs the configured HITL backend without side effects."""
    name = (backend_override or config.hitl.backend).strip()
    if name == "github_comment":
        if issue_number is None and issue_id is not None:
            # `issue_id` accepts string identifiers; the backend validates the
            # numeric form itself (a Linear "REC-42" fails closed there).
            issue_number = issue_id
        return GitHubCommentBackend(client=github_client, repo=repo, issue_number=issue_number)
    if name == "slack":
        return SlackBackend(allowed_user_ids=config.hitl.slack_allowed_user_ids)
    if name == "telegram":
        return TelegramBackend(allowed_user_ids=config.hitl.telegram_allowed_user_ids)
    if name == "webhook":
        return WebhookBackend()
    if name == "noop":
        return NoopBackend()
    raise HitlError(f"Unsupported HITL backend: {name!r}")
