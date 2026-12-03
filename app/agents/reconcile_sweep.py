"""Background settlement for agents whose book worker is not running.

A paused agent gets no book wakes, so its open positions were only ever
settled when somebody loaded a page that called ``reconcile_registry`` (see
``agents.wallet_reconcile``). Every poll then re-asked "did anything change?",
each time re-reading positions and fetching market snapshots, and a market that
resolved while nobody looked stayed open until someone did.

This sweep asks that question on a timer instead. One replica holds a lease
(the same ``claim_lease`` the market refresh uses), finds every agent with an
open position, and reconciles the ones with no book worker. Page requests then
only act as a backstop (``reconcile_due`` makes them skip an agent the sweep
just looked at), so reading the book stays a plain database read.

Paper agents only unless ``RECONCILE_SWEEP_LIVE=1``: settling a live position
redeems it on the exchange, which moves money, and until now only happened
because its owner opened the page.
"""
from __future__ import annotations

import asyncio
import logging
import os
import platform
import uuid
from datetime import timedelta
from typing import Any

from agents.config import normalize_trading_mode
from agents.store import AgentRegistry, list_open_position_owners
from agents.wallet_reconcile import (
    book_worker_runs,
    condition_ids_of,
    mark_checked,
    open_positions_by_agent,
    reconcile_agent,
    reconcile_due,
    reconcile_sweep_enabled,
    reconcile_sweep_interval_s,
    reconcile_sweep_modes,
)

logger = logging.getLogger(__name__)

LEASE_NAME = "reconcile-sweep"


class ReconcileSweeper:
    def __init__(self, cache: Any = None, *, holder: str | None = None) -> None:
        if cache is None:
            from storage.market_cache import get_market_cache_store

            cache = get_market_cache_store()
        self._cache = cache
        self._holder = holder or f"{platform.node()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"

    def _lease_ttl(self) -> timedelta:
        # Long enough that the holder renews before it lapses, short enough that
        # another replica takes over soon after a holder dies.
        return timedelta(seconds=max(60.0, 3 * reconcile_sweep_interval_s()))

    async def _hold_lease(self) -> bool:
        """Claim the lease, or renew it if this replica already holds it."""
        try:
            return bool(
                await asyncio.to_thread(
                    self._cache.claim_lease, LEASE_NAME, self._holder, self._lease_ttl()
                )
            )
        except Exception:
            logger.warning("reconcile sweep: lease claim failed", exc_info=True)
            return False

    async def run_cycle(self) -> dict[str, int]:
        """One sweep: if this replica holds the lease, reconcile what is due."""
        summary = {"users": 0, "agents": 0, "closed": 0, "errors": 0}
        if not await self._hold_lease():
            return summary

        modes = reconcile_sweep_modes()
        owners = await asyncio.to_thread(list_open_position_owners, trading_modes=modes)
        for user_id, agent_ids in owners.items():
            # A cycle over a large fleet can outlast the lease. Renew it before
            # each user, and stop if another replica has taken over, so two
            # replicas never sweep the same books at once.
            if not await self._hold_lease():
                logger.info("reconcile sweep: lease lost, ending this cycle")
                break
            try:
                await self._sweep_user(user_id, agent_ids, modes, summary)
            except asyncio.CancelledError:
                raise
            except Exception:
                summary["errors"] += 1
                logger.warning("reconcile sweep failed user=%s", user_id, exc_info=True)
        if summary["closed"] or summary["errors"]:
            logger.info("reconcile sweep: %s", summary)
        return summary

    async def _sweep_user(
        self,
        user_id: str,
        agent_ids: set[str],
        modes: tuple[str, ...],
        summary: dict[str, int],
    ) -> None:
        from agents.live_marks import fetch_market_rows_by_condition_id

        registry = AgentRegistry(user_id)
        configs = await asyncio.to_thread(registry.list_agents)
        # Half an interval: this is the scheduler, so it only yields to a page
        # request that reconciled the agent moments ago.
        half = reconcile_sweep_interval_s() / 2
        targets = [
            c
            for c in configs
            if c.agent_id in agent_ids
            and not book_worker_runs(c)
            and normalize_trading_mode(getattr(c, "trading_mode", "paper")) in modes
            and reconcile_due(c, interval_s=half)
        ]
        if not targets:
            return
        by_agent = await asyncio.to_thread(open_positions_by_agent, registry)
        if by_agent is None:
            return
        summary["users"] += 1

        # One snapshot fetch for every agent this user has to settle.
        wanted = {c.agent_id: condition_ids_of(by_agent.get(c.agent_id, [])) for c in targets}
        every_id = sorted({cid for ids in wanted.values() for cid in ids})
        snapshots: dict[str, dict[str, Any]] = {}
        if every_id:
            try:
                snapshots = await fetch_market_rows_by_condition_id(every_id)
            except Exception as exc:  # noqa: BLE001
                logger.warning("reconcile sweep snapshots failed user=%s: %s", user_id, exc)
                return
        for config in targets:
            ids = wanted[config.agent_id]
            own = {cid: snapshots[cid] for cid in ids if cid in snapshots}
            # One agent's failure must not starve the user's other agents, and
            # would otherwise repeat on every cycle.
            try:
                result = await reconcile_agent(
                    registry,
                    config,
                    market_snapshots=own,
                    positions=by_agent.get(config.agent_id, []),
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                summary["errors"] += 1
                logger.warning(
                    "reconcile sweep failed agent_id=%s", config.agent_id, exc_info=True
                )
                continue
            mark_checked(config, result, ids=ids, snapshots=own)
            summary["agents"] += 1
            summary["closed"] += int(result.get("closed", 0))

    async def run_forever(self) -> None:
        while True:
            try:
                await self.run_cycle()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("reconcile sweep cycle failed")
            await asyncio.sleep(reconcile_sweep_interval_s())


_sweeper: ReconcileSweeper | None = None
_task: asyncio.Task[None] | None = None


def get_reconcile_sweeper() -> ReconcileSweeper:
    global _sweeper
    if _sweeper is None:
        _sweeper = ReconcileSweeper()
    return _sweeper


def start_reconcile_sweep() -> None:
    if not reconcile_sweep_enabled():
        logger.info("reconcile sweep disabled for this process")
        return
    global _task
    if _task is not None and not _task.done():
        return
    _task = asyncio.create_task(get_reconcile_sweeper().run_forever())
    logger.info(
        "reconcile sweep started (every %ss, modes=%s)",
        reconcile_sweep_interval_s(),
        ",".join(reconcile_sweep_modes()),
    )


async def stop_reconcile_sweep() -> None:
    global _task
    task, _task = _task, None
    if task is None:
        return
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
