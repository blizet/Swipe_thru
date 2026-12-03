"""Memory listing, history, and forget operations.

Extracted from the former monolith app/api/server.py (cleanup.md Phase 2).
"""
from __future__ import annotations

from fastapi import APIRouter

from api.deps import (
    ApiError,
    AuthedUser,
    Depends,
    JSONResponse,
    Request,
    USER_GRAPH_ID,
    _scrub_polymarket_turns_from_session_history,
    asyncio,
    config_status,
    get_current_user,
    get_session,
    get_session_graph_payload,
    get_user_graph,
    invalidate_session_graph_cache,
    is_user_session_graph,
    logger,
    memory_turn_by_episode_uuid,
    refresh_from_zep,
    remove_turn_by_episode_uuid,
    zep,
)

router = APIRouter()

@router.get("/api/memories")

def memories(user: AuthedUser = Depends(get_current_user)):

    """Graph node summaries for the CONTEXT memories panel."""

    if not config_status.ready or zep is None:

        return JSONResponse({"memories": [], "error": "API keys are not configured."})

    try:

        graph = get_session_graph_payload(user.user_id) or {}
        if not graph.get("nodes") and zep is not None:
            graph = refresh_from_zep(zep, user.user_id)

        items = []

        for node in graph.get("nodes", []):

            summary = (node.get("summary") or node.get("name") or "").strip()

            if not summary:

                continue

            items.append({

                "id": node.get("id"),

                "summary": summary,

                "label": node.get("label") or "Entity",

                "name": node.get("name") or "",

            })

        return JSONResponse({"memories": items[:30]})

    except Exception as exc:

        return JSONResponse({"memories": [], "error": str(exc)})


@router.get("/api/user")

def user_info(user: AuthedUser = Depends(get_current_user)):

    if not config_status.ready or zep is None:

        return JSONResponse({"error": "not configured"}, status_code=503)

    try:

        u = zep.user.get(user_id=user.user_id)

        node_resp = zep.user.get_node(user_id=user.user_id)

        summary = node_resp.node.summary if node_resp and node_resp.node else None

        return JSONResponse({

            "user_id":    u.user_id,

            "first_name": u.first_name,

            "last_name":  u.last_name,

            "email":      u.email,

            "summary":    summary,

        })

    except Exception as exc:

        return JSONResponse({"error": str(exc)}, status_code=502)


@router.get("/api/history")

def history(user: AuthedUser = Depends(get_current_user)):
    session = get_session(user.user_id)
    # Strip any Markets-desk turns that previously leaked into Session history.
    cleaned = _scrub_polymarket_turns_from_session_history(
        list(session.conversation_history)
    )
    if len(cleaned) != len(session.conversation_history):
        session.conversation_history[:] = cleaned
    return JSONResponse({"messages": session.conversation_history})


@router.post("/api/memory/forget")
async def forget_memory(
    request: Request,
    user: AuthedUser = Depends(get_current_user),
):
    """Delete one ingested Session-mode turn from Zep and local history."""
    body = await request.json()
    episode_uuid = str(body.get("episode_uuid") or "").strip()
    if not episode_uuid:
        return JSONResponse({"error": "episode_uuid required"}, status_code=400)

    session = get_session(user.user_id)
    memory_turn = memory_turn_by_episode_uuid(
        session.conversation_history, episode_uuid
    )
    if memory_turn is None:
        return JSONResponse({"error": "Unknown episode"}, status_code=404)

    memory_graph_id = str(memory_turn.get("graph_id") or USER_GRAPH_ID)
    memory_graph_cache_key = str(
        memory_turn.get("graph_cache_key") or user.user_id
    )
    if is_user_session_graph(memory_graph_id):
        memory_client = zep
    else:
        graph = get_user_graph(user.user_id, memory_graph_id)
        if graph is None:
            return JSONResponse({"error": "Memory graph no longer exists"}, status_code=404)
        memory_graph_cache_key = graph.zep_user_id
        memory_client = zep

    if memory_client is None:
        return JSONResponse({"error": "Memory graph unavailable"}, status_code=503)

    from graph.zep_client import delete_episode

    try:
        await asyncio.to_thread(delete_episode, memory_client, episode_uuid)
    except ApiError as exc:
        if exc.status_code != 404:
            logger.warning("forget episode failed episode=%s: %s", episode_uuid, exc)
            return JSONResponse({"error": str(exc)}, status_code=502)
    except Exception as exc:  # noqa: BLE001
        logger.warning("forget episode failed episode=%s: %s", episode_uuid, exc)
        return JSONResponse({"error": str(exc)}, status_code=502)

    remove_turn_by_episode_uuid(session.conversation_history, episode_uuid)
    invalidate_session_graph_cache(memory_graph_cache_key)
    return JSONResponse({"ok": True})


