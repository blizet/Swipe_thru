"""The background loop that credits deposits and finishes movements.

One replica drives it, under the same lease pattern as the market refresher
(``claim_market_data_lease`` with its own lease name). Each tick it syncs every
user who has a treasury account: advance their open movements, credit what
arrived.

Off unless ``TREASURY_WATCH_ENABLED`` is set: it reads every funded wallet each
tick, and with movements enabled it advances withdrawals. A user's Refresh
(``POST /api/treasury/sync``) runs the same sync for one user either way.
"""
from __future__ import annotations

import asyncio
import logging
import os
import platform
import uuid
from datetime import timedelta

from treasury.service import TreasuryService, get_treasury_service

logger = logging.getLogger(__name__)

LEASE_NAME = "treasury-watch"
LEASE_TTL = timedelta(minutes=2)
TICK = timedelta(seconds=30)
_USER_CONCURRENCY = 4


def treasury_watch_enabled() -> bool:
    return (os.getenv("TREASURY_WATCH_ENABLED") or "").strip().lower() in {"1", "true", "yes"}


class TreasuryWatcher:
    def __init__(self, service: TreasuryService | None = None, *, holder: str | None = None) -> None:
        self._service = service or get_treasury_service()
        self._holder = holder or f"{platform.node()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"

    async def run_cycle(self) -> int:
        """One tick. Returns how many users were synced (0 without the lease)."""
        store = self._service.store
        try:
            held = await asyncio.to_thread(store.claim_lease, LEASE_NAME, self._holder, LEASE_TTL)
        except Exception:
            logger.warning("treasury watch: lease claim failed", exc_info=True)
            return 0
        if not held:
            return 0
        user_ids = await asyncio.to_thread(store.list_user_ids)
        gate = asyncio.Semaphore(_USER_CONCURRENCY)

        async def one(user_id: str) -> None:
            async with gate:
                try:
                    await self._service.sync_user(user_id)
                except Exception:
                    logger.warning("treasury watch: sync failed for %s", user_id, exc_info=True)

        await asyncio.gather(*(one(user_id) for user_id in user_ids))
        return len(user_ids)

    async def run_forever(self) -> None:
        while True:
            try:
                await self.run_cycle()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("treasury watch cycle failed")
            await asyncio.sleep(TICK.total_seconds())


_task: asyncio.Task[None] | None = None


def start_treasury_watch() -> None:
    global _task
    if not treasury_watch_enabled():
        logger.info("treasury watch disabled for this process")
        return
    if _task is not None and not _task.done():
        return
    _task = asyncio.create_task(TreasuryWatcher().run_forever())
    logger.info("treasury watch started")


async def stop_treasury_watch() -> None:
    global _task
    task, _task = _task, None
    if task is None:
        return
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


__all__ = [
    "TreasuryWatcher",
    "start_treasury_watch",
    "stop_treasury_watch",
    "treasury_watch_enabled",
]
