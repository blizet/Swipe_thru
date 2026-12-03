"""The main thread's work queue and the executors that drain it.

One FIFO queue, first come first served, and a fixed pool of executor tasks.
An executor takes one item and owns it until that item is finished -- it does
not interleave, does not hand off half-done work, and does not pick up the next
item until the current one reaches a terminal outcome. That is the property the
architecture asks for, and it is why the handler is awaited directly rather
than spawned.

Three kinds of work, and every item is exactly one of them:

* ``WORK_DISPATCH`` -- an event arrived and its agent had a free slot. Build the
  envelope, wake a sandbox, count the slot.
* ``WORK_PARK``     -- an event arrived and its agent was at ``max_slots``. Put
  it on that agent's queue and stop.
* ``WORK_DRAIN``    -- a wake finished, so one of that agent's slots came back.
  Pop its queue and dispatch, which is ``WORK_DISPATCH`` reached by a different
  road.

Why a pool and not ``asyncio.create_task`` per event, which is what the old
dispatcher did: an unbounded spawn has no queue to observe, so capacity
pressure shows up as memory growth and a latency distribution nobody can
attribute. A fixed pool with a visible backlog makes "we are behind" a number
on ``/health`` instead of an inference.

**No I/O here.** The pool owns scheduling; the handler owns the work. That
split is what lets a control-flow test drive all three paths with a scripted
handler and no sandbox, no clock and no network.
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from state import QueuedEvent

logger = logging.getLogger(__name__)

WORK_DISPATCH = "dispatch"
WORK_PARK = "park"
WORK_DRAIN = "drain"

WORK_KINDS = (WORK_DISPATCH, WORK_PARK, WORK_DRAIN)

#: Executors that may be mid-wake at once. The wake POST is the only slow step
#: and it is network-bound, so this is a concurrency limit rather than a CPU
#: one -- there is no parallel computation here to size against cores.
DEFAULT_POOL_SIZE = 16

#: Backlog before the oldest waiting item is dropped. Same doctrine as the
#: per-agent queue: under pressure the newest signal is the one worth keeping,
#: because a trading event that has been waiting is one the market has already
#: moved past.
DEFAULT_MAX_PENDING = 2000


@dataclass
class WorkItem:
    """One unit of work an executor owns start to finish."""

    kind: str
    event: QueuedEvent
    submitted_at_ms: int = 0
    meta: dict[str, Any] = field(default_factory=dict)

    def wait_ms(self, now_ms: int) -> int:
        return max(0, int(now_ms) - int(self.submitted_at_ms or 0))


Handler = Callable[[WorkItem], Awaitable[str]]


class ExecutorPool:
    """FIFO work queue plus a fixed set of executor tasks.

    ``handler`` is injected rather than imported so the whole scheduler can be
    driven by a scripted fake. It returns an outcome string, which is recorded
    for ``/health`` and otherwise ignored -- the pool does not interpret the
    work it runs.
    """

    def __init__(
        self,
        handler: Handler,
        *,
        size: int = DEFAULT_POOL_SIZE,
        max_pending: int = DEFAULT_MAX_PENDING,
    ) -> None:
        self._handler = handler
        self._size = max(1, int(size))
        self._max_pending = max(1, int(max_pending))
        self._pending: deque[WorkItem] = deque()
        self._wake = asyncio.Event()
        self._workers: list[asyncio.Task[None]] = []
        self._running = False
        self._busy = 0
        self._submitted = 0
        self._evicted = 0
        self._completed = 0
        self._failed = 0
        self._by_kind: dict[str, int] = {kind: 0 for kind in WORK_KINDS}
        self._outcomes: dict[str, int] = {}
        self._peak_pending = 0
        self._total_wait_ms = 0

    # --- lifecycle --------------------------------------------------------

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._workers = [
            asyncio.create_task(self._run(i), name=f"executor-{i}")
            for i in range(self._size)
        ]
        logger.info("executor pool started size=%d", self._size)

    async def stop(self) -> None:
        """Stop accepting work and cancel the executors.

        In-flight items are cancelled rather than drained. A wake that was
        mid-POST when the process is shutting down is recovered by the
        occupancy poll after restart; waiting for it would hold the shutdown
        open for a full lease TTL.
        """
        self._running = False
        self._wake.set()
        for task in self._workers:
            task.cancel()
        for task in self._workers:
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        self._workers = []

    # --- intake -----------------------------------------------------------

    def submit(self, item: WorkItem) -> WorkItem | None:
        """Queue one item. Returns the item evicted to make room, if any.

        Synchronous and non-blocking on purpose: the caller is the WSS frame
        handler, and anything that can await there is something that can hold a
        socket open behind an unrelated slow path.
        """
        if not item.submitted_at_ms:
            item.submitted_at_ms = int(time.time() * 1000)
        evicted: WorkItem | None = None
        if len(self._pending) >= self._max_pending:
            evicted = self._pending.popleft()
            self._evicted += 1
        self._pending.append(item)
        self._submitted += 1
        self._by_kind[item.kind] = self._by_kind.get(item.kind, 0) + 1
        if len(self._pending) > self._peak_pending:
            self._peak_pending = len(self._pending)
        self._wake.set()
        return evicted

    # --- the executor loop ------------------------------------------------

    async def _run(self, index: int) -> None:
        while self._running:
            item = self._take()
            if item is None:
                await self._wait_for_work()
                continue
            self._busy += 1
            self._total_wait_ms += item.wait_ms(int(time.time() * 1000))
            try:
                outcome = await self._handler(item)
                self._outcomes[outcome] = self._outcomes.get(outcome, 0) + 1
                self._completed += 1
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                # One item must never take an executor down with it: a pool
                # that loses a worker per bad event silently degrades to zero
                # throughput with nothing in the metrics to say why.
                self._failed += 1
                logger.warning(
                    "executor %d failed kind=%s event=%s: %s",
                    index,
                    item.kind,
                    item.event.event_id,
                    exc,
                )
            finally:
                self._busy -= 1

    def _take(self) -> WorkItem | None:
        return self._pending.popleft() if self._pending else None

    async def _wait_for_work(self) -> None:
        """Block until something is queued, without losing a wakeup.

        Clear first, then re-check. An item submitted between the failed
        ``_take`` and the ``clear`` would otherwise leave the event unset with
        work waiting, and the executor would sleep until the next submission
        happened to arrive.
        """
        self._wake.clear()
        if self._pending:
            return
        await self._wake.wait()

    # --- introspection ----------------------------------------------------

    @property
    def pending(self) -> int:
        return len(self._pending)

    @property
    def busy(self) -> int:
        return self._busy

    @property
    def idle(self) -> int:
        return max(0, self._size - self._busy)

    @property
    def stats(self) -> dict[str, Any]:
        return {
            "size": self._size,
            "pending": len(self._pending),
            "busy": self._busy,
            "idle": self.idle,
            "peak_pending": self._peak_pending,
            "submitted": self._submitted,
            "completed": self._completed,
            "failed": self._failed,
            "evicted": self._evicted,
            "by_kind": dict(self._by_kind),
            "outcomes": dict(self._outcomes),
            "mean_wait_ms": (
                int(self._total_wait_ms / self._completed) if self._completed else 0
            ),
        }


__all__ = [
    "DEFAULT_MAX_PENDING",
    "DEFAULT_POOL_SIZE",
    "WORK_DISPATCH",
    "WORK_DRAIN",
    "WORK_KINDS",
    "WORK_PARK",
    "ExecutorPool",
    "Handler",
    "WorkItem",
]
