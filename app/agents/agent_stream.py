"""In-process pub/sub that lets API request handlers push "this agent changed"
signals to open SSE connections, without the frontend having to poll or wait
for a page reload.

Single-process only: subscribers and publishers must share one Python
process/event loop. If the API is ever run with multiple worker processes,
this needs to move to a shared channel (e.g. Postgres LISTEN/NOTIFY or Redis).
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from typing import Any

_subscribers: dict[str, set[asyncio.Queue]] = defaultdict(set)
_lock = asyncio.Lock()


async def subscribe(agent_id: str) -> asyncio.Queue:
    """Register a new listener for events on ``agent_id`` and return its queue."""
    queue: asyncio.Queue = asyncio.Queue(maxsize=32)
    async with _lock:
        _subscribers[agent_id].add(queue)
    return queue


async def unsubscribe(agent_id: str, queue: asyncio.Queue) -> None:
    async with _lock:
        queues = _subscribers.get(agent_id)
        if queues is not None:
            queues.discard(queue)
            if not queues:
                _subscribers.pop(agent_id, None)


async def publish(agent_id: str, event: dict[str, Any]) -> None:
    """Fan out ``event`` to every open subscriber for ``agent_id``.

    Best-effort: a subscriber whose queue is full (client not reading fast
    enough) simply misses this signal rather than blocking the publisher —
    the next state fetch it does will still pick up the latest DB state.
    """
    async with _lock:
        queues = list(_subscribers.get(agent_id, ()))
    for queue in queues:
        try:
            queue.put_nowait(event)
        except asyncio.QueueFull:
            pass
