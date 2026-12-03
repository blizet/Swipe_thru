"""Pooled Polymarket sessions, held off the API event loop.

Two problems this exists to solve, both measured rather than assumed.

**The signing call blocks the event loop.** ``PrivySigner.sign_typed_data`` is a
*synchronous* HTTP request, because the SDK invokes the signer synchronously
from inside an ``async def`` (``clients/async_secure.py:2991``) and every async
escape hatch is worse — see ``clients.privy._http_client``. A blocking
sync call does not yield, so while one order is being signed the whole API
stalls: other users' orders, chat, the dashboard, health checks. With
``uvicorn`` running a single worker (``Procfile``) that is the entire
control plane, and a Privy hang freezes it for ``PRIVY_TIMEOUT_S``.

**Building a client per order is expensive.** ``AsyncSecureClient.create``
costs four round trips before it can sign anything — a relayer deployment
probe, a Privy signature for L1 auth, a CLOB key derivation, and a second
deployment probe — and throws away the SDK's own market-metadata and
credential caches when it is closed. Per order that is most of the latency.

The fix for both is the same shape: run every SDK interaction on a small pool
of dedicated event loops, one thread each, and keep the clients alive on them.

- A wallet is pinned to one shard by hash, so its client is only ever touched
  by the loop that created it. The SDK holds loop-bound ``httpx.AsyncClient``
  instances, so a pooled client cannot migrate between loops.
- The API loop dispatches with ``run_coroutine_threadsafe`` and awaits the
  result, so it never blocks on Privy or the CLOB.
- Different wallets on different shards sign genuinely in parallel. Wallets
  sharing a shard serialize, which is why there is more than one.
- Same-wallet work can additionally take an exclusive lock, which the gasless
  relayer needs: its batches carry a nonce, so approvals, transfers and
  withdrawals must not interleave. CLOB orders are off-chain signatures with no
  nonce and do not need it.

Cancellation does not propagate across the loop boundary: cancelling the
awaiting task abandons the wrapper, but the shard keeps running the coroutine
to completion. Every call therefore has to carry its own timeout, which the
callers already do (``clob_timeout_s``, ``privy_timeout_s``).
"""
from __future__ import annotations

import asyncio
import logging
import threading
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

logger = logging.getLogger(__name__)

_STATE_LOCK = threading.Lock()


@dataclass
class _Entry:
    built_at: float
    client: Any
    users: int = 0
    retired: bool = False


class _Shard:
    """One daemon thread, one event loop, and the clients that live on it.

    ``clients`` and ``locks`` are only ever read or written from this shard's
    own loop, so they need no lock of their own.
    """

    def __init__(self, index: int) -> None:
        self.index = index
        self.loop = asyncio.new_event_loop()
        self.clients: dict[str, _Entry] = {}
        self.locks: dict[str, asyncio.Lock] = {}
        self.build_locks: dict[str, asyncio.Lock] = {}
        self.thread = threading.Thread(
            target=self._run,
            name=f"trading-session-{index}",
            daemon=True,
        )
        self.thread.start()

    def _run(self) -> None:
        asyncio.set_event_loop(self.loop)
        try:
            self.loop.run_forever()
        finally:
            # Closing the loop on its own thread releases the selector's
            # self-pipe. Stopping it without closing leaves two file
            # descriptors per shard behind, which surfaces as an
            # "Invalid file descriptor: -1" teardown warning.
            self.loop.close()

    def lock_for(self, wallet_key: str) -> asyncio.Lock:
        """An ``asyncio.Lock`` bound to this shard's loop.

        Created lazily rather than up front because a lock belongs to the loop
        that awaits it, and only this shard's loop ever will.
        """
        lock = self.locks.get(wallet_key)
        if lock is None:
            lock = asyncio.Lock()
            self.locks[wallet_key] = lock
        return lock


#: Populated on first use and never resized, so a wallet's shard — and
#: therefore the loop its client is bound to — is stable for the process.
_SHARDS: list[_Shard] = []


def _shards() -> list[_Shard]:
    global _SHARDS
    with _STATE_LOCK:
        if not _SHARDS:
            from trading.config import session_shard_count

            _SHARDS = [_Shard(index) for index in range(session_shard_count())]
        return _SHARDS


def shard_index_for(wallet_key: str, shard_count: int) -> int:
    """Which shard owns ``wallet_key``.

    A stable hash, not ``hash()`` — the builtin is salted per process, which
    would be harmless here but makes the mapping impossible to reason about in
    a log line or a test.
    """
    if shard_count <= 1:
        return 0
    digest = 0
    for byte in str(wallet_key).encode("utf-8"):
        digest = (digest * 131 + byte) & 0xFFFFFFFF
    return digest % shard_count


def _shard_for(wallet_key: str) -> _Shard:
    shards = _shards()
    return shards[shard_index_for(wallet_key, len(shards))]


async def _acquire(
    shard: _Shard,
    wallet_key: str,
    factory: Callable[[], Awaitable[Any]],
    ttl_s: float,
) -> _Entry:
    """Borrow an entry for ``wallet_key``, building or replacing it as needed.

    Runs on ``shard.loop``.
    """
    # Separate from the relayer lock: only construction is serialized here,
    # so CLOB actions can still overlap after borrowing the same client.
    lock = shard.build_locks.setdefault(wallet_key, asyncio.Lock())
    async with lock:
        entry = shard.clients.get(wallet_key)
        if entry is not None and time.monotonic() - entry.built_at >= ttl_s:
            shard.clients.pop(wallet_key)
            await _retire(entry)
            entry = None
        if entry is None:
            client = await factory()
            entry = _Entry(time.monotonic(), client)
            shard.clients[wallet_key] = entry
            logger.info(
                "trading session built wallet=%s shard=%s pooled=%s",
                wallet_key,
                shard.index,
                len(shard.clients),
            )
        entry.users += 1
        return entry


async def _retire(entry: _Entry) -> None:
    entry.retired = True
    if entry.users == 0:
        await _close_quietly(entry.client)


async def _close_quietly(client: Any) -> None:
    close = getattr(client, "aclose", None)
    if not callable(close):
        return
    try:
        await close()
    except Exception as exc:  # noqa: BLE001
        logger.warning("pooled trading client did not close cleanly: %s", exc)


async def _invalidate(
    shard: _Shard, wallet_key: str, expected: _Entry | None = None
) -> None:
    if expected is not None and shard.clients.get(wallet_key) is not expected:
        return
    lock = shard.build_locks.setdefault(wallet_key, asyncio.Lock())
    async with lock:
        entry = shard.clients.get(wallet_key)
        # An older request can fail after a TTL rollover. It must not evict
        # the replacement that another request has already started using.
        if entry is not None and (expected is None or entry is expected):
            shard.clients.pop(wallet_key)
            await _retire(entry)


async def _on_shard(
    shard: _Shard,
    wallet_key: str,
    factory: Callable[[], Awaitable[Any]],
    action: Callable[[Any], Awaitable[Any]],
    ttl_s: float,
    exclusive: bool,
) -> Any:
    """Body of one dispatched call. Runs on ``shard.loop``."""

    async def _body() -> Any:
        entry = await _acquire(shard, wallet_key, factory, ttl_s)
        try:
            return await action(entry.client)
        except BaseException:
            # A client whose last call failed may hold a half-consumed
            # connection or stale credentials, and there is no reliable way to
            # tell a venue-level rejection from a transport fault at this
            # layer. Rebuilding costs four round trips on a path that is
            # already failing, which is the cheaper direction to be wrong in.
            await _invalidate(shard, wallet_key, expected=entry)
            raise
        finally:
            entry.users -= 1
            if entry.retired and entry.users == 0:
                await _close_quietly(entry.client)

    if exclusive:
        async with shard.lock_for(wallet_key):
            return await _body()
    return await _body()


async def run_with_trader(
    wallet_key: str,
    *,
    factory: Callable[[], Awaitable[Any]],
    action: Callable[[Any], Awaitable[Any]],
    exclusive: bool = False,
    ttl_s: float | None = None,
) -> Any:
    """Run ``action`` against ``wallet_key``'s pooled client, off this loop.

    ``factory`` builds the client and is called only on a pool miss. Both
    callables are invoked on the shard's loop, never on the caller's, so
    neither may close over anything bound to the calling loop.

    ``exclusive`` serializes against other exclusive work for the same wallet.
    Use it for gasless relayer operations, whose batches carry a nonce; CLOB
    orders do not need it.
    """
    from trading.config import session_ttl_s

    shard = _shard_for(wallet_key)
    effective_ttl = session_ttl_s() if ttl_s is None else ttl_s
    future = asyncio.run_coroutine_threadsafe(
        _on_shard(shard, wallet_key, factory, action, effective_ttl, exclusive),
        shard.loop,
    )
    return await asyncio.wrap_future(future)


def invalidate(wallet_key: str) -> None:
    """Drop ``wallet_key``'s pooled client, closing it on its own loop.

    Fire-and-forget: callers use this after changing something the client
    captured at construction time, and none of them need to wait.
    """
    with _STATE_LOCK:
        if not _SHARDS:
            return
        shard = _SHARDS[shard_index_for(wallet_key, len(_SHARDS))]
    asyncio.run_coroutine_threadsafe(_invalidate(shard, wallet_key), shard.loop)


def pooled_wallet_count() -> int:
    """How many clients are currently held. For diagnostics and tests."""
    with _STATE_LOCK:
        return sum(len(shard.clients) for shard in _SHARDS)


def shutdown(timeout_s: float = 5.0) -> None:
    """Close every pooled client and stop the shard loops.

    Called from process shutdown and from tests. Idempotent.
    """
    global _SHARDS
    with _STATE_LOCK:
        shards, _SHARDS = _SHARDS, []
    for shard in shards:
        try:
            future = asyncio.run_coroutine_threadsafe(_drain(shard), shard.loop)
            future.result(timeout=timeout_s)
        except Exception as exc:  # noqa: BLE001
            logger.warning("trading shard %s did not drain: %s", shard.index, exc)
        shard.loop.call_soon_threadsafe(shard.loop.stop)
        shard.thread.join(timeout=timeout_s)


async def _drain(shard: _Shard) -> None:
    for wallet_key in list(shard.clients):
        await _invalidate(shard, wallet_key)


__all__ = [
    "invalidate",
    "pooled_wallet_count",
    "run_with_trader",
    "shard_index_for",
    "shutdown",
]
