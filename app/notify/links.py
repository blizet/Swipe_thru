"""Telegram chat ↔ Conduence account linking.

The flow: the authenticated web app calls ``POST /api/telegram/link``, which
mints a single-use short-TTL code and returns a ``t.me/<bot>?start=<code>``
deep link. The owner taps it, the bot's webhook receives ``/start <code>``,
``redeem_code`` trades the code for the user_id, and ``link`` binds the chat.
One chat serves one account and one account has one chat (chat_id PK, user_id
unique); re-linking replaces the previous row on either side.

Dual store like ``activity``: Supabase in production, JSON file locally.
"""
from __future__ import annotations

import json
import logging
import os
import secrets
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Protocol

import httpx

from core.paths import data_dir
from core.utc_clock import format_utc_timestamp

logger = logging.getLogger(__name__)

_DATA_DIR = data_dir("notify")

CODE_TTL_SECONDS = 600
_CODE_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"  # no look-alikes, URL-safe


def new_link_code() -> str:
    """8 chars from an unambiguous alphabet — Telegram start payloads allow
    ``A-Za-z0-9_-``, and this stays inside that while avoiding l/1/O/0."""
    return "".join(secrets.choice(_CODE_ALPHABET) for _ in range(8))


def code_expiry_iso(now: datetime | None = None) -> str:
    """Expiry for a freshly minted code (UTC, ``...Z``)."""
    instant = (now or datetime.now(timezone.utc)) + timedelta(seconds=CODE_TTL_SECONDS)
    return instant.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _httpx_client(**kwargs: Any) -> httpx.Client:
    kwargs.setdefault("timeout", 15.0)
    kwargs.setdefault("trust_env", False)
    return httpx.Client(**kwargs)


class LinkStore(Protocol):
    def create_code(self, user_id: str, code: str, *, expires_at: str) -> None: ...

    def redeem_code(self, code: str, chat_id: int, *, now_iso: str) -> str | None:
        """Return the user_id the code was minted for, or None when the code is
        unknown, expired, or already redeemed. Redeeming marks the row."""

    def link(self, chat_id: int, user_id: str) -> None: ...

    def unlink_user(self, user_id: str) -> bool: ...

    def unlink_chat(self, chat_id: int) -> bool: ...

    def user_for_chat(self, chat_id: int) -> str | None: ...

    def chat_for_user(self, user_id: str) -> int | None: ...

    def link_info(self, user_id: str) -> dict[str, Any] | None:
        """``{chat_id, created_at}`` for the linked chat, else None."""


class SupabaseLinkStore:
    """Telegram linking stored on the 1-row-per-user ``user_profiles``.

    db_updation.md: instead of restoring telegram_links/telegram_link_codes,
    the 1:1 link lives in four columns on user_profiles
    (telegram_chat_id / telegram_linked_at / telegram_link_code /
    telegram_link_code_expires_at), each with a partial unique index.
    """

    def __init__(self, url: str, service_key: str) -> None:
        base = url.rstrip("/")
        self._profiles = f"{base}/rest/v1/user_profiles"
        self._headers = {
            "apikey": service_key,
            "Authorization": f"Bearer {service_key}",
            "Content-Type": "application/json",
        }

    def create_code(self, user_id: str, code: str, *, expires_at: str) -> None:
        with _httpx_client() as client:
            res = client.patch(
                self._profiles,
                headers=self._headers,
                params={"user_id": f"eq.{user_id}"},
                json={
                    "telegram_link_code": code,
                    "telegram_link_code_expires_at": expires_at,
                },
            )
        if res.status_code >= 400:
            raise RuntimeError(
                f"user_profiles link-code write failed: {res.status_code} {res.text[:300]}"
            )

    def redeem_code(self, code: str, chat_id: int, *, now_iso: str) -> str | None:
        with _httpx_client() as client:
            res = client.get(
                self._profiles,
                headers=self._headers,
                params={
                    "telegram_link_code": f"eq.{code}",
                    "select": "user_id,telegram_chat_id,telegram_link_code_expires_at",
                    "limit": "1",
                },
            )
            if res.status_code >= 400:
                raise RuntimeError(
                    f"user_profiles link-code read failed: {res.status_code} {res.text[:300]}"
                )
            rows = res.json() or []
            if not rows:
                return None
            row = rows[0]
            if row.get("telegram_chat_id"):
                return None
            if str(row.get("telegram_link_code_expires_at") or "") < now_iso:
                return None
            user_id = str(row.get("user_id") or "")
            if not user_id:
                return None
            # Guarded on telegram_chat_id IS NULL with return=representation:
            # an empty body means another replica redeemed the same code
            # between the GET and here. One round trip decides the race.
            mark = client.patch(
                self._profiles,
                headers={**self._headers, "Prefer": "return=representation"},
                params={
                    "telegram_link_code": f"eq.{code}",
                    "telegram_chat_id": "is.null",
                },
                json={
                    "telegram_chat_id": int(chat_id),
                    "telegram_linked_at": now_iso,
                    "telegram_link_code": None,
                    "telegram_link_code_expires_at": None,
                },
            )
        if mark.status_code >= 400:
            raise RuntimeError(
                f"user_profiles link redeem failed: {mark.status_code} {mark.text[:300]}"
            )
        if not (mark.json() or []):
            return None
        return user_id

    def link(self, chat_id: int, user_id: str) -> None:
        # 1:1 in both directions, now on one row per side: clear the chat's
        # old owner first, then stamp this row (the user-side unique index
        # means the caller must have unlinked the account's old chat first;
        # the bot flow deletes the old link above this call).
        params: dict[str, str] = {}
        with _httpx_client() as client:
            if chat_id:
                clear = client.patch(
                    self._profiles,
                    headers=self._headers,
                    params={"telegram_chat_id": f"eq.{int(chat_id)}"},
                    json={"telegram_chat_id": None, "telegram_linked_at": None},
                )
                if clear.status_code >= 400:
                    raise RuntimeError(
                        f"user_profiles chat-clear failed: {clear.status_code} {clear.text[:300]}"
                    )
            res = client.patch(
                self._profiles,
                headers=self._headers,
                params={"user_id": f"eq.{user_id}"},
                json={
                    "telegram_chat_id": int(chat_id),
                    "telegram_linked_at": format_utc_timestamp(),
                    "telegram_link_code": None,
                    "telegram_link_code_expires_at": None,
                },
            )
        if res.status_code >= 400:
            raise RuntimeError(
                f"user_profiles link failed: {res.status_code} {res.text[:300]}"
            )

    def unlink_user(self, user_id: str) -> bool:
        return self._clear_link({"user_id": f"eq.{user_id}"})

    def unlink_chat(self, chat_id: int) -> bool:
        return self._clear_link({"telegram_chat_id": f"eq.{int(chat_id)}"})

    def _clear_link(self, params: dict[str, str]) -> bool:
        with _httpx_client() as client:
            res = client.patch(
                self._profiles,
                headers={**self._headers, "Prefer": "return=representation"},
                params=params,
                json={"telegram_chat_id": None, "telegram_linked_at": None},
            )
        if res.status_code >= 400:
            raise RuntimeError(
                f"user_profiles unlink failed: {res.status_code} {res.text[:300]}"
            )
        return bool(res.json())

    def user_for_chat(self, chat_id: int) -> str | None:
        rows = self._get_profiles({"telegram_chat_id": f"eq.{int(chat_id)}"})
        return str(rows[0].get("user_id")) if rows else None

    def chat_for_user(self, user_id: str) -> int | None:
        rows = self._get_profiles({"user_id": f"eq.{user_id}"})
        value = rows[0].get("telegram_chat_id") if rows else None
        return int(value) if value else None

    def link_info(self, user_id: str) -> dict[str, Any] | None:
        rows = self._get_profiles({"user_id": f"eq.{user_id}"})
        if not rows:
            return None
        chat_id = rows[0].get("telegram_chat_id")
        if not chat_id:
            return None
        return {
            "chat_id": int(chat_id),
            "created_at": str(rows[0].get("telegram_linked_at") or ""),
        }

    def _get_profiles(self, params: dict[str, str]) -> list[dict[str, Any]]:
        with _httpx_client() as client:
            res = client.get(
                self._profiles,
                headers=self._headers,
                params={
                    **params,
                    "select": "user_id,telegram_chat_id,telegram_linked_at,"
                    "telegram_link_code,telegram_link_code_expires_at",
                    "limit": "1",
                },
            )
        if res.status_code >= 400:
            raise RuntimeError(
                f"user_profiles read failed: {res.status_code} {res.text[:300]}"
            )
        return [r for r in (res.json() or []) if isinstance(r, dict)]


class JsonFileLinkStore:
    """Local-dev mirror: one JSON document holding links and codes."""

    def __init__(self, root: Path = _DATA_DIR) -> None:
        self._root = root
        self._path = root / "telegram_links.json"
        self._lock = threading.Lock()

    def _read(self) -> dict[str, list[dict[str, Any]]]:
        if not self._path.exists():
            return {"links": [], "codes": []}
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            logger.warning("telegram links read failed: %s", exc)
            return {"links": [], "codes": []}
        if not isinstance(raw, dict):
            return {"links": [], "codes": []}
        raw.setdefault("links", [])
        raw.setdefault("codes", [])
        return raw

    def _write(self, doc: dict[str, list[dict[str, Any]]]) -> None:
        self._root.mkdir(parents=True, exist_ok=True)
        self._path.write_text(
            json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    def create_code(self, user_id: str, code: str, *, expires_at: str) -> None:
        with self._lock:
            doc = self._read()
            doc["codes"] = [c for c in doc["codes"] if str(c.get("code")) != code]
            doc["codes"].append(
                {
                    "code": code,
                    "user_id": user_id,
                    "created_at": format_utc_timestamp(),
                    "expires_at": expires_at,
                }
            )
            self._write(doc)

    def redeem_code(self, code: str, chat_id: int, *, now_iso: str) -> str | None:
        with self._lock:
            doc = self._read()
            for row in doc["codes"]:
                if str(row.get("code")) != code:
                    continue
                if row.get("redeemed_at") or str(row.get("expires_at") or "") < now_iso:
                    return None
                row["redeemed_at"] = now_iso
                row["redeemed_chat_id"] = int(chat_id)
                self._write(doc)
                return str(row.get("user_id") or "") or None
            return None

    def link(self, chat_id: int, user_id: str) -> None:
        with self._lock:
            doc = self._read()
            doc["links"] = [
                link
                for link in doc["links"]
                if str(link.get("user_id")) != user_id
                and int(link.get("chat_id") or 0) != int(chat_id)
            ]
            doc["links"].append(
                {
                    "chat_id": int(chat_id),
                    "user_id": user_id,
                    "created_at": format_utc_timestamp(),
                }
            )
            self._write(doc)

    def unlink_user(self, user_id: str) -> bool:
        with self._lock:
            doc = self._read()
            kept = [l for l in doc["links"] if str(l.get("user_id")) != user_id]
            removed = len(kept) != len(doc["links"])
            doc["links"] = kept
            self._write(doc)
            return removed

    def unlink_chat(self, chat_id: int) -> bool:
        with self._lock:
            doc = self._read()
            kept = [l for l in doc["links"] if int(l.get("chat_id") or 0) != int(chat_id)]
            removed = len(kept) != len(doc["links"])
            doc["links"] = kept
            self._write(doc)
            return removed

    def user_for_chat(self, chat_id: int) -> str | None:
        for link in self._read()["links"]:
            if int(link.get("chat_id") or 0) == int(chat_id):
                return str(link.get("user_id"))
        return None

    def chat_for_user(self, user_id: str) -> int | None:
        for link in self._read()["links"]:
            if str(link.get("user_id")) == user_id:
                return int(link.get("chat_id"))
        return None

    def link_info(self, user_id: str) -> dict[str, Any] | None:
        for link in self._read()["links"]:
            if str(link.get("user_id")) == user_id:
                return {
                    "chat_id": int(link.get("chat_id")),
                    "created_at": str(link.get("created_at") or ""),
                }
        return None


_store: LinkStore | None = None
_store_lock = threading.Lock()


def get_link_store() -> LinkStore:
    global _store
    with _store_lock:
        if _store is None:
            url = (os.getenv("SUPABASE_URL") or "").strip()
            service_key = (os.getenv("SUPABASE_SERVICE_ROLE_KEY") or "").strip()
            if url and service_key:
                _store = SupabaseLinkStore(url, service_key)
            else:
                _store = JsonFileLinkStore()
        return _store
