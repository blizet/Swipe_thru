"""Fire live stop-losses as soon as the market reaches them.

A stop cannot rest on Polymarket (see ``trading.stop_index``), and a book wake
only checks one when the agent happens to wake. This is the control plane's
watcher: one lease-holding replica keeps every open live stop in memory,
streams the held tokens' books from Predexon's orderbook channel, and sells a
position as soon as its own token's best bid reaches its stop.

Three loops drive it:

- **the feed** — one Predexon socket, ``token_ids`` packed into subscriptions
  by ``SubscriptionBuckets``. A token is subscribed only while some open stop is
  priced on it, so a closed market never holds an item.
- **the tick** — once a second: renew the lease, apply changed rows, sweep the
  tokens the feed does not cover with Polymarket's batch ``/books``, and fire
  breaches the feed has held for ``confirm_s``. The tick runs with or without
  the socket, so a refused or dropped feed slows stops to the sweep's cadence
  instead of switching them off.
- **the exits** — each tripped stop is claimed (``stopping``) and sold on the
  owner's close-button path, ``trading.settlement.book_live_exit``.
"""
from __future__ import annotations

import asyncio
import copy
import json
import logging
import math
import os
import platform
import time
import uuid
from collections import deque
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import quote

from clients.predexon_stream import PREDEXON_WSS, LiveFeedRejected, best_levels, predexon_api_key
from core import utc_clock
from trading.stop_index import (
    StopEntry,
    StopIndex,
    SubscriptionBuckets,
    row_position_id,
    stop_entry_from_row,
)

logger = logging.getLogger(__name__)

POLYMARKET_BOOKS_URL = "https://clob.polymarket.com/books"
LEASE_NAME = "stop-watcher"
LEASE_TTL = timedelta(seconds=30)

_TICK_S = 1.0
_RENEW_EVERY_S = 10.0
_SYNC_EVERY_S = 2.0
_RELOAD_EVERY_S = 300.0
_SWEEP_EVERY_S = 15.0
#: A streamed token quiet this long is swept as well: quiet can mean a lost feed.
_SILENT_TOKEN_S = 60.0
#: Delta reads re-cover this much before the cursor. ``updated_at`` is stamped
#: when a statement starts, so a slow transaction can commit a row "in the past".
_SYNC_OVERLAP = timedelta(seconds=5)
#: A ``stopping`` claim older than this belonged to a process that died mid-exit.
_STALE_CLAIM = timedelta(seconds=120)
#: Polymarket's batch cap for ``POST /books``.
_BOOKS_PER_REQUEST = 500
_BOOKS_TIMEOUT_S = 15.0
#: Subscribe/unsubscribe frames per second: inside Predexon's 1 MB per-connection
#: buffer (each subscribe answers with a snapshot per token) and its RATE_LIMIT.
_ACTIONS_PER_S = 5
_FEED_RETRY_FIRST_S = 5.0
_FEED_RETRY_MAX_S = 600.0
_LEASE_RETRY_S = 15.0
_EXIT_RETRY_FIRST_S = 30.0
_EXIT_RETRY_MAX_S = 600.0

#: Predexon errors that will not clear on the same connection.
_FATAL = frozenset({"AUTH_REQUIRED", "AUTH_FAILED", "PLAN_REQUIRED", "INVALID_FILTERS", "RATE_LIMIT"})
#: The plan has no room for a subscription; its tokens stay on the sweep.
_CAPACITY = frozenset({"SUBSCRIPTION_LIMIT", "ITEMS_LIMIT"})
#: The docs name the subscribe acknowledgement both ways.
_ACKS = frozenset({"ack", "subscribed", "unsubscribed"})

#: What one exit attempt came to; only ``deferred`` is retried.
FIRE_CLOSED = "closed"
FIRE_CLOSING = "closing"
FIRE_DEFERRED = "deferred"
FIRE_LOST = "lost"
FIRE_SKIPPED = "skipped"


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name) or default)
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name) or default)
    except ValueError:
        return default


def _price(value: Any) -> float | None:
    try:
        price = float(value)
    except (TypeError, ValueError):
        return None
    return price if 0.0 < price < 1.0 else None


@dataclass(frozen=True)
class WatchSettings:
    """Feed limits. Defaults are Predexon Pro less the Explore socket's 100 items."""

    max_subscriptions: int = 100
    items_per_subscription: int = 500
    max_items: int = 49_900
    confirm_quotes: int = 2
    confirm_s: float = 2.0
    workers: int = 8

    def buckets(self) -> SubscriptionBuckets:
        # One subscription and one bucket of items are held back, so a rebuild
        # can subscribe the new list before it drops the old one.
        return SubscriptionBuckets(
            max_buckets=max(1, self.max_subscriptions - 1),
            per_bucket=self.items_per_subscription,
            max_tokens=self.max_items - self.items_per_subscription,
        )

    @classmethod
    def from_env(cls) -> "WatchSettings":
        return cls(
            max_subscriptions=_env_int("STOP_WATCHER_MAX_SUBSCRIPTIONS", 100),
            items_per_subscription=_env_int("STOP_WATCHER_ITEMS_PER_SUBSCRIPTION", 500),
            max_items=_env_int("STOP_WATCHER_MAX_ITEMS", 49_900),
            confirm_quotes=_env_int("STOP_WATCHER_CONFIRM_QUOTES", 2),
            confirm_s=_env_float("STOP_WATCHER_CONFIRM_S", 2.0),
            workers=_env_int("STOP_WATCHER_WORKERS", 8),
        )


def subscribe_message(token_ids: list[str]) -> dict[str, Any]:
    return {
        "action": "subscribe",
        "platform": "polymarket",
        "version": 1,
        "type": "orderbook",
        "filters": {"token_ids": token_ids},
    }


class FeedSession:
    """One Predexon connection's subscriptions: what was asked, what is live.

    The orderbook channel has no ``update``, so a bucket whose tokens changed is
    replaced make-before-break: the new list is subscribed, and only when its
    ack arrives is the old subscription dropped, so no token goes unwatched in
    between. An ack names a subscription but not the request, and the server
    answers in order, so subscribe acks are matched to requests first in, first
    out.
    """

    def __init__(self, buckets: SubscriptionBuckets) -> None:
        self.buckets = buckets
        self.planned_at = -math.inf
        self.reranked_at = -math.inf
        self._live: dict[int, str] = {}
        self._tokens_of: dict[str, frozenset[str]] = {}
        self._awaiting: deque[tuple[int, frozenset[str]]] = deque()
        self._retiring: set[str] = set()
        self._outbox: deque[dict[str, Any]] = deque()
        self._refused: set[int] = set()

    def replan(self, desired: list[str], *, now: float, rerank: bool) -> None:
        self.planned_at = now
        if rerank:
            self.reranked_at = now
        for index, tokens in self.buckets.plan(desired, rerank=rerank).items():
            if index in self._refused:
                continue
            if tokens:
                self._outbox.append(subscribe_message(sorted(tokens)))
                self._awaiting.append((index, tokens))
            elif not self._is_awaiting(index):
                # Emptied: the last stop on each of its tokens is gone.
                old = self._live.pop(index, None)
                if old:
                    self._retire(old)

    def on_ack(self, subscription_id: str) -> None:
        if not subscription_id:
            return
        if subscription_id in self._retiring:
            self._retiring.discard(subscription_id)
            return
        if subscription_id in self._tokens_of or not self._awaiting:
            return
        index, tokens = self._awaiting.popleft()
        old = self._live.get(index)
        self._live[index] = subscription_id
        self._tokens_of[subscription_id] = tokens
        if old:
            self._retire(old)
        if not self.buckets.members(index) and not self._is_awaiting(index):
            # Emptied while this replacement was in flight.
            self._live.pop(index, None)
            self._retire(subscription_id)

    def on_refused(self) -> int | None:
        """The oldest pending subscribe was refused; its bucket stays on the sweep."""
        if not self._awaiting:
            return None
        index, _tokens = self._awaiting.popleft()
        self._refused.add(index)
        return index

    def next_action(self) -> dict[str, Any] | None:
        return self._outbox.popleft() if self._outbox else None

    def streaming(self) -> set[str]:
        """Tokens an acknowledged subscription is carrying."""
        tokens: set[str] = set()
        for members in self._tokens_of.values():
            tokens |= members
        return tokens

    def idle(self) -> bool:
        return not self._tokens_of and not self._outbox and not self._awaiting

    def _is_awaiting(self, index: int) -> bool:
        return any(pending == index for pending, _tokens in self._awaiting)

    def _retire(self, subscription_id: str) -> None:
        self._tokens_of.pop(subscription_id, None)
        self._retiring.add(subscription_id)
        self._outbox.append({"action": "unsubscribe", "subscription_id": subscription_id})


def _websocket_connect(url: str) -> Any:
    import websockets

    return websockets.connect(
        url,
        ping_interval=20,
        ping_timeout=60,
        open_timeout=20,
        close_timeout=5,
        # Predexon itself terminates a connection at 4 MB of backlog.
        max_size=4 * 2**20,
    )


class StopWatcher:
    def __init__(
        self,
        *,
        load_rows: Callable[[str], list[dict[str, Any]]],
        claim_lease: Callable[[], bool],
        fire: Callable[[StopEntry, str], Awaitable[str]],
        fetch_bids: Callable[[list[str]], Awaitable[dict[str, float | None]]],
        api_key: str = "",
        connect: Callable[[str], Any] = _websocket_connect,
        settings: WatchSettings | None = None,
        clock: Callable[[], float] = time.monotonic,
        utc_now: Callable[[], datetime] = lambda: utc_clock.utc_now(),
    ) -> None:
        self._settings = settings or WatchSettings()
        self._load_rows = load_rows
        self._claim_lease = claim_lease
        self._fire = fire
        self._fetch_bids = fetch_bids
        self._api_key = api_key
        self._connect = connect
        self._clock = clock
        self._utc_now = utc_now
        self.index = StopIndex(
            confirm_quotes=self._settings.confirm_quotes,
            confirm_s=self._settings.confirm_s,
        )
        self._session: FeedSession | None = None
        self._inflight: dict[str, StopEntry] = {}
        self._retry_at: dict[str, float] = {}
        self._retry_wait: dict[str, float] = {}
        self._last_quote: dict[str, float] = {}
        self._cursor: datetime | None = None
        self._tasks: set[asyncio.Task[None]] = set()
        self._slots = asyncio.Semaphore(max(1, self._settings.workers))

    # -- the stored rows -----------------------------------------------------

    def _stale_before(self) -> datetime:
        return self._utc_now() - _STALE_CLAIM

    async def reload(self) -> None:
        """Replace the index with every open live stop."""
        started = self._utc_now()
        rows = await asyncio.to_thread(self._load_rows, "")
        stale_before = self._stale_before()
        entries = []
        for row in rows:
            entry = stop_entry_from_row(row, stale_before=stale_before)
            if entry is not None and entry.position_id not in self._inflight:
                entries.append(entry)
        self.index.replace(entries)
        watched = self.index.tokens()
        self._last_quote = {t: at for t, at in self._last_quote.items() if t in watched}
        self._cursor = started

    async def sync(self) -> None:
        """Apply every live row changed since the last read: opens, adjusts, closes."""
        if self._cursor is None:
            await self.reload()
            return
        started = self._utc_now()
        since = (self._cursor - _SYNC_OVERLAP).isoformat()
        rows = await asyncio.to_thread(self._load_rows, since)
        stale_before = self._stale_before()
        for row in rows:
            if row_position_id(row) not in self._inflight:
                self.index.apply_row(row, stale_before=stale_before)
        self._cursor = started

    # -- quotes ----------------------------------------------------------------

    def on_quote(self, token_id: str, bid: float | None) -> None:
        now = self._clock()
        self._last_quote[token_id] = now
        self._schedule(self.index.quote(token_id, bid, now))

    def handle(self, message: Any) -> None:
        """Apply one Predexon frame."""
        if not isinstance(message, dict):
            return
        kind = str(message.get("type") or "")
        session = self._session
        if kind in _ACKS:
            if session is not None:
                session.on_ack(str(message.get("subscription_id") or ""))
        elif kind == "error":
            code = str(message.get("code") or "")
            if code in _CAPACITY and session is not None:
                logger.error(
                    "stop watcher: Predexon refused a subscription (%s); bucket %s stays on "
                    "the REST sweep. Check STOP_WATCHER_* against the Predexon plan.",
                    code,
                    session.on_refused(),
                )
            elif code in _FATAL:
                raise LiveFeedRejected(code)
            else:
                logger.warning("stop watcher: Predexon error %s", code or "unknown")
        elif kind == "event":
            self._apply(message.get("data"))
        elif kind == "event_batch":
            for event in message.get("events") or []:
                self._apply(event)

    def _apply(self, event: Any) -> None:
        if not isinstance(event, dict):
            return
        kind = event.get("event_type")
        if kind == "resync":
            # Fresh snapshots follow; no stale bid may trip a stop meanwhile.
            self.index.clear_quotes()
            return
        token_id = str(event.get("token_id") or "")
        if not token_id:
            return
        if kind == "book_snapshot":
            self.on_quote(token_id, best_levels(event.get("bids"), None)[0])
        elif kind == "price_change" and "best_bid" in event:
            self.on_quote(token_id, _price(event.get("best_bid")))

    def _streaming(self) -> set[str]:
        return self._session.streaming() if self._session is not None else set()

    async def sweep(self) -> None:
        """Quote over REST every token the feed is not keeping current."""
        now = self._clock()
        streaming = self._streaming()
        tokens = sorted(
            token
            for token in self.index.tokens()
            if token not in streaming
            or now - self._last_quote.get(token, -math.inf) >= _SILENT_TOKEN_S
        )
        await self._quote_over_rest(tokens)

    async def confirm_breaches(self) -> None:
        """Re-quote breaches only REST can see, so they confirm in seconds, not a sweep."""
        tokens = sorted(self.index.breached() - self._streaming())
        if tokens:
            await self._quote_over_rest(tokens)

    async def _quote_over_rest(self, tokens: list[str]) -> None:
        for start in range(0, len(tokens), _BOOKS_PER_REQUEST):
            chunk = tokens[start : start + _BOOKS_PER_REQUEST]
            try:
                bids = await self._fetch_bids(chunk)
            except Exception as exc:  # noqa: BLE001 - the next sweep tries again
                logger.warning("stop watcher: book sweep failed for %d tokens: %s", len(chunk), exc)
                continue
            for token in chunk:
                if token in bids:
                    self.on_quote(token, bids[token])

    # -- exits -------------------------------------------------------------------

    def _schedule(self, entries: list[StopEntry]) -> None:
        now = self._clock()
        for entry in entries:
            if entry.position_id in self._inflight:
                continue
            if self._retry_at.get(entry.position_id, -math.inf) > now:
                # Still backing off a deferred exit: keep watching, retry later.
                self.index.put(entry)
                continue
            self._inflight[entry.position_id] = entry
            task = asyncio.create_task(
                self._execute(entry), name=f"stop-exit-{entry.position_id}"
            )
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    async def _execute(self, entry: StopEntry) -> None:
        try:
            async with self._slots:
                outcome = await self._fire(entry, self._stale_before().isoformat())
        except Exception:  # noqa: BLE001 - one bad exit must not stop the rest
            logger.exception("stop exit failed position_id=%s", entry.position_id)
            outcome = FIRE_DEFERRED
        finally:
            self._inflight.pop(entry.position_id, None)
        if outcome == FIRE_DEFERRED:
            wait = min(
                self._retry_wait.get(entry.position_id, _EXIT_RETRY_FIRST_S / 2) * 2,
                _EXIT_RETRY_MAX_S,
            )
            self._retry_wait[entry.position_id] = wait
            self._retry_at[entry.position_id] = self._clock() + wait
            self.index.put(entry)
        else:
            self._retry_wait.pop(entry.position_id, None)
            self._retry_at.pop(entry.position_id, None)
        logger.info(
            "stop exit position_id=%s token=%s stop=%s outcome=%s",
            entry.position_id,
            entry.token_id,
            entry.threshold,
            outcome,
        )

    async def settle(self) -> None:
        """Wait for every exit already started (shutdown, tests)."""
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    # -- the feed ------------------------------------------------------------------

    def _wanted(self) -> list[str]:
        """Tokens the feed should carry, most urgent first: exits in flight, then stops."""
        tokens: list[str] = []
        seen: set[str] = set()
        for token in [e.token_id for e in self._inflight.values()] + self.index.ranked():
            if token not in seen:
                seen.add(token)
                tokens.append(token)
        return tokens

    def open_session(self) -> FeedSession:
        self._session = FeedSession(self._settings.buckets())
        return self._session

    async def _read(self, ws: Any) -> None:
        async for raw in ws:
            try:
                message = json.loads(raw)
            except (TypeError, ValueError):
                continue
            self.handle(message)

    async def _feed_session(self) -> None:
        async with self._connect(PREDEXON_WSS + quote(self._api_key, safe="")) as ws:
            session = self.open_session()
            reader = asyncio.create_task(self._read(ws))
            try:
                while True:
                    done, _pending = await asyncio.wait({reader}, timeout=1.0 / _ACTIONS_PER_S)
                    if done:
                        reader.result()
                        return
                    now = self._clock()
                    wanted = self._wanted()
                    if not wanted and session.idle():
                        # Nothing left to watch. Close now rather than be closed
                        # by Predexon's idle timeout.
                        return
                    if now - session.planned_at >= _SYNC_EVERY_S:
                        session.replan(
                            wanted, now=now, rerank=now - session.reranked_at >= _SWEEP_EVERY_S
                        )
                    action = session.next_action()
                    if action is not None:
                        await ws.send(json.dumps(action))
            finally:
                self._session = None
                reader.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await reader

    async def _feed_forever(self) -> None:
        if not self._api_key:
            logger.warning("stop watcher: no PREDEXON_API_KEY; stops are priced by the REST sweep alone")
            return
        delay = _FEED_RETRY_FIRST_S
        while True:
            if not self._wanted():
                await asyncio.sleep(_SYNC_EVERY_S)
                continue
            try:
                await self._feed_session()
                delay = _FEED_RETRY_FIRST_S
                await asyncio.sleep(1.0)
                continue
            except asyncio.CancelledError:
                raise
            except LiveFeedRejected as exc:
                logger.warning("stop watcher: Predexon rejected the feed (%s)", exc)
            except Exception as exc:  # noqa: BLE001 - reconnect whatever ended it
                # The key is in the URL, so name the failure without its message.
                logger.warning("stop watcher: feed session failed (%s)", type(exc).__name__)
            await asyncio.sleep(delay)
            delay = min(delay * 2, _FEED_RETRY_MAX_S)

    # -- the tick ------------------------------------------------------------------

    async def _claim(self) -> bool:
        try:
            return bool(await asyncio.to_thread(self._claim_lease))
        except Exception:  # noqa: BLE001
            logger.warning("stop watcher: lease claim failed", exc_info=True)
            return False

    async def _guarded(self, step: Awaitable[None], name: str) -> None:
        try:
            await step
        except Exception:  # noqa: BLE001 - the next tick tries again
            logger.warning("stop watcher: %s failed", name, exc_info=True)

    async def _hold(self) -> None:
        """One lease tenure: load every stop, then tick until the lease is lost."""
        await self.reload()
        feed = asyncio.create_task(self._feed_forever(), name="stop-watcher-feed")
        renewed = synced = reloaded = confirmed = self._clock()
        swept = -math.inf
        try:
            while True:
                await asyncio.sleep(_TICK_S)
                now = self._clock()
                if now - renewed >= _RENEW_EVERY_S:
                    if not await self._claim():
                        logger.warning("stop watcher: lease lost")
                        return
                    renewed = now
                if now - reloaded >= _RELOAD_EVERY_S:
                    await self._guarded(self.reload(), "reload")
                    reloaded = synced = now
                elif now - synced >= _SYNC_EVERY_S:
                    await self._guarded(self.sync(), "sync")
                    synced = now
                if now - swept >= _SWEEP_EVERY_S:
                    await self._guarded(self.sweep(), "sweep")
                    swept = now
                elif now - confirmed >= self._settings.confirm_s:
                    await self._guarded(self.confirm_breaches(), "breach confirmation")
                    confirmed = now
                self._schedule(self.index.due(self._clock(), among=self._streaming()))
        finally:
            feed.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await feed

    async def run_forever(self) -> None:
        while True:
            try:
                held = await self._claim()
                if held:
                    await self._hold()
                wait = 1.0 if held else _LEASE_RETRY_S
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                logger.warning("stop watcher: tenure failed", exc_info=True)
                wait = 5.0
            await asyncio.sleep(wait)


# -- production seams --------------------------------------------------------------


async def fetch_best_bids(token_ids: list[str]) -> dict[str, float | None]:
    """Each token's best bid from Polymarket's batch ``/books``; absent when not returned."""
    from clients.polymarket_public import post_json

    rows = await post_json(
        POLYMARKET_BOOKS_URL,
        body=[{"token_id": token} for token in token_ids],
        operation="clob_books",
        timeout_s=_BOOKS_TIMEOUT_S,
    )
    bids: dict[str, float | None] = {}
    for row in rows if isinstance(rows, list) else []:
        if isinstance(row, dict) and row.get("asset_id"):
            bids[str(row["asset_id"])] = best_levels(row.get("bids"), None)[0]
    return bids


async def fire_stop(entry: StopEntry, stale_before: str) -> str:
    """Claim and sell one tripped stop on the owner's close-button path.

    The claim comes first: of this watcher, a book-wake stop and the owner's
    close button, only the one holding ``stopping`` sells. A stop only ever
    reduces risk, so — like the close button — the agent's trading pause does
    not hold it back.
    """
    from agents.config import normalize_trading_mode
    from agents.lifecycle import push_current_open_positions
    from agents.store import AgentRegistry
    from trading.live import STATUS_CLOSING, STATUS_PENDING_SETTLEMENT
    from trading.settlement import book_live_exit

    registry = AgentRegistry(entry.user_id)
    config = await asyncio.to_thread(registry.get, entry.agent_id)
    if config is None or normalize_trading_mode(getattr(config, "trading_mode", "paper")) != "live":
        return FIRE_SKIPPED
    if not await asyncio.to_thread(
        registry.claim_stop_exit, entry.position_id, stale_before=stale_before
    ):
        return FIRE_LOST
    rows = await asyncio.to_thread(
        registry.list_simulated_positions, agent_id=entry.agent_id, status="open"
    )
    position = next((p for p in rows if str(p.position_id or "") == entry.position_id), None)
    if position is None:
        return FIRE_LOST

    exec_config = config
    if getattr(config, "trading_paused", False):
        exec_config = copy.copy(config)
        exec_config.trading_paused = False
    position.exit_reason = "stop_loss"
    position.exit_criteria_met = [
        {
            "type": "stop_loss",
            "summary": "Stop-loss hit; sold by the control-plane stop watcher",
            "threshold": entry.threshold,
        }
    ]
    try:
        await book_live_exit(registry, exec_config, position)
    except Exception:  # noqa: BLE001 - release the claim rather than strand it
        logger.exception("stop exit unwind failed position_id=%s", entry.position_id)
        position.live_order_status = STATUS_PENDING_SETTLEMENT
    await asyncio.to_thread(registry.save_simulated_position, position)
    try:
        await asyncio.to_thread(
            push_current_open_positions,
            registry,
            user_id=entry.user_id,
            agent_id=entry.agent_id,
        )
    except Exception as exc:  # noqa: BLE001 - the dispatcher reconciles later
        logger.warning("stop exit book push failed agent_id=%s: %s", entry.agent_id, exc)

    if position.status == "closed":
        await _announce_close(position, config)
        return FIRE_CLOSED
    if position.live_order_status == STATUS_CLOSING:
        return FIRE_CLOSING
    return FIRE_DEFERRED


async def _announce_close(position: Any, config: Any) -> None:
    """Telegram and the agent's live stream, both best-effort."""
    try:
        from notifications.telegram_delivery import record_position_close

        await asyncio.to_thread(
            record_position_close,
            position,
            source="sweep",
            agent_name=str(getattr(config, "name", "") or ""),
            trading_mode=str(getattr(config, "trading_mode", "") or ""),
            exit_kind="stop_loss",
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("stop exit notify failed position_id=%s: %s", position.position_id, exc)
    try:
        from agents.agent_stream import publish

        await publish(
            str(position.agent_id or ""),
            {"type": "position_closed", "position_id": position.position_id, "status": "closed"},
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("stop exit event failed position_id=%s: %s", position.position_id, exc)


_watcher: StopWatcher | None = None
_task: asyncio.Task[None] | None = None


def stop_watcher_enabled() -> bool:
    return (os.getenv("STOP_WATCHER_ENABLED") or "").strip().lower() in {"1", "true", "yes", "on"}


def start_stop_watcher() -> None:
    global _watcher, _task
    if not stop_watcher_enabled():
        logger.info("stop watcher disabled for this process")
        return
    if _task is not None and not _task.done():
        return
    from agents.store import list_live_position_rows
    from storage.market_cache import get_market_cache_store

    store = get_market_cache_store()
    holder = f"{platform.node()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"
    _watcher = StopWatcher(
        load_rows=lambda since: list_live_position_rows(updated_since=since),
        claim_lease=lambda: store.claim_lease(LEASE_NAME, holder, LEASE_TTL),
        fire=fire_stop,
        fetch_bids=fetch_best_bids,
        api_key=predexon_api_key(),
        settings=WatchSettings.from_env(),
    )
    _task = asyncio.create_task(_watcher.run_forever(), name="stop-watcher")
    logger.info("stop watcher started")


async def stop_stop_watcher() -> None:
    global _watcher, _task
    task, _task = _task, None
    if task is not None:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
    watcher, _watcher = _watcher, None
    if watcher is not None:
        # Let exits already selling finish; one cut off mid-flight leaves a
        # ``stopping`` claim that only goes stale after two minutes.
        with suppress(asyncio.TimeoutError):
            await asyncio.wait_for(watcher.settle(), timeout=10.0)
