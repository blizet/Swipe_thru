"""Telegram Bot API client — the package's single network boundary.

Sync httpx (house style: the ledger and stores are sync, async routes wrap
with ``asyncio.to_thread``). ``trust_env=False`` bypasses system proxies for
the same reason the ledger does. The ``transport`` seam exists for tests:
they inject ``httpx.MockTransport`` and no socket is ever opened.

Every method returns the decoded envelope ``{"ok": bool, "result": ...}``;
callers decide what a ``ok=false`` means (dispatch marks the row failed, the
webhook handler logs). A non-200 HTTP status or a transport error raises —
dispatch catches at its own boundary and never propagates into trading code.
"""
from __future__ import annotations

import logging
import threading
from typing import Any

import httpx

from notify import config

logger = logging.getLogger(__name__)

API_BASE = "https://api.telegram.org"


class TelegramClient:
    def __init__(self, token: str, *, transport: httpx.BaseTransport | None = None) -> None:
        self._base = f"{API_BASE}/bot{token}"
        self._client = httpx.Client(timeout=15.0, trust_env=False, transport=transport)

    def close(self) -> None:
        self._client.close()

    def call(self, method: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        res = self._client.post(f"{self._base}/{method}", json=payload or {})
        res.raise_for_status()
        data = res.json()
        return data if isinstance(data, dict) else {"ok": False, "result": data}

    def send_message(
        self,
        chat_id: int,
        text: str,
        *,
        parse_mode: str = "HTML",
        reply_markup: dict[str, Any] | None = None,
        disable_web_page_preview: bool = True,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "chat_id": int(chat_id),
            "text": text,
            "parse_mode": parse_mode,
            "disable_web_page_preview": disable_web_page_preview,
        }
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        return self.call("sendMessage", payload)

    def edit_message_text(
        self,
        chat_id: int,
        message_id: int,
        text: str,
        *,
        parse_mode: str = "HTML",
        reply_markup: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "chat_id": int(chat_id),
            "message_id": int(message_id),
            "text": text,
            "parse_mode": parse_mode,
            "disable_web_page_preview": True,
        }
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        return self.call("editMessageText", payload)

    def answer_callback_query(
        self, callback_query_id: str, *, text: str | None = None
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"callback_query_id": callback_query_id}
        if text:
            payload["text"] = text
        return self.call("answerCallbackQuery", payload)

    def set_webhook(
        self,
        url: str,
        *,
        secret_token: str,
        allowed_updates: list[str] | None = None,
        drop_pending_updates: bool = False,
    ) -> dict[str, Any]:
        return self.call(
            "setWebhook",
            {
                "url": url,
                "secret_token": secret_token,
                "allowed_updates": allowed_updates or ["message", "callback_query"],
                "drop_pending_updates": drop_pending_updates,
            },
        )

    def get_webhook_info(self) -> dict[str, Any]:
        return self.call("getWebhookInfo")

    def get_me(self) -> dict[str, Any]:
        return self.call("getMe")


_client: TelegramClient | None = None
_client_lock = threading.Lock()


def get_client() -> TelegramClient | None:
    """Process-wide client, or None when the bot token is unset (feature off)."""
    token = config.bot_token()
    if not token:
        return None
    global _client
    with _client_lock:
        if _client is None:
            _client = TelegramClient(token)
        return _client
