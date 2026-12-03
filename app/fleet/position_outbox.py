"""Durable control-plane delivery of position snapshots to the dispatcher."""
from __future__ import annotations

import asyncio
import logging
import os
import time
import uuid
from typing import Any

from fleet import ingestion_client
from fleet.route_store import get_route_store

logger = logging.getLogger(__name__)

_task: asyncio.Task[None] | None = None
_last_version = 0


def _next_version() -> int:
    """Strictly increasing across this process and newer than legacy seconds."""
    global _last_version
    now = time.time_ns()
    _last_version = max(_last_version + 1, now)
    return _last_version


def enqueue_current_open_positions(registry: Any, *, user_id: str, agent_id: str) -> bool:
    """Read the authoritative book after commit and make dispatcher delivery durable."""
    rows = registry.list_simulated_positions(agent_id=agent_id, status="open")
    positions = [row.to_dict() for row in rows]
    store = get_route_store(require=False)
    if store is None:
        # Local development has no durable route database. Production requires
        # it; this compatibility path preserves the standalone test harness.
        return ingestion_client.push_open_positions(
            {
                "agent_id": agent_id,
                "user_id": user_id,
                "open_positions": positions,
                "position_version": _next_version(),
            }
        )
    snapshot_id = f"ps-{uuid.uuid4().hex}"
    store.enqueue_position_snapshot(
        snapshot_id=snapshot_id,
        user_id=user_id,
        agent_id=agent_id,
        position_version=_next_version(),
        open_positions=positions,
    )
    return flush_position_snapshot_outbox(limit=1)


def flush_position_snapshot_outbox(*, limit: int = 100) -> bool:
    """Retry every durable snapshot due for dispatcher delivery.

    Dispatcher acceptance is deliberately the completion condition.  It may
    accept an older snapshot as a harmless no-op after already receiving a
    newer one; both outcomes are safe because its state rejects regressions.
    """
    store = get_route_store(require=False)
    if store is None:
        return False
    delivered_any = False
    try:
        rows = store.list_pending_position_snapshots(limit=limit)
    except Exception as exc:  # noqa: BLE001
        logger.warning("position snapshot outbox read failed: %s", exc)
        return False
    for row in rows:
        snapshot_id = str(row.get("snapshot_id") or "")
        if not snapshot_id:
            continue
        try:
            store.mark_position_snapshot_attempt(snapshot_id)
            delivered = ingestion_client.push_open_positions(
                {
                    "agent_id": str(row.get("agent_id") or ""),
                    "user_id": str(row.get("user_id") or ""),
                    "open_positions": list(row.get("open_positions") or []),
                    "position_version": int(row.get("position_version") or 0),
                }
            )
            if delivered:
                store.mark_position_snapshot_delivered(snapshot_id)
                delivered_any = True
        except Exception as exc:  # noqa: BLE001
            logger.warning("position snapshot delivery failed snapshot=%s: %s", snapshot_id, exc)
    return delivered_any


async def _retry_loop() -> None:
    while True:
        await asyncio.to_thread(flush_position_snapshot_outbox)
        await asyncio.sleep(max(1.0, float(os.getenv("POSITION_OUTBOX_RETRY_SECONDS") or 5.0)))


def start_position_snapshot_outbox() -> None:
    global _task
    if _task is None or _task.done():
        _task = asyncio.create_task(_retry_loop())


async def stop_position_snapshot_outbox() -> None:
    global _task
    task, _task = _task, None
    if task is None:
        return
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
