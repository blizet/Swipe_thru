"""``notification_outbox`` storage: the lifecycle log behind notifications.

One table, three jobs: its primary key is the replica-safe notification
de-dupe (insert wins the right to send), its rows are the bot's ``/activity``
feed, and ``delivery_status`` is the send audit (``sent`` / ``skipped`` when
the owner has no linked chat / ``failed`` when Telegram refused).

db_updation.md: the Supabase store writes the v2 ``notification_outbox``
table, mapping the legacy position_activity row shape back and forth so
dispatch de-dupe and the bot history command are unchanged.

Dual store, same shape as ``agents.store``: Supabase when
``SUPABASE_URL`` + ``SUPABASE_SERVICE_ROLE_KEY`` are set, a JSON file under
``data/notify`` otherwise so local dev keeps working. Sync httpx throughout —
callers in async routes wrap with ``asyncio.to_thread``, exactly like the
ledger.
"""
from __future__ import annotations

import json
import logging
import os
import threading
from pathlib import Path
from typing import Any, Protocol

import httpx

from core.paths import data_dir
from core.utc_clock import format_utc_timestamp

logger = logging.getLogger(__name__)

_DATA_DIR = data_dir("notify")

NOTIFY_PENDING = "pending"
NOTIFY_SENT = "sent"
NOTIFY_SKIPPED = "skipped"
NOTIFY_FAILED = "failed"


def _httpx_client(**kwargs: Any) -> httpx.Client:
    """Bypass env proxies — same reason as ``ledger._httpx_client``."""
    kwargs.setdefault("timeout", 15.0)
    kwargs.setdefault("trust_env", False)
    return httpx.Client(**kwargs)


class PositionActivityStore(Protocol):
    def insert(self, row: dict[str, Any]) -> bool:
        """True iff this row was inserted. False means the activity_id already
        existed — the caller lost the de-dupe race and must not send."""

    def mark_notified(self, activity_id: str, *, status: str) -> None: ...

    def list_recent(
        self,
        user_id: str,
        *,
        limit: int = 15,
        before: str = "",
        event_types: tuple[str, ...] = (),
        trigger_id: str = "",
    ) -> list[dict[str, Any]]:
        """Newest-first rows; ``before`` is an exclusive created_at cursor.

        ``event_types`` filters server-side when given (e.g. the bot's
        Triggers view asks for ``("triggered",)``); empty means every row.
        ``trigger_id`` keeps one trigger's rows, also server-side, so a quiet
        trigger is never paged out by busier ones.
        """


_OUTBOX = "notification_outbox"

#: Legacy row keys that are not columns on notification_outbox; they travel in
#: ``detail`` jsonb and are unpacked again on read so callers (the Telegram
#: history command, dispatch de-dupe) keep the old row shape.
_DETAIL_KEYS = (
    "agent_name",
    "title",
    "market_url",
    "trading_mode",
    "side",
    "price",
    "stake_usd",
    "pnl_usd",
    "pnl_pct",
    "run_id",
    "trigger_id",
)


def _to_outbox_row(row: dict[str, Any]) -> dict[str, Any]:
    """Map a legacy position_activity row onto the notification_outbox shape."""
    detail = dict(row.get("detail") or {})
    for key in _DETAIL_KEYS:
        if key in row and row[key] not in (None, ""):
            detail[key] = row[key]
    return {
        "notification_id": str(row.get("activity_id") or ""),
        "user_id": str(row.get("user_id") or ""),
        "agent_id": str(row.get("agent_id") or ""),
        "position_id": str(row.get("position_id") or ""),
        "condition_id": str(row.get("condition_id") or ""),
        "event_type": str(row.get("event_type") or ""),
        "detail": detail,
        "source": str(row.get("source") or "wake"),
        "delivery_status": str(row.get("notify_status") or NOTIFY_PENDING),
        "notified_at": row.get("notified_at") or None,
        "created_at": row.get("created_at") or format_utc_timestamp(),
    }


def _from_outbox_row(row: dict[str, Any]) -> dict[str, Any]:
    """Rebuild the legacy row shape, unpacking display fields from detail."""
    detail = row.get("detail") if isinstance(row.get("detail"), dict) else {}
    out: dict[str, Any] = {
        "activity_id": str(row.get("notification_id") or ""),
        "user_id": str(row.get("user_id") or ""),
        "agent_id": str(row.get("agent_id") or ""),
        "position_id": str(row.get("position_id") or ""),
        "condition_id": str(row.get("condition_id") or ""),
        "event_type": str(row.get("event_type") or ""),
        "source": str(row.get("source") or "wake"),
        "notify_status": str(row.get("delivery_status") or NOTIFY_PENDING),
        "notified_at": row.get("notified_at"),
        "created_at": str(row.get("created_at") or ""),
    }
    for key in _DETAIL_KEYS:
        out[key] = detail.get(key, "" if key in ("agent_name", "title", "run_id", "trigger_id", "trading_mode", "side") else None)
    out["market_url"] = detail.get("market_url") or None
    out["detail"] = {
        k: v for k, v in detail.items() if k not in _DETAIL_KEYS
    }
    return out


def trigger_event_from_notification(row: dict[str, Any]) -> dict[str, Any]:
    """A trigger firing stored on the notification outbox, as a trigger event.

    Firings live on ``notification_outbox``. The trigger page reads that row,
    so the provider event id and headline have to survive this mapping.
    An agent's events are the rows whose ``detail.trigger_id`` is one of the
    triggers in that agent's ``enabled_triggers``.
    """
    detail = row.get("detail") if isinstance(row.get("detail"), dict) else {}
    event_id = str(detail.get("provider_event_id") or row.get("notification_id") or "").strip()
    received = str(detail.get("received_at") or row.get("created_at") or "").strip()
    headline = str(detail.get("headline") or "").strip()
    summary = str(detail.get("summary") or "").strip()
    source_url = str(detail.get("source_url") or detail.get("market_url") or "").strip()
    source_name = str(detail.get("source") or "").strip()
    # Rows written before the provider time was stored fall back to receipt.
    triggered = str(detail.get("triggered_at") or "").strip() or received
    return {
        "event_id": event_id,
        "trigger_id": str(detail.get("trigger_id") or "").strip(),
        "headline": headline or None,
        "summary": summary or None,
        "source_url": source_url or None,
        "source": source_name or None,
        "triggered_at": triggered or None,
        "received_at": received,
        "formatted": detail.get("formatted") is True,
    }


class SupabaseActivityStore:
    def __init__(self, url: str, service_key: str) -> None:
        self._endpoint = f"{url.rstrip('/')}/rest/v1/{_OUTBOX}"
        self._headers = {
            "apikey": service_key,
            "Authorization": f"Bearer {service_key}",
            "Content-Type": "application/json",
        }

    def insert(self, row: dict[str, Any]) -> bool:
        with _httpx_client() as client:
            res = client.post(
                self._endpoint,
                headers={**self._headers, "Prefer": "return=minimal"},
                json=_to_outbox_row(row),
            )
        if res.status_code == 409 or (
            res.status_code >= 400 and "duplicate" in (res.text or "").lower()
        ):
            return False
        if res.status_code >= 400:
            raise RuntimeError(
                f"notification_outbox insert failed: {res.status_code} {res.text[:300]}"
            )
        return True

    def mark_notified(self, activity_id: str, *, status: str) -> None:
        patch: dict[str, Any] = {"delivery_status": status}
        if status == NOTIFY_SENT:
            patch["notified_at"] = format_utc_timestamp()
        with _httpx_client() as client:
            res = client.patch(
                self._endpoint,
                headers={**self._headers, "Prefer": "return=minimal"},
                params={"notification_id": f"eq.{activity_id}"},
                json=patch,
            )
        if res.status_code >= 400:
            logger.warning(
                "notification_outbox mark %s failed: %s %s",
                status,
                res.status_code,
                res.text[:200],
            )

    def list_recent(
        self,
        user_id: str,
        *,
        limit: int = 15,
        before: str = "",
        event_types: tuple[str, ...] = (),
        trigger_id: str = "",
    ) -> list[dict[str, Any]]:
        params: dict[str, str] = {
            "user_id": f"eq.{user_id}",
            "select": "*",
            "order": "created_at.desc",
            "limit": str(max(1, int(limit))),
        }
        if before:
            params["created_at"] = f"lt.{before}"
        if event_types:
            params["event_type"] = "in.(" + ",".join(event_types) + ")"
        if trigger_id:
            # Same filter the trigger page uses (fleet.route_store).
            params["detail->>trigger_id"] = f"eq.{trigger_id}"
        with _httpx_client() as client:
            res = client.get(self._endpoint, headers=self._headers, params=params)
        if res.status_code >= 400:
            raise RuntimeError(
                f"notification_outbox list failed: {res.status_code} {res.text[:300]}"
            )
        return [
            _from_outbox_row(r)
            for r in (res.json() or [])
            if isinstance(r, dict)
        ]


class JsonFileActivityStore:
    """Local-dev mirror of the table. One JSON document, newest last."""

    def __init__(self, root: Path = _DATA_DIR) -> None:
        self._root = root
        self._path = root / "position_activity.json"
        self._lock = threading.Lock()

    def _read(self) -> list[dict[str, Any]]:
        if not self._path.exists():
            return []
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            logger.warning("position_activity read failed: %s", exc)
            return []
        return [r for r in (raw if isinstance(raw, list) else []) if isinstance(r, dict)]

    def _write(self, rows: list[dict[str, Any]]) -> None:
        self._root.mkdir(parents=True, exist_ok=True)
        self._path.write_text(
            json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    def insert(self, row: dict[str, Any]) -> bool:
        with self._lock:
            rows = self._read()
            if any(str(r.get("activity_id")) == str(row.get("activity_id")) for r in rows):
                return False
            rows.append(dict(row))
            self._write(rows)
            return True

    def mark_notified(self, activity_id: str, *, status: str) -> None:
        with self._lock:
            rows = self._read()
            for row in rows:
                if str(row.get("activity_id")) == str(activity_id):
                    row["notify_status"] = status
                    if status == NOTIFY_SENT:
                        row["notified_at"] = format_utc_timestamp()
            self._write(rows)

    def list_recent(
        self,
        user_id: str,
        *,
        limit: int = 15,
        before: str = "",
        event_types: tuple[str, ...] = (),
        trigger_id: str = "",
    ) -> list[dict[str, Any]]:
        rows = [
            r
            for r in self._read()
            if str(r.get("user_id") or "") == str(user_id)
            and (not before or str(r.get("created_at") or "") < before)
            and (not event_types or str(r.get("event_type") or "") in event_types)
            and (not trigger_id or str(r.get("trigger_id") or "") == trigger_id)
        ]
        rows.sort(key=lambda r: str(r.get("created_at") or ""), reverse=True)
        return rows[: max(1, int(limit))]


_store: PositionActivityStore | None = None
_store_lock = threading.Lock()


def get_activity_store() -> PositionActivityStore:
    global _store
    with _store_lock:
        if _store is None:
            url = (os.getenv("SUPABASE_URL") or "").strip()
            service_key = (os.getenv("SUPABASE_SERVICE_ROLE_KEY") or "").strip()
            if url and service_key:
                _store = SupabaseActivityStore(url, service_key)
            else:
                _store = JsonFileActivityStore()
        return _store
