"""Telegram bot configuration, read from the environment.

Three values, all set on the control-plane service and in local
``.env``:

* ``TELEGRAM_BOT_TOKEN`` — issued by @BotFather when the bot is created
  (``/newbot``); re-viewable via ``/mybots``. The only Telegram-issued
  credential. Its presence is the feature's on-switch.
* ``TELEGRAM_WEBHOOK_SECRET`` — ours, not Telegram's: a self-generated random
  string (``openssl rand -hex 32``) passed to ``setWebhook(secret_token=...)``.
  Telegram echoes it in the ``X-Telegram-Bot-Api-Secret-Token`` header of every
  webhook call, and that echo is the webhook route's only authentication.
* ``TELEGRAM_BOT_USERNAME`` — the ``@...bot`` username, for ``t.me`` deep links.
"""
from __future__ import annotations

import os

BOT_TOKEN_ENV = "TELEGRAM_BOT_TOKEN"
WEBHOOK_SECRET_ENV = "TELEGRAM_WEBHOOK_SECRET"
BOT_USERNAME_ENV = "TELEGRAM_BOT_USERNAME"

WEBHOOK_SECRET_HEADER = "x-telegram-bot-api-secret-token"


def bot_token() -> str:
    return (os.getenv(BOT_TOKEN_ENV) or "").strip()


def webhook_secret() -> str:
    return (os.getenv(WEBHOOK_SECRET_ENV) or "").strip()


def bot_username() -> str:
    return (os.getenv(BOT_USERNAME_ENV) or "").strip().lstrip("@")


def enabled() -> bool:
    """The feature is armed iff a bot token exists. Every send entry point
    checks this first and no-ops when unset, so the package is inert by
    default. The one exception is a trigger receipt: its outbox row is the
    trigger's event record, so it is stored and marked skipped."""
    return bool(bot_token())
