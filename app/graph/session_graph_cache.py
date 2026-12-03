"""Session graph cache — periodic Zep refresh, not on every chat turn.

Multi-tenant: one cache entry per **Zep** user id (the library graph id
``sb-…-orchestrator-graph-…``), never the raw Supabase auth uuid. The
background loop resolves recently-active auth users
(``user_state.active_user_ids``) to their selected library graph's
``zep_user_id``, so a signed-in user's memory graph stays warm while they
chat without polling every registered user — and without 404ing Zep by
passing the auth uuid as if it were a Zep user.
"""
from __future__ import annotations

import asyncio
import logging
import os
import threading
import time
from dataclasses import dataclass, field
from typing import Any

from graph.graph_snapshot import fetch_user_graph_with_retry, format_graph_context_block
from zep_cloud.client import Zep

logger = logging.getLogger(__name__)

def _graph_refresh_interval_s() -> float:
    try:
        return max(30.0, float(os.getenv("GRAPH_REFRESH_INTERVAL_S", "300")))
    except ValueError:
        return 300.0


_lock = threading.Lock()
_entries: dict[str, "_CacheEntry"] = {}
_refresh_task: asyncio.Task[None] | None = None
# Single-flight de-dup: concurrent refreshes for the same user (chat panel +
# graph panel + poller all going stale together) share one Zep call instead
# of each firing their own — independent fetches were enough on their own to
# trip Zep's rate limiter.
_inflight: dict[str, threading.Event] = {}
_inflight_result: dict[str, tuple[dict[str, Any] | None, Exception | None]] = {}


@dataclass
class _CacheEntry:
    payload: dict[str, Any] | None = None
    context_block: str | None = None
    cached_at: float = field(default=0.0)


def _entry(user_id: str) -> _CacheEntry:
    if not user_id:
        raise ValueError("user_id is required for per-user graph cache")
    uid = user_id
    with _lock:
        entry = _entries.get(uid)
        if entry is None:
            entry = _CacheEntry()
            _entries[uid] = entry
        return entry


def _valid_snapshot(snapshot: dict[str, Any] | None) -> bool:
    return isinstance(snapshot, dict) and isinstance(snapshot.get("nodes"), list)


def _apply_payload(user_id: str, payload: dict[str, Any]) -> None:
    entry = _entry(user_id)
    entry.payload = payload
    entry.context_block = format_graph_context_block(payload) or None
    entry.cached_at = time.monotonic()
    logger.info(
        "session graph cache updated user=%s nodes=%d edges=%d",
        user_id,
        payload.get("node_count", len(payload.get("nodes") or [])),
        payload.get("edge_count", len(payload.get("edges") or [])),
    )


def refresh_from_zep(zep: Zep, user_id: str) -> dict[str, Any]:
    """Fetch graph from Zep and update that user's in-process cache.

    Only one thread per user actually calls Zep at a time; concurrent
    callers wait for that in-flight fetch and share its result.
    """
    with _lock:
        event = _inflight.get(user_id)
        leader = event is None
        if leader:
            event = threading.Event()
            _inflight[user_id] = event

    if not leader:
        event.wait()
        payload, exc = _inflight_result.get(user_id, (None, None))
        if exc is not None:
            raise exc
        if payload is not None:
            return payload
        # Leader finished without recording a result — fall back to a fetch of our own.
        return fetch_user_graph_with_retry(zep, user_id)

    payload: dict[str, Any] | None = None
    exc: Exception | None = None
    try:
        payload = fetch_user_graph_with_retry(zep, user_id)
        payload["fetched_at"] = int(time.time() * 1000)
        _apply_payload(user_id, payload)
        return payload
    except Exception as caught:  # noqa: BLE001 — reraise after releasing waiters
        exc = caught
        raise
    finally:
        _inflight_result[user_id] = (payload, exc)
        with _lock:
            _inflight.pop(user_id, None)
        event.set()


def put_payload(user_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Overwrite a user's cached graph (e.g. after merging a local mutation)."""
    if not _valid_snapshot(payload):
        raise ValueError("payload must include nodes list")
    out = dict(payload)
    if not out.get("fetched_at"):
        out["fetched_at"] = int(time.time() * 1000)
    out["node_count"] = out.get("node_count") or len(out.get("nodes") or [])
    out["edge_count"] = out.get("edge_count") or len(out.get("edges") or [])
    out["has_graph"] = bool(out.get("has_graph") or out.get("nodes"))
    _apply_payload(user_id, out)
    return out


def get_payload(user_id: str) -> dict[str, Any] | None:
    return _entry(user_id).payload


def get_context_block(user_id: str) -> str | None:
    return _entry(user_id).context_block


def invalidate(user_id: str) -> None:
    """Drop one cached graph after a remote mutation."""
    entry = _entry(user_id)
    entry.payload = None
    entry.context_block = None
    entry.cached_at = 0.0
    logger.info("session graph cache invalidated user=%s", user_id)


def apply_client_snapshot(snapshot: dict[str, Any], user_id: str) -> None:
    """Merge a browser session snapshot when it is as new or newer than server cache."""
    if not _valid_snapshot(snapshot):
        return
    entry = _entry(user_id)
    client_ts = int(snapshot.get("fetched_at") or 0)
    server_ts = int((entry.payload or {}).get("fetched_at") or 0)
    if entry.payload is None or client_ts >= server_ts:
        normalized = {
            "has_graph": bool(snapshot.get("has_graph") or snapshot.get("nodes")),
            "node_count": snapshot.get("node_count") or len(snapshot.get("nodes") or []),
            "edge_count": snapshot.get("edge_count") or len(snapshot.get("edges") or []),
            "nodes": snapshot.get("nodes") or [],
            "edges": snapshot.get("edges") or [],
            "fetched_at": client_ts or int(time.time() * 1000),
        }
        _apply_payload(user_id, normalized)


def resolve_context(
    client_snapshot: dict[str, Any] | None = None,
    user_id: str | None = None,
) -> str | None:
    """Return formatted graph context for LLM prompts without live Zep reads."""
    if _valid_snapshot(client_snapshot):
        block = format_graph_context_block(client_snapshot)
        return block or None
    if not user_id:
        return None
    return _entry(user_id).context_block


def _library_zep_user_id_for_auth(auth_user_id: str) -> str | None:
    """Map a Conduence auth uuid to the active library graph's Zep user id.

    Returns ``None`` when the user has no selected/provisioned library graph.
    Never returns the auth uuid itself — that is not a Zep user id.
    """
    uid = str(auth_user_id or "").strip()
    if not uid:
        return None
    try:
        from chat.selected_graph import (
            get_active_graph_id,
            is_marker_graph,
            is_user_session_graph,
        )
        from graph.store import get_user_graph

        gid = get_active_graph_id(uid)
        if not gid or is_user_session_graph(gid):
            return None
        graph = get_user_graph(uid, gid)
        if graph is None or is_marker_graph(graph):
            return None
        zid = str(getattr(graph, "zep_user_id", "") or "").strip()
        return zid or None
    except Exception as exc:  # noqa: BLE001 — never break the refresh loop
        logger.warning(
            "resolve library zep user for refresh failed user=%s: %s", uid, exc
        )
        return None


def _zep_user_ids_to_refresh(bootstrap_auth_user_id: str | None = None) -> list[str]:
    """Zep user ids to refresh — never raw auth uuids.

    Resolves active (and optional bootstrap) auth users to their selected
    library graph ``zep_user_id``. Auth uuids are not Zep users; passing them
    to ``get_by_user_id`` 404s.
    """
    auth_ids: set[str] = set()
    boot = str(bootstrap_auth_user_id or "").strip()
    if boot:
        auth_ids.add(boot)
    try:
        from chat.user_state import active_user_ids

        auth_ids.update(active_user_ids())
    except Exception:  # noqa: BLE001 — user_state must never break the loop
        pass

    zep_ids: set[str] = set()
    for auth_uid in auth_ids:
        zid = _library_zep_user_id_for_auth(auth_uid)
        if zid:
            zep_ids.add(zid)
    return sorted(zep_ids)


async def _refresh_loop(zep: Zep, bootstrap_auth_user_id: str | None) -> None:
    while True:
        await asyncio.sleep(_graph_refresh_interval_s())
        for zid in _zep_user_ids_to_refresh(bootstrap_auth_user_id):
            try:
                await asyncio.to_thread(refresh_from_zep, zep, zid)
            except Exception as exc:  # noqa: BLE001
                logger.warning("background graph refresh failed for %s: %s", zid, exc)


async def _bootstrap_refresh(zep: Zep, bootstrap_auth_user_id: str | None) -> None:
    for zid in _zep_user_ids_to_refresh(bootstrap_auth_user_id):
        try:
            await asyncio.to_thread(refresh_from_zep, zep, zid)
        except Exception as exc:  # noqa: BLE001
            logger.warning("initial graph refresh failed for %s: %s", zid, exc)
    await _refresh_loop(zep, bootstrap_auth_user_id)


def start_background_refresh(zep: Zep, user_id: str | None = None) -> None:
    """Warm cache on startup and refresh active library graphs on an interval.

    The interval is the ``GRAPH_REFRESH_INTERVAL_S`` env var (default 300 s, floor 30 s).

    ``user_id`` is an optional bootstrap **auth** uuid (single-user mode); it is
    resolved to that user's library ``zep_user_id`` before any Zep call.
    Authenticated users are picked up automatically once they make a request.
    """
    global _refresh_task
    loop = asyncio.get_event_loop()
    if _refresh_task is not None and not _refresh_task.done():
        return
    _refresh_task = loop.create_task(_bootstrap_refresh(zep, user_id))
