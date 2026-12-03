"""Trigger-event inbox: the control plane's own NewsLiquid listener.

The event dispatcher fans ``strategy.triggered`` frames out to sandboxes; this
runs beside it in the control plane. Every frame for an active user trigger is
a billable receipt charged to that trigger's owner, and queues the owner's
Telegram alert.

Ownership comes from the durable trigger link, never from
``trigger_sandbox_routes``. A trigger needs no agent to be billed: a receipt
for an unassigned trigger costs exactly what an assigned one does. Billing
does not depend on Telegram being configured either.

Display rows for those firings are ``notification_outbox`` rows. Which agent
they belong to is the agent's ``enabled_triggers``, not a separate event table.

The control plane and dispatcher share the ``triggers.newsliquid_wss``
implementation but each constructs its own socket pool and provider
connections. This module never hands a frame to the dispatcher.
"""
from __future__ import annotations

import asyncio
import logging
import os
import threading
import time
from collections import OrderedDict
from datetime import datetime, timezone
from typing import Any, Callable

from triggers.event_identity import (
    normalize_trigger_params,
    provider_strategy_id_from_params,
    stable_event_id,
)

logger = logging.getLogger(__name__)

#: A billed (event, trigger) pair is kept in the memo this long. Mirrors the
#: socket pool's dedup horizon: the vendor repeating a frame inside it is the
#: vendor repeating itself, not a new trigger.
MEMO_TTL_S = 90.0
MEMO_MAX = 8192

Frame = dict[str, Any]
Writer = Callable[[dict[str, Any]], None]
ReceiptBiller = Callable[[dict[str, Any]], Any]
TriggerLinkLookup = Callable[[int], Any]
NotificationScheduler = Callable[..., None]


def receipt_row(
    params: dict[str, Any],
    *,
    trigger_id: str,
    user_id: str,
    received_at: str,
) -> dict[str, Any]:
    """The billable receipt one frame records against its trigger's owner.

    ``event_id`` is the vendor identity keyed to the provider, exactly as the
    dispatcher computes it, so a repeated frame always bills the same key.
    """
    normalized = normalize_trigger_params(params)
    provider_id = provider_strategy_id_from_params(normalized)
    return {
        "event_id": stable_event_id(normalized, provider_id),
        "trigger_id": trigger_id,
        "user_id": user_id,
        "provider_strategy_id": provider_id,
        "headline": str(normalized.get("text") or ""),
        "summary": str(normalized.get("summary") or ""),
        "source_url": str(normalized.get("url") or normalized.get("link") or ""),
        "triggered_at": str(normalized.get("createdAt") or received_at or ""),
        "received_at": received_at,
        "payload": normalized,
    }


class TriggerEventInbox:
    """Dedup memo in front of the receipt writer."""

    def __init__(self, *, writer: Writer | None = None) -> None:
        self._writer = writer
        self._memo: OrderedDict[str, float] = OrderedDict()
        self._lock = threading.Lock()
        self.stored = 0
        self.duplicates = 0
        self.failed = 0

    def _seen_before(self, key: str, now_s: float) -> bool:
        """Memo per (event, trigger) pair; True when this frame was billed."""
        with self._lock:
            while self._memo:
                oldest_key, ts = next(iter(self._memo.items()))
                if now_s - ts <= MEMO_TTL_S:
                    break
                self._memo.popitem(last=False)
            if key in self._memo:
                self._memo.move_to_end(key)
                self._memo[key] = now_s
                return True
            self._memo[key] = now_s
            while len(self._memo) > MEMO_MAX:
                self._memo.popitem(last=False)
            return False

    def bill(self, row: dict[str, Any], *, now_s: float | None = None) -> bool:
        """Charge one receipt through the writer. True when it was written.

        The RPC's idempotency key is the real duplicate guard; the memo only
        spares it the vendor's repeats. ``now_s`` is injectable for the memo.
        """
        if self._writer is None:
            return False
        key = f"{row['event_id']}:{row['trigger_id']}"
        stamp = time.time() if now_s is None else now_s
        if self._seen_before(key, stamp):
            self.duplicates += 1
            return False
        try:
            self._writer(row)
        except Exception as exc:  # noqa: BLE001
            # Never let a storage hiccup eat the frame loop — but a debit that
            # did not land must be visible, not silently dropped.
            self.failed += 1
            logger.warning(
                "trigger receipt billing failed trigger=%s event=%s: %s",
                row.get("trigger_id"),
                row.get("event_id"),
                exc,
            )
            return False
        self.stored += 1
        return True

    @property
    def stats(self) -> dict[str, Any]:
        return {
            "stored": self.stored,
            "duplicates": self.duplicates,
            "failed": self.failed,
        }


def format_received_at(when: datetime) -> str:
    """UTC ISO-8601 with millisecond grain for a receipt stamp."""
    instant = when if when.tzinfo is not None else when.replace(tzinfo=timezone.utc)
    instant = instant.astimezone(timezone.utc)
    return instant.strftime("%Y-%m-%dT%H:%M:%S.") + f"{instant.microsecond // 1000:03d}Z"


def utc_now_iso() -> str:
    """UTC ISO-8601 with millisecond grain — the received_at display grain."""
    return format_received_at(datetime.now(timezone.utc))


async def handle_trigger_receipt(
    payload: Frame,
    *,
    received_at: str,
    find_link: TriggerLinkLookup | None = None,
    bill: ReceiptBiller | None = None,
    notification_scheduler: NotificationScheduler | None = None,
) -> bool:
    """Bill a direct control-plane WSS receipt to its trigger owner and alert them.

    The provider frame contains no recipient. Ownership comes only from the
    durable trigger link, and the resulting debit, outbox write and Telegram
    send stay detached from this socket callback. No agent route is required:
    a user trigger with no assigned agent is billed and alerted exactly like
    one with. Returns True when the frame belonged to an active trigger.
    """
    if str(payload.get("method") or "").strip() != "strategy.triggered":
        return False
    raw_params = payload.get("params")
    if not isinstance(raw_params, dict):
        return False
    params = normalize_trigger_params(raw_params)
    provider_strategy_id = provider_strategy_id_from_params(params)
    if provider_strategy_id <= 0:
        return False

    lookup = find_link
    try:
        if lookup is None:
            from triggers.store import find_trigger_link

            lookup = find_trigger_link
        link = await asyncio.to_thread(lookup, provider_strategy_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "trigger owner lookup failed strategy=%s: %s",
            provider_strategy_id,
            exc,
        )
        return False

    active = getattr(link, "is_active", False) if link is not None else False
    if callable(active):
        active = active()
    if not active:
        return False

    user_id = str(getattr(link, "user_id", "") or "")
    trigger_id = str(getattr(link, "trigger_id", "") or "")
    if not user_id or not trigger_id:
        return False

    # The alert is queued first so a slow debit never delays it; a failure on
    # either side leaves the other intact.
    scheduler = notification_scheduler
    try:
        if scheduler is None:
            from notifications.telegram_delivery import schedule_trigger_notification

            scheduler = schedule_trigger_notification
        scheduler(
            user_id=user_id,
            trigger_id=trigger_id,
            trigger_name=str(getattr(link, "name", "") or ""),
            provider_strategy_id=provider_strategy_id,
            event_id=stable_event_id(params, provider_strategy_id),
            params=params,
            received_at=received_at,
            deliver=bool(getattr(link, "telegram_notify", True)),
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "trigger Telegram scheduling failed strategy=%s: %s",
            provider_strategy_id,
            exc,
        )

    if bill is not None:
        row = receipt_row(
            params,
            trigger_id=trigger_id,
            user_id=user_id,
            received_at=received_at,
        )
        try:
            await asyncio.to_thread(bill, row)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "trigger receipt billing failed strategy=%s: %s",
                provider_strategy_id,
                exc,
            )
    return True


def trigger_inbox_enabled() -> bool:
    """Whether this control-plane process opens its own NewsLiquid socket.

    Explicit ``TRIGGER_EVENTS_WSS_ENABLED=0`` stays off. Explicit ``1`` stays
    on. Otherwise the inbox is on for a named environment and off when
    ``CONDUENCE_ENV`` is empty/test so pytest never opens a provider socket.
    """
    explicit = (os.getenv("TRIGGER_EVENTS_WSS_ENABLED") or "").strip().lower()
    if explicit in {"0", "false", "no", "off"}:
        return False
    if explicit in {"1", "true", "yes"}:
        return True
    env = (os.getenv("CONDUENCE_ENV") or "").strip().lower()
    if env in {"", "test", "testing", "pytest"}:
        return False
    return True


class TriggerEventInboxRunner:
    """Owns the socket pool and the per-receipt tasks; lifespan-managed.

    Nothing connects until ``start`` is called, and ``trigger_inbox_enabled``
    gates whether the API lifespan calls it at all — a process imported for
    tests never opens a provider socket.
    """

    def __init__(
        self,
        *,
        inbox: TriggerEventInbox,
        find_link: TriggerLinkLookup | None = None,
        notification_scheduler: NotificationScheduler | None = None,
    ) -> None:
        self.inbox = inbox
        self._find_link = find_link
        self._notification_scheduler = notification_scheduler
        self._pool: Any = None
        self._receipt_tasks: set[asyncio.Task[bool]] = set()

    def start(self) -> None:
        if self._pool is not None:
            return
        from triggers.newsliquid_wss import NewsLiquidWSSPool

        self._pool = NewsLiquidWSSPool(
            on_message=self._on_message,
            on_connection_lost=self._on_connection_lost,
        )
        self._pool.start()

    async def stop(self) -> None:
        if self._pool is not None:
            await self._pool.stop()
            self._pool = None
        receipt_tasks = tuple(self._receipt_tasks)
        for task in receipt_tasks:
            task.cancel()
        if receipt_tasks:
            await asyncio.gather(*receipt_tasks, return_exceptions=True)
        self._receipt_tasks.clear()

    def status(self) -> dict[str, Any]:
        snapshot = self._pool.status_snapshot() if self._pool is not None else {}
        return {"inbox": self.inbox.stats, "wss": snapshot}

    async def _on_message(self, payload: Frame) -> None:
        if str(payload.get("method") or "").strip() != "strategy.triggered":
            return
        # The owner lookup and the debit both do I/O, so each receipt runs
        # detached; neither is on the dispatcher's wake path.
        task = asyncio.create_task(
            handle_trigger_receipt(
                payload,
                received_at=utc_now_iso(),
                find_link=self._find_link,
                bill=self.inbox.bill,
                notification_scheduler=self._notification_scheduler,
            ),
            name="trigger-receipt",
        )
        self._receipt_tasks.add(task)
        task.add_done_callback(self._receipt_tasks.discard)

    async def _on_connection_lost(self, info: dict[str, Any]) -> None:
        logger.warning(
            "trigger inbox wss_connection_lost reason=%s connected=%s",
            info.get("reason"),
            info.get("connected_count"),
        )


__all__ = [
    "MEMO_MAX",
    "MEMO_TTL_S",
    "TriggerEventInbox",
    "TriggerEventInboxRunner",
    "handle_trigger_receipt",
    "receipt_row",
    "trigger_inbox_enabled",
    "utc_now_iso",
]
