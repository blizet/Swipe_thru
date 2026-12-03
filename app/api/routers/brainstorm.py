"""Brainstorm session CRUD and message history.

Extracted from the former monolith app/api/server.py (cleanup.md Phase 2).
"""
from __future__ import annotations

import asyncio
import json
import logging
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING

from fastapi import APIRouter
from starlette.background import BackgroundTasks

from api.deps import (
    Any,
    AuthedUser,
    Depends,
    JSONResponse,
    Request,
    get_current_user,
)
from chat.brainstorm.ui_payload import brainstorm_ui_payload
from chat.history_window import BRAINSTORM_HISTORY_MESSAGES

if TYPE_CHECKING:
    from storage.brainstorm_store import MessageTurn

logger = logging.getLogger(__name__)

router = APIRouter()


def _prepare_session_graph(zep_user_id: str, session_id: str | None) -> None:
    """After the response: get the session's Zep side ready before its first turn.

    A new session gets its thread now, so no turn has to check for it; Zep
    warms the user graph when a thread is created. An existing session being
    reopened only needs the warm. Best effort: the first turn still works, a
    little slower, if this fails.
    """
    from api import deps
    from graph.identity import brainstorm_session_thread_id
    from graph.zep_client import ensure_thread, warm_user

    zep = deps.zep
    if zep is None or not zep_user_id:
        return
    try:
        if session_id:
            ensure_thread(zep, brainstorm_session_thread_id(zep_user_id, session_id), zep_user_id)
        else:
            warm_user(zep, zep_user_id)
    except Exception:  # noqa: BLE001
        logger.warning("brainstorm session graph prepare failed", exc_info=True)


def _library_graph(user_id: str, graph_id: str) -> Any:
    """The session's library graph row, or None. The signed session copy
    always needs it, for the graph binding a turn then skips reading."""
    from graph.store import get_user_graph

    if not graph_id:
        return None
    try:
        return get_user_graph(user_id, graph_id)
    except Exception:  # noqa: BLE001
        logger.warning("brainstorm library graph read failed", exc_info=True)
        return None


def _signed_session_state(row: Any, messages: list[dict[str, Any]], graph: Any) -> dict[str, Any] | None:
    """The copy the page sends back with this session's next turn, so that
    turn reads nothing. ``None`` without a provisioned graph."""
    from api.deps import _scrub_polymarket_turns_from_session_history
    from chat.brainstorm import session_state as brainstorm_state
    from core import utc_clock

    keys = brainstorm_state.signing_keys()
    zep_user_id = str(getattr(graph, "zep_user_id", "") or "") if graph else ""
    thread_id = str(getattr(graph, "thread_id", "") or "") if graph else ""
    if not keys or not zep_user_id or not thread_id:
        return None
    state = brainstorm_state.SessionState.from_stored(
        row,
        _scrub_polymarket_turns_from_session_history(list(messages)),
        graph_id=row.graph_id,
        zep_user_id=zep_user_id,
        graph_thread_id=thread_id,
    )
    return brainstorm_state.sign(state, key=keys[0], issued_at=utc_clock.utc_now())

# A guest's chat, carried into the account at sign-in. The guest route only
# ever produces these display blocks, so an imported turn carries nothing else.
_GUEST_UI_KEYS = ("live_sources", "tool_usage", "market_cards")
_IMPORT_TURN_CHARS = 8_000
_IMPORT_UI_CHARS = 64_000


def _imported_ui_payload(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict) or raw.get("version") != 1:
        return None
    data = raw.get("data")
    if not isinstance(data, dict):
        return None
    payload = brainstorm_ui_payload(
        {key: data[key] for key in _GUEST_UI_KEYS if key in data}
    )
    if payload is None or len(json.dumps(payload, default=str)) > _IMPORT_UI_CHARS:
        return None
    return payload


def _imported_turns(raw: Any) -> list[MessageTurn]:
    """A guest's Brainstorm turns, as the page sends them, fit to store.

    Only user and assistant text survives, each turn capped. An assistant turn
    keeps the cards it was shown with, limited to what the guest route
    produces. Only the prompt's window of recent turns is taken; the store
    trims further to its own cap.
    """
    if not isinstance(raw, list):
        return []
    turns: list[MessageTurn] = []
    for row in raw:
        if not isinstance(row, dict):
            continue
        role = str(row.get("role") or "").strip().lower()
        content = str(row.get("content") or "").strip()[:_IMPORT_TURN_CHARS]
        if role not in ("user", "assistant") or not content:
            continue
        ui_payload = (
            _imported_ui_payload(row.get("ui_payload")) if role == "assistant" else None
        )
        turns.append((role, content, ui_payload) if ui_payload else (role, content))
    return turns[-BRAINSTORM_HISTORY_MESSAGES:]


def _requested_session_id(raw: Any) -> str | None:
    """The id the page gave a chat it opened before this request landed.

    None when the page left the id to the store. Anything but a UUID raises
    ValueError, so a malformed id is refused rather than stored.
    """
    if raw is None or raw == "":
        return None
    return str(uuid.UUID(str(raw)))


def _library_graph_id(request: Request, body: dict[str, Any] | None, user: AuthedUser) -> str:
    from chat.selected_graph import SelectedGraphError, resolve_selected_graph

    requested = str(
        (body or {}).get("graph_id") or request.query_params.get("graph_id") or ""
    ).strip()
    try:
        selected = resolve_selected_graph(
            user_id=user.user_id,
            graph_id=requested or None,
            memory_zep=None,
            required=True,
        )
    except SelectedGraphError as exc:
        raise ValueError(str(exc)) from exc
    if selected is None:
        raise ValueError("Select or create a knowledge graph first.")
    return selected.graph_id

def _brainstorm_session_to_dict(row: Any, *, active_id: str | None) -> dict[str, Any]:
    return {
        "session_id": row.session_id,
        "title": row.title,
        "thesis_preview": row.thesis_preview,
        "current_thesis": row.current_thesis,
        "thesis_version_count": len(row.thesis_versions),
        "considered_node_names": row.considered_node_names,
        "considered_edge_ids": row.considered_edge_ids,
        "message_count": row.message_count,
        "status": row.status,
        "graph_id": getattr(row, "graph_id", "") or "",
        "is_active": row.session_id == active_id,
        "created_at": row.created_at,
        "updated_at": row.updated_at,
    }


#: Most chats one listing request may ask for.
_MAX_PAGE = 100


def _page_limit(raw: Any) -> int | None:
    """The page size a listing asked for; ``None`` lists every chat."""
    try:
        limit = int(str(raw).strip())
    except (TypeError, ValueError):
        return None
    return max(1, min(limit, _MAX_PAGE))


@router.get("/api/brainstorm/sessions")
def brainstorm_sessions(request: Request, user: AuthedUser = Depends(get_current_user)):
    """List the caller's brainstorm threads in one memory, newest first.

    ``limit`` returns that many (the sidebar shows a few and asks for more);
    ``has_more`` says whether more exist. ``session_id`` lists just that chat,
    to ask whether it belongs to this memory without paging to it. With
    neither, every chat comes back.
    """
    from storage.brainstorm_store import get_brainstorm_store

    bs = get_brainstorm_store()
    if bs is None:
        return JSONResponse({"sessions": [], "has_more": False})
    requested = str(request.query_params.get("graph_id") or "").strip()
    limit = _page_limit(request.query_params.get("limit"))
    only = str(request.query_params.get("session_id") or "").strip() or None
    # One more than the page shows says whether there is a next page.
    page = {"limit": limit + 1 if limit is not None else None, "session_id": only}
    # Graph check, active id and listing are independent reads; run them
    # together so the sidebar waits for the slowest one, not their sum.
    with ThreadPoolExecutor(max_workers=3) as pool:
        active_future = pool.submit(bs.get_active_session_id, user.user_id)
        rows_future = (
            pool.submit(bs.list_sessions, user.user_id, graph_id=requested, **page)
            if requested
            else None
        )
        try:
            graph_id = _library_graph_id(request, None, user)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        if rows_future is not None and graph_id == requested:
            rows = rows_future.result()
        else:
            rows = bs.list_sessions(user.user_id, graph_id=graph_id, **page)
        active_id = active_future.result()
    has_more = limit is not None and len(rows) > limit
    sessions = [
        _brainstorm_session_to_dict(row, active_id=active_id)
        for row in (rows[:limit] if limit is not None else rows)
    ]
    return JSONResponse(
        {"sessions": sessions, "active_session_id": active_id, "has_more": has_more}
    )


@router.post("/api/brainstorm/sessions")
async def create_brainstorm_session(
    request: Request,
    user: AuthedUser = Depends(get_current_user),
):
    """Start a new brainstorm thread and make it the active one.

    ``messages`` (optional) seeds it with a guest's chat from before sign-in,
    so the next turn continues that conversation. ``session_id`` (optional)
    is the id the page already opened the chat under, so New chat doesn't
    wait for this request.
    """
    from storage.brainstorm_store import get_brainstorm_store

    bs = get_brainstorm_store()
    if bs is None:
        return JSONResponse({"error": "Session storage is not configured."}, status_code=503)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    if not isinstance(body, dict):
        body = {}
    try:
        session_id = _requested_session_id(body.get("session_id"))
    except ValueError:
        return JSONResponse({"error": "session_id must be a UUID."}, status_code=400)
    # Every step is a blocking storage round trip. Run them off the event
    # loop so the page's other requests aren't queued behind them.
    return await asyncio.to_thread(
        _create_brainstorm_session, request, body, user, bs, session_id
    )


def _create_brainstorm_session(
    request: Request,
    body: dict[str, Any],
    user: AuthedUser,
    bs: Any,
    session_id: str | None,
) -> JSONResponse:
    from storage.user_profile_store import ensure_user_profile

    # The v2 schema anchors brainstorm sessions to a user-owned graph; make
    # sure the profile row (FK target) exists before creating one.
    ensure_user_profile(user)
    title = str(body.get("title") or "").strip()
    turns = _imported_turns(body.get("messages"))
    try:
        graph_id = _library_graph_id(request, body, user)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    session = bs.create_session(
        user.user_id, title=title, graph_id=graph_id, session_id=session_id or ""
    )
    if turns:
        bs.append_messages(session.session_id, user.user_id, turns)
        session = bs.get_session(session.session_id) or session
    bs.set_active_session_id(user.user_id, session.session_id)
    graph = _library_graph(user.user_id, graph_id)
    payload = _brainstorm_session_to_dict(session, active_id=session.session_id)
    # A chat seeded with a guest's turns reads them on its first turn instead.
    payload["session_state"] = None if turns else _signed_session_state(session, [], graph)
    zep_user_id = str(getattr(graph, "zep_user_id", "") or "") if graph else ""
    after = BackgroundTasks()
    if zep_user_id:
        after.add_task(_prepare_session_graph, zep_user_id, session.session_id)
    return JSONResponse(payload, status_code=201, background=after)


@router.patch("/api/brainstorm/sessions/{session_id}")
async def update_brainstorm_session(
    session_id: str,
    request: Request,
    user: AuthedUser = Depends(get_current_user),
):
    """Rename or archive/reactivate a brainstorm thread."""
    from storage.brainstorm_store import get_brainstorm_store

    bs = get_brainstorm_store()
    if bs is None:
        return JSONResponse({"error": "Session storage is not configured."}, status_code=503)
    row = bs.get_session(session_id)
    if row is None or row.user_id != user.user_id:
        return JSONResponse({"error": "Unknown session"}, status_code=404)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    fields: dict[str, Any] = {}
    if "title" in (body or {}):
        title = str(body.get("title") or "").strip()
        if title:
            fields["title"] = title
    if "status" in (body or {}):
        status = str(body.get("status") or "").strip()
        if status in ("active", "archived"):
            fields["status"] = status
    if fields:
        bs.update_session(session_id, **fields)
        row = bs.get_session(session_id) or row
    active_id = bs.get_active_session_id(user.user_id)
    return JSONResponse(_brainstorm_session_to_dict(row, active_id=active_id))


@router.delete("/api/brainstorm/sessions/{session_id}")
def delete_brainstorm_session(
    session_id: str,
    user: AuthedUser = Depends(get_current_user),
):
    """Delete a brainstorm thread and its messages."""
    from storage.brainstorm_store import get_brainstorm_store

    bs = get_brainstorm_store()
    if bs is None:
        return JSONResponse({"error": "Session storage is not configured."}, status_code=503)
    row = bs.get_session(session_id)
    if row is None or row.user_id != user.user_id:
        return JSONResponse({"error": "Unknown session"}, status_code=404)
    bs.delete_session(session_id)
    return JSONResponse({"deleted": True, "session_id": session_id})


@router.get("/api/brainstorm/sessions/{session_id}/messages")
def brainstorm_session_messages(
    session_id: str,
    user: AuthedUser = Depends(get_current_user),
):
    from storage.brainstorm_store import get_brainstorm_store

    bs = get_brainstorm_store()
    if bs is None:
        return JSONResponse({"messages": []})
    row, messages = bs.get_session_with_messages(session_id)
    if row is None or row.user_id != user.user_id:
        return JSONResponse({"error": "Unknown session"}, status_code=404)
    graph = _library_graph(user.user_id, getattr(row, "graph_id", "") or "")
    after = BackgroundTasks()
    zep_user_id = str(getattr(graph, "zep_user_id", "") or "") if graph else ""
    if zep_user_id:
        # Reopening a chat is the moment the next search becomes likely.
        after.add_task(_prepare_session_graph, zep_user_id, None)
    return JSONResponse(
        {
            "session_id": session_id,
            "messages": messages,
            "current_thesis": row.current_thesis,
            "thesis_versions": row.thesis_versions,
            "considered_node_names": row.considered_node_names,
            "considered_edge_ids": row.considered_edge_ids,
            "session_state": _signed_session_state(row, messages, graph),
        },
        background=after,
    )


