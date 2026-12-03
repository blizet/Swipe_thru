"""Optional timing, deadlines and a cache for one Brainstorm turn's preparation.

Voice installs a ``PrepContext`` around a turn's preparation; text chat never
does, so every helper here is a plain pass-through there. Context variables
reach tasks created with ``asyncio.gather``/``ensure_future`` and work run in
``asyncio.to_thread``, so the planner, each provider call, the focused graph
search and the market lookup report without new parameters on the way down.

The sink is duck-typed: anything with ``now()`` and ``record_stage(kind, name,
started, ended, outcome)`` (``chat.voice.turn_trace.VoiceTurnTrace``).
"""
from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, TypeVar

T = TypeVar("T")


@dataclass(frozen=True)
class PrepDeadlines:
    """Per-stage budgets, in seconds. ``None`` waits as long as the stage takes."""

    planner_s: float | None = 2.0
    tool_s: float | None = 3.0
    market_data_s: float | None = 4.0
    graph_s: float | None = 1.0
    #: A market listing is the whole answer, so its lookup is required data:
    #: past this it fails the preparation (the reply says it is unavailable).
    lookup_s: float | None = 8.0


#: How long a provider result stays fresh, by display family.
CACHE_TTL_S: dict[str, float] = {
    "opennews": 120.0,
    "opentwitter": 120.0,
    "web": 120.0,
    "markets": 30.0,
    "smart_money": 30.0,
    "wallets": 60.0,
    "graph": 120.0,
}


@dataclass
class PrepCache:
    """Session-scoped results and in-flight lookups, keyed by call identity.

    A hit returns a still-fresh result; an identical call already running is
    awaited instead of sent again. Failed results are not cached.
    """

    clock: Callable[[], float] = time.monotonic
    _entries: dict[str, tuple[float, Any]] = field(default_factory=dict)
    _inflight: dict[str, asyncio.Future] = field(default_factory=dict)

    def get(self, key: str, ttl_s: float) -> tuple[bool, Any]:
        entry = self._entries.get(key)
        if entry is None or self.clock() - entry[0] > ttl_s:
            return False, None
        return True, entry[1]

    def put(self, key: str, value: Any) -> None:
        self._entries[key] = (self.clock(), value)
        if len(self._entries) > 256:
            oldest = min(self._entries, key=lambda k: self._entries[k][0])
            del self._entries[oldest]


@dataclass
class PrepContext:
    sink: Any = None
    cache: PrepCache | None = None
    deadlines: PrepDeadlines | None = None


_current: ContextVar[PrepContext | None] = ContextVar("brainstorm_prep_context", default=None)


def activate(context: PrepContext):
    """Install ``context`` for the current task and the tasks it creates next."""
    return _current.set(context)


def deactivate(token) -> None:  # noqa: ANN001
    _current.reset(token)


def current() -> PrepContext | None:
    return _current.get()


def call_key(kind: str, name: str, arguments: Any) -> str:
    try:
        args = json.dumps(arguments, sort_keys=True, default=str)
    except (TypeError, ValueError):
        args = repr(arguments)
    return f"{kind}\x00{name}\x00{args}"


def _record(ctx: PrepContext | None, kind: str, name: str, started: float, outcome: str) -> None:
    if ctx is None or ctx.sink is None:
        return
    try:
        ctx.sink.record_stage(kind, name, started, ctx.sink.now(), outcome)
    except Exception:  # noqa: BLE001 — timing never breaks a turn
        pass


async def timed(
    kind: str,
    name: str,
    awaitable: Awaitable[T],
    *,
    deadline_s: float | None = None,
    on_timeout: Callable[[], T] | None = None,
) -> T:
    """Await one stage, recording its duration and outcome when voice asked.

    With a deadline, a late stage returns ``on_timeout()`` instead of holding
    the turn; without ``on_timeout`` the timeout propagates.
    """
    ctx = _current.get()
    if ctx is None:
        return await awaitable
    started = ctx.sink.now() if ctx.sink is not None else 0.0
    try:
        if deadline_s is not None:
            result = await asyncio.wait_for(awaitable, timeout=deadline_s)
        else:
            result = await awaitable
    except asyncio.TimeoutError:
        _record(ctx, kind, name, started, "timeout")
        if on_timeout is None:
            raise
        return on_timeout()
    except asyncio.CancelledError:
        _record(ctx, kind, name, started, "cancelled")
        raise
    except Exception:
        _record(ctx, kind, name, started, "error")
        raise
    _record(ctx, kind, name, started, "ok")
    return result


async def cached(
    kind: str,
    name: str,
    arguments: Any,
    family: str,
    factory: Callable[[], Awaitable[T]],
    *,
    deadline_s: float | None = None,
    on_timeout: Callable[[], T] | None = None,
    ok: Callable[[T], bool] = lambda _result: True,
) -> T:
    """``timed`` plus the session cache: fresh hits and in-flight calls are shared."""
    ctx = _current.get()
    if ctx is None:
        return await factory()
    cache = ctx.cache
    if cache is None:
        return await timed(kind, name, factory(), deadline_s=deadline_s, on_timeout=on_timeout)
    key = call_key(kind, name, arguments)
    hit, value = cache.get(key, CACHE_TTL_S.get(family, 0.0))
    if hit:
        started = ctx.sink.now() if ctx.sink is not None else 0.0
        _record(ctx, kind, name, started, "cache_hit")
        return value
    pending = cache._inflight.get(key)
    if pending is not None:
        started = ctx.sink.now() if ctx.sink is not None else 0.0
        result = await asyncio.shield(pending)
        _record(ctx, kind, name, started, "inflight_dedup")
        return result
    future: asyncio.Future = asyncio.get_running_loop().create_future()
    cache._inflight[key] = future
    try:
        result = await timed(kind, name, factory(), deadline_s=deadline_s, on_timeout=on_timeout)
    except BaseException as exc:
        if not future.done():
            future.set_exception(exc)
            future.exception()  # mark retrieved: a waiter may never exist
        raise
    finally:
        cache._inflight.pop(key, None)
    if not future.done():
        future.set_result(result)
    if ok(result):
        cache.put(key, result)
    return result


def deadline(stage: str) -> float | None:
    """The active deadline for ``stage`` (planner, tool, market_data, graph, lookup)."""
    ctx = _current.get()
    if ctx is None or ctx.deadlines is None:
        return None
    return getattr(ctx.deadlines, f"{stage}_s", None)
