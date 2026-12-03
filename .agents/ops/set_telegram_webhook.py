"""Register (or verify) the Conduence Telegram bot webhook.

Idempotent: when ``getWebhookInfo`` already reports the target URL, this is a
no-op report. Otherwise it calls ``setWebhook`` with our own
``TELEGRAM_WEBHOOK_SECRET`` as ``secret_token`` — Telegram echoes that secret
in a header on every delivery, and the control-plane route rejects anything
that does not carry it. Never prints the token or the secret.

Env (root .env or exported):
    TELEGRAM_BOT_TOKEN      from @BotFather (/newbot, /mybots)
    TELEGRAM_WEBHOOK_SECRET self-generated (openssl rand -hex 32)

Usage:
    python .agents/ops/set_telegram_webhook.py --url https://<control-plane-domain>
    python .agents/ops/set_telegram_webhook.py --url https://<domain> --dry-run
    python .agents/ops/set_telegram_webhook.py --url https://<domain> --drop-pending
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

import httpx
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[2]
load_dotenv(ROOT / ".env", override=True)

WEBHOOK_PATH = "/api/telegram/webhook"
ALLOWED_UPDATES = ["message", "callback_query"]

BOT_COMMANDS = [
    {"command": "activity", "description": "Latest 10 events"},
    {"command": "triggers", "description": "Latest 10 events; tap a trigger for all of its events"},
    {"command": "trades", "description": "Coming soon"},
    {"command": "help", "description": "Every command the bot answers"},
]


def _env(name: str) -> str:
    return (os.getenv(name) or "").strip()


def _call(token: str, method: str, payload: dict | None = None) -> dict:
    with httpx.Client(timeout=30.0, trust_env=False) as client:
        res = client.post(f"https://api.telegram.org/bot{token}/{method}", json=payload or {})
    res.raise_for_status()
    data = res.json()
    if not isinstance(data, dict) or not data.get("ok"):
        raise RuntimeError(f"{method} failed: {str(data)[:300]}")
    return data


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--url",
        required=True,
        help="Public base URL of the control plane, e.g. https://api.example.com",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the current webhook state and the planned call; send nothing.",
    )
    parser.add_argument(
        "--drop-pending",
        action="store_true",
        help="Discard undelivered updates queued before this registration.",
    )
    args = parser.parse_args()

    token = _env("TELEGRAM_BOT_TOKEN")
    secret = _env("TELEGRAM_WEBHOOK_SECRET")
    if not token:
        print("TELEGRAM_BOT_TOKEN is not set (get it from @BotFather).", file=sys.stderr)
        return 2
    if not secret:
        print(
            "TELEGRAM_WEBHOOK_SECRET is not set (generate one: openssl rand -hex 32). "
            "The control plane rejects webhook deliveries without it.",
            file=sys.stderr,
        )
        return 2

    target = args.url.rstrip("/") + WEBHOOK_PATH
    info = _call(token, "getWebhookInfo").get("result") or {}
    current = str(info.get("url") or "")
    print(f"target webhook : {target}")
    print(f"current webhook: {current or '(none)'}")
    print(f"pending updates: {info.get('pending_update_count', 0)}")
    last_error = str(info.get("last_error_message") or "")
    if last_error:
        print(f"last error     : {last_error}")

    commands = [c["command"] for c in BOT_COMMANDS]
    if current == target:
        if args.dry_run:
            print(f"dry run: already registered; would refresh bot commands to {commands}")
            return 0
        print(f"already registered — refreshing bot commands to {commands}.")
        _call(token, "setMyCommands", {"commands": BOT_COMMANDS})
        return 0

    if args.dry_run:
        print(
            "dry run: would call setWebhook(url=target, secret_token=<redacted>, "
            f"allowed_updates={ALLOWED_UPDATES}, drop_pending_updates={args.drop_pending})"
        )
        return 0

    _call(
        token,
        "setWebhook",
        {
            "url": target,
            "secret_token": secret,
            "allowed_updates": ALLOWED_UPDATES,
            "drop_pending_updates": bool(args.drop_pending),
        },
    )
    _call(token, "setMyCommands", {"commands": BOT_COMMANDS})
    after = _call(token, "getWebhookInfo").get("result") or {}
    print(f"registered     : {after.get('url')}")
    if str(after.get("last_error_message") or ""):
        print(f"last error     : {after.get('last_error_message')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
