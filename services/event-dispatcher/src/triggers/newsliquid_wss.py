"""NewsLiquid trigger WebSocket pool for ingestion replicas.

Maintains 1 primary + 2 always-hot standby sockets so a 1011/keepalive
failure switches onto already-open connections with no handshake delay.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable
from urllib.parse import quote

# Moved to app/ so every Blaxel image shares one copy — see that module's
# docstring. Re-exported here because `_payload_dedup_key` below and older
# `from wss_client import ...` call sites still name them.
from triggers.event_identity import (  # noqa: E402
    normalize_trigger_params,
    provider_meta_from_params,
    provider_strategy_id_from_params,
)

logger = logging.getLogger(__name__)

MessageHandler = Callable[[dict[str, Any]], Awaitable[None]]
ConnectionLostHandler = Callable[[dict[str, Any]], Awaitable[None]]

# Match blaxel.toml; never open a multi-socket pool unless explicitly configured.
DEFAULT_CONNECTIONS = 1
DEDUP_TTL_S = 60.0
DEDUP_MAX = 4096
PING_INTERVAL_S = 30
PING_TIMEOUT_S = 90
OPEN_TIMEOUT_S = 20
STAGGER_S = 0.35

# Intentional socket rotation (zombie-session defense). A NewsLiquid session
# once stayed pong-alive for 23h while delivering zero frames (2026-09-13):
# ping/pong is answered at the edge and proves nothing about the origin's
# pubsub, so age is the only unconditional liveness signal. Rotate every
# socket at this age even when keepalive works. 0 disables.
DEFAULT_MAX_CONN_AGE_S = 21600.0  # 6h
# How often the per-socket rotation monitor re-evaluates.
ROTATION_CHECK_S = 30.0
# Socket i rotates at max_age * (1 + factor*i) so hot standbys never rotate
# simultaneously; each socket still has a bounded age.
ROTATION_STAGGER_FACTOR = 0.25


def wss_max_conn_age_s() -> float:
    raw = (os.getenv("INGESTION_WSS_MAX_CONN_AGE_S") or "").strip()
    try:
        value = float(raw) if raw else DEFAULT_MAX_CONN_AGE_S
    except ValueError:
        value = DEFAULT_MAX_CONN_AGE_S
    return max(0.0, value)


def wss_silence_recycle_s() -> float:
    """Recycle a socket after this long with no provider frame. 0 disables.

    Disabled by default: a quiet trigger feed is normal (a legitimate 29-min
    zero-frame window was observed live on 2026-09-14), and a false recycle
    only buys a 1-2s reconnect gap. Enable via env once frame-cadence
    telemetry from /health justifies a threshold.
    """
    raw = (os.getenv("INGESTION_WSS_SILENCE_RECYCLE_S") or "").strip()
    try:
        value = float(raw) if raw else 0.0
    except ValueError:
        value = 0.0
    return max(0.0, value)


def socket_rotation_reason(
    *,
    now: float,
    connected_at: float,
    last_frame_at: float | None,
    index: int,
    max_conn_age_s: float,
    silence_recycle_s: float,
) -> str | None:
    """Why this socket should be intentionally closed and reconnected now.

    Pure runtime decision — no I/O, nothing persisted; the service owns the
    reconnect. Ping/pong health is deliberately not an input (see
    ``DEFAULT_MAX_CONN_AGE_S``). ``last_frame_at`` counts provider app frames
    only (TEXT messages); protocol PONGs never reach it. A socket that never
    received a frame measures silence from ``connected_at``.
    """
    if max_conn_age_s > 0:
        threshold = max_conn_age_s * (
            1.0 + ROTATION_STAGGER_FACTOR * max(0, index)
        )
        if now - connected_at >= threshold:
            return "max_age"
    if silence_recycle_s > 0:
        baseline = last_frame_at if last_frame_at is not None else connected_at
        if now - baseline >= silence_recycle_s:
            return "silence"
    return None


def newsliquid_wss_url() -> str:
    explicit = (os.getenv("NEWSLIQUID_WSS_URL") or os.getenv("OPENNEWS_WSS_URL") or "").strip()
    if explicit:
        return explicit
    token = (
        os.getenv("SIX551_TOKEN")
        or os.getenv("OPENNEWS_TOKEN")
        or os.getenv("OPENTWITTER_TOKEN")
        or ""
    ).strip()
    if not token:
        return ""
    return f"wss://ai.6551.io/open/news_wss?token={quote(token, safe='')}"


def wss_connection_count() -> int:
    raw = (os.getenv("NEWSLIQUID_WSS_CONNECTIONS") or "").strip()
    try:
        n = int(raw) if raw else DEFAULT_CONNECTIONS
    except ValueError:
        n = DEFAULT_CONNECTIONS
    return max(1, min(8, n))


def is_keepalive_timeout(exc: BaseException) -> bool:
    text = f"{type(exc).__name__} {exc}".lower()
    return (
        "1011" in text
        or "keepalive ping timeout" in text
        or "ping timeout" in text
    )


def _payload_dedup_key(payload: dict[str, Any]) -> str:
    """Stable key for in-process dedup across the hot standby sockets."""
    params = payload.get("params") if isinstance(payload.get("params"), dict) else payload
    if not isinstance(params, dict):
        params = {}
    params = normalize_trigger_params(params)
    provider_id = provider_strategy_id_from_params(params)
    raw = (
        str(params.get("id") or "")
        or f"{provider_id}:{params.get('createdAt') or ''}:{params.get('text') or ''}"
    )
    digest = hashlib.sha256(raw.encode("utf-8", errors="ignore")).hexdigest()[:24]
    method = str(payload.get("method") or "")
    return f"{method}:{provider_id}:{digest}"


@dataclass
class ConnStatus:
    index: int
    role: str
    connected: bool = False
    connected_at: float | None = None
    last_error: str = ""
    last_close_reason: str = ""
    # Last inbound provider app frame (TEXT); protocol PONGs never count.
    last_frame_at: float | None = None
    # Why the socket last (re)connected: start|error|1011|max_age|silence|
    # closed|stop. Survives a successful reconnect — it is history for /health.
    last_reconnect_reason: str = "start"

    @property
    def connected_age_s(self) -> float | None:
        if not self.connected or self.connected_at is None:
            return None
        return max(0.0, time.time() - self.connected_at)

    @property
    def last_frame_age_s(self) -> float | None:
        if not self.connected or self.last_frame_at is None:
            return None
        return max(0.0, time.time() - self.last_frame_at)

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "role": self.role,
            "connected": self.connected,
            "connected_age_s": self.connected_age_s,
            "last_error": self.last_error,
            "last_close_reason": self.last_close_reason,
            "last_frame_age_s": self.last_frame_age_s,
            "last_reconnect_reason": self.last_reconnect_reason,
        }


class _EventDeduper:
    def __init__(self, *, ttl_s: float = DEDUP_TTL_S, max_size: int = DEDUP_MAX) -> None:
        self._ttl_s = ttl_s
        self._max_size = max_size
        self._seen: OrderedDict[str, float] = OrderedDict()
        self._lock = asyncio.Lock()

    async def seen_before(self, key: str) -> bool:
        now = time.time()
        async with self._lock:
            while self._seen:
                oldest_key, ts = next(iter(self._seen.items()))
                if now - ts <= self._ttl_s:
                    break
                self._seen.popitem(last=False)
            if key in self._seen:
                self._seen.move_to_end(key)
                self._seen[key] = now
                return True
            self._seen[key] = now
            while len(self._seen) > self._max_size:
                self._seen.popitem(last=False)
            return False


@dataclass
class NewsLiquidWSSPool:
    """1 primary + N-1 always-hot standbys; all stay connected from boot."""

    on_message: MessageHandler
    connection_count: int = field(default_factory=wss_connection_count)
    on_connection_lost: ConnectionLostHandler | None = None
    _tasks: list[asyncio.Task[None]] = field(default_factory=list, init=False)
    _stop: asyncio.Event = field(default_factory=asyncio.Event, init=False)
    _statuses: list[ConnStatus] = field(default_factory=list, init=False)
    _deduper: _EventDeduper = field(default_factory=_EventDeduper, init=False)
    _active_index: int = field(default=0, init=False)

    def __post_init__(self) -> None:
        n = max(1, int(self.connection_count))
        self.connection_count = n
        self._statuses = [
            ConnStatus(index=i, role="primary" if i == 0 else "standby")
            for i in range(n)
        ]

    @property
    def connected_count(self) -> int:
        return sum(1 for s in self._statuses if s.connected)

    @property
    def connected_age_s(self) -> float | None:
        ages = [s.connected_age_s for s in self._statuses if s.connected_age_s is not None]
        return max(ages) if ages else None

    @property
    def active_index(self) -> int:
        return self._active_index

    @property
    def last_frame_age_s(self) -> float | None:
        """Freshest provider-frame evidence across connected sockets."""
        ages = [
            s.last_frame_age_s
            for s in self._statuses
            if s.connected and s.last_frame_age_s is not None
        ]
        return min(ages) if ages else None

    def status_snapshot(self) -> dict[str, Any]:
        return {
            "connected_count": self.connected_count,
            "connection_count": self.connection_count,
            "active_index": self._active_index,
            "standby_coverage_ok": self.connected_count >= min(2, self.connection_count),
            "last_frame_age_s": self.last_frame_age_s,
            "connections": [s.to_dict() for s in self._statuses],
        }

    def start(self) -> None:
        if self._tasks and not all(t.done() for t in self._tasks):
            return
        self._stop.clear()
        self._tasks = [
            asyncio.create_task(self._conn_loop(i), name=f"newsliquid-wss-{i}")
            for i in range(self.connection_count)
        ]

    async def stop(self) -> None:
        self._stop.set()
        for task in self._tasks:
            task.cancel()
        for task in self._tasks:
            try:
                await task
            except asyncio.CancelledError:
                pass
        self._tasks = []
        for status in self._statuses:
            status.connected = False
            status.connected_at = None
            status.last_frame_at = None
            status.last_reconnect_reason = "stop"

    def _pick_active(self) -> None:
        """Prefer primary when up; otherwise first connected standby."""
        if self._statuses and self._statuses[0].connected:
            self._active_index = 0
            return
        for status in self._statuses:
            if status.connected:
                self._active_index = status.index
                return
        self._active_index = 0

    async def _emit_connection_lost(
        self,
        *,
        index: int,
        reason: str,
        exc: BaseException,
    ) -> None:
        if self.on_connection_lost is None:
            return
        payload = {
            "index": index,
            "role": self._statuses[index].role if index < len(self._statuses) else "",
            "reason": reason,
            "error": str(exc) or repr(exc),
            "connected_count": self.connected_count,
            "active_index": self._active_index,
            "keepalive_timeout": reason == "1011",
        }
        try:
            await self.on_connection_lost(payload)
        except Exception as hook_exc:  # noqa: BLE001
            logger.warning("on_connection_lost hook failed: %s", hook_exc)

    async def _handle_message(self, index: int, payload: dict[str, Any]) -> None:
        key = _payload_dedup_key(payload)
        if await self._deduper.seen_before(key):
            return
        await self.on_message(payload)

    async def _rotation_monitor(self, index: int, ws: Any) -> None:
        """Per-socket intentional rotation; independent across hot sockets.

        Closes the socket cleanly (code 1000) when ``socket_rotation_reason``
        fires. A clean close ends the receive loop without an exception, so
        the outer loop reconnects immediately on the no-backoff path, and the
        deduper absorbs any overlap between old and new socket.
        """
        max_age = wss_max_conn_age_s()
        silence = wss_silence_recycle_s()
        if max_age <= 0 and silence <= 0:
            return
        status = self._statuses[index]
        while True:
            await asyncio.sleep(ROTATION_CHECK_S)
            if self._stop.is_set() or getattr(ws, "closed", False):
                return
            connected_at = status.connected_at
            if connected_at is None:
                return
            now = time.time()
            reason = socket_rotation_reason(
                now=now,
                connected_at=connected_at,
                last_frame_at=status.last_frame_at,
                index=index,
                max_conn_age_s=max_age,
                silence_recycle_s=silence,
            )
            if reason is None:
                continue
            frame_age = (
                f"{now - status.last_frame_at:.0f}"
                if status.last_frame_at is not None
                else "never"
            )
            logger.info(
                "NewsLiquid WSS %s conn=%d rotating reason=%s age_s=%.0f frame_age_s=%s",
                status.role,
                index,
                reason,
                now - connected_at,
                frame_age,
            )
            status.last_close_reason = reason
            status.last_reconnect_reason = reason
            try:
                await ws.close(code=1000, reason=f"conduence-{reason}-rotation")
            except Exception as exc:  # noqa: BLE001
                logger.debug("rotation close failed conn=%d: %s", index, exc)
            return

    async def _conn_loop(self, index: int) -> None:
        if index > 0:
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=STAGGER_S * index)
                return
            except asyncio.TimeoutError:
                pass

        url = newsliquid_wss_url()
        if not url:
            logger.error("NewsLiquid WSS URL not configured")
            return
        try:
            import websockets
        except ImportError:
            logger.error("websockets package missing")
            return

        status = self._statuses[index]
        role = status.role
        backoff = 1.0

        while not self._stop.is_set():
            try:
                async with websockets.connect(
                    url,
                    ping_interval=PING_INTERVAL_S,
                    ping_timeout=PING_TIMEOUT_S,
                    open_timeout=OPEN_TIMEOUT_S,
                    close_timeout=5,
                ) as ws:
                    status.connected = True
                    status.connected_at = time.time()
                    status.last_frame_at = None
                    status.last_error = ""
                    status.last_close_reason = ""
                    backoff = 1.0
                    self._pick_active()
                    logger.info(
                        "NewsLiquid WSS %s conn=%d connected reason=%s (pool=%d/%d active=%d)",
                        role,
                        index,
                        status.last_reconnect_reason,
                        self.connected_count,
                        self.connection_count,
                        self._active_index,
                    )
                    # Never news.subscribe (billed firehose / pushIds).
                    # Explicitly unsubscribe in case the token/session retained
                    # a prior feed subscription. strategy.triggered is auto-pushed.
                    try:
                        await ws.send(
                            json.dumps(
                                {
                                    "jsonrpc": "2.0",
                                    "id": 1,
                                    "method": "news.unsubscribe",
                                    "params": {},
                                }
                            )
                        )
                    except Exception as exc:  # noqa: BLE001
                        logger.debug("news.unsubscribe skipped conn=%d: %s", index, exc)
                    rotation_task = asyncio.create_task(
                        self._rotation_monitor(index, ws),
                        name=f"newsliquid-wss-rotate-{index}",
                    )
                    try:
                        async for raw in ws:
                            if self._stop.is_set():
                                break
                            # Any inbound app frame is provider-liveness
                            # evidence; protocol PONGs never surface here.
                            status.last_frame_at = time.time()
                            try:
                                payload = (
                                    json.loads(raw) if isinstance(raw, (str, bytes)) else raw
                                )
                            except Exception:  # noqa: BLE001
                                continue
                            if not isinstance(payload, dict):
                                continue
                            if (
                                "result" in payload
                                and payload.get("id") is not None
                                and "method" not in payload
                            ):
                                continue
                            await self._handle_message(index, payload)
                    finally:
                        rotation_task.cancel()
                # Clean exit (intentional rotation or server-side close):
                # reconnect immediately — the no-backoff path. Backoff sleeps
                # live only in the exception handler below.
                status.connected = False
                status.connected_at = None
                status.last_frame_at = None
                if status.last_close_reason not in ("max_age", "silence"):
                    status.last_close_reason = "closed"
                status.last_reconnect_reason = status.last_close_reason
                self._pick_active()
                logger.info(
                    "NewsLiquid WSS %s conn=%d closed reason=%s; reconnecting",
                    role,
                    index,
                    status.last_reconnect_reason,
                )
            except asyncio.CancelledError:
                status.connected = False
                status.connected_at = None
                status.last_frame_at = None
                raise
            except Exception as exc:  # noqa: BLE001
                status.connected = False
                status.connected_at = None
                status.last_frame_at = None
                keepalive = is_keepalive_timeout(exc)
                reason = "1011" if keepalive else "error"
                status.last_error = str(exc) or repr(exc)
                status.last_close_reason = reason
                status.last_reconnect_reason = reason
                self._pick_active()
                local = self.connected_count
                if keepalive:
                    logger.warning(
                        "NewsLiquid WSS %s conn=%d closed code=1011; "
                        "switching to standby connected_local=%d active=%d; "
                        "reconnecting dead socket immediately",
                        role,
                        index,
                        local,
                        self._active_index,
                    )
                    await self._emit_connection_lost(index=index, reason="1011", exc=exc)
                    backoff = 0.0
                else:
                    logger.warning(
                        "NewsLiquid WSS %s conn=%d error: %s; "
                        "connected_local=%d active=%d; reconnecting in %.1fs",
                        role,
                        index,
                        exc,
                        local,
                        self._active_index,
                        backoff,
                    )
                    await self._emit_connection_lost(index=index, reason="error", exc=exc)
                if backoff > 0:
                    try:
                        await asyncio.wait_for(self._stop.wait(), timeout=backoff)
                        break
                    except asyncio.TimeoutError:
                        pass
                    backoff = min(60.0, max(1.0, backoff) * 2)
                    backoff *= 0.75 + (0.5 * (time.time() % 1))
                else:
                    # Yield the event loop once, then reconnect with no delay.
                    await asyncio.sleep(0)


# Back-compat alias used by older imports/tests.
class NewsLiquidWSSClient(NewsLiquidWSSPool):
    """Alias: single-connection pool (connection_count may still be overridden)."""

    def __init__(self, on_message: MessageHandler, **kwargs: Any) -> None:
        super().__init__(on_message=on_message, **kwargs)
