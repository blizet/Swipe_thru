"""Voice WebSocket, history reset, and last-market state.

Extracted from the former monolith app/api/server.py (cleanup.md Phase 2).
"""
from __future__ import annotations

import math
from uuid import UUID, uuid4

from fastapi import APIRouter

from api.deps import (
    AuthError,
    AuthedUser,
    BRAINSTORM_MODE,
    Depends,
    JSONResponse,
    Request,
    SHAPE_MODE,
    SelectedGraphError,
    VOICE_ENABLED,
    WebSocket,
    app_state,
    asyncio,
    brainstorm_session_thread_id,
    ensure_thread,
    get_active_graph_id,
    get_current_user,
    logger,
    resolve_selected_graph,
    resolve_user_from_token,
    zep,
)
from chat.guest_access import (
    GUEST_USER_PREFIX,
    claim_guest_turn,
    guest_network_key,
    guest_voice_enabled,
    trusted_address,
)

router = APIRouter()

_GUEST_VOICE_CAP_REPLY = (
    "You've used this hour's free Brainstorm turns. Sign in to keep going."
)


def _voice_guest_client_key(websocket: WebSocket) -> str | None:
    """What the hourly brake counts this voice session by: the visitor's network,
    or ``None`` when it is not known.

    Voice is not metered in CP, so the brake is all that limits a guest. A
    voice socket carries no guest cookie and can reach the API without passing
    the frontend; counting it by the socket peer would put every guest behind
    the proxies on one counter, and counting each session alone would limit
    nothing. So without a known address there is no guest voice.
    """
    peer = websocket.client.host if websocket.client else None
    address = trusted_address(headers=websocket.headers, peer_host=peer)
    return guest_network_key(address) if address else None


@router.post("/api/voice/latency")
async def voice_latency(request: Request, user: AuthedUser = Depends(get_current_user)):
    """Accept a bounded, content-free client playback timing observation."""
    try:
        payload = await request.json()
        session_id = str(UUID(payload["voice_session_id"]))
        turn_index = payload["turn_index"]
        latency_ms = float(payload["latency_ms"])
        metric = payload.get("metric", "browser_response_ms")
        if type(turn_index) is not int or not 1 <= turn_index <= 10000:
            raise ValueError("invalid turn index")
        if not math.isfinite(latency_ms) or not 0 <= latency_ms <= 120000:
            raise ValueError("invalid latency")
        if metric not in {"browser_response_ms", "browser_stt_final_ms"}:
            raise ValueError("invalid metric")
    except (KeyError, TypeError, ValueError, AttributeError):
        return JSONResponse({"error": "Invalid voice latency payload"}, status_code=400)

    from chat.voice.voice_agent import record_browser_voice_latency

    if not record_browser_voice_latency(
        session_id, turn_index, latency_ms, metric=metric, user_id=user.user_id,
    ):
        return JSONResponse({"error": "Voice session is not active"}, status_code=404)
    return JSONResponse({"ok": True})


@router.post("/api/voice/clear")
def voice_ui_clear(user: AuthedUser = Depends(get_current_user)):
    """Clear queued voice UI payloads (called when a new voice session begins)."""
    app_state.clear_voice_ui(user_id=user.user_id)
    return JSONResponse({"ok": True})


@router.get("/api/voice/last-markets")
def voice_last_markets(user: AuthedUser = Depends(get_current_user)):
    """Return pending voice market lookup payload for voice UI card hook."""
    payload = app_state.get_pending_voice_market_lookup(user.user_id)
    if not payload:
        return JSONResponse({"action": None, "markets": []})
    client_payload = {
        k: v for k, v in payload.items()
        if k not in {"candidates", "query_tokens", "pref_tokens", "limit"}
    }
    return JSONResponse(client_payload)


@router.post("/api/voice/last-markets/clear")
def voice_last_markets_clear(user: AuthedUser = Depends(get_current_user)):
    """Clear the pending voice market payload once the client renders it."""
    app_state.clear_voice_ui(user_id=user.user_id)
    return JSONResponse({"ok": True})


def _has_voice_cp(user_id: str) -> bool:
    """Whether this account may start a metered voice session."""
    from billing.service import can_run_agent
    from billing.store import get_cp_store

    if get_cp_store() is None:
        return True
    return can_run_agent(user_id)


if VOICE_ENABLED:

    import chat.voice.voice_agent as voice_agent

    @router.websocket("/ws/voice")
    async def voice_websocket(websocket: WebSocket):
        mode = voice_agent.normalize_voice_mode(websocket.query_params.get("mode"))
        requested_graph_id = str(websocket.query_params.get("graph_id") or "").strip() or None
        token = websocket.query_params.get("token")
        guest = False
        try:
            if token:
                voice_user = resolve_user_from_token(token)
            elif mode == BRAINSTORM_MODE:
                if not guest_voice_enabled():
                    raise AuthError("Sign in to use voice.")
                # Same as guest text Brainstorm: live tools, no memory graph.
                voice_user = AuthedUser(user_id=f"{GUEST_USER_PREFIX}{uuid4()}")
                guest = True
            else:
                raise AuthError("Sign in to use Shape voice.")
        except AuthError as exc:
            # Must accept before close so browsers get a close code instead of HTTP 403.
            await websocket.accept()
            await websocket.close(code=4401, reason=str(exc)[:120])
            logger.warning("Voice WebSocket rejected: %s", exc)
            return

        # Voice is metered, so a signed-in account below the 10 CP floor cannot
        # start a session (the same gate text chat applies). With no wallet
        # store configured nothing is metered, so nothing is gated.
        if not guest and not await asyncio.to_thread(_has_voice_cp, voice_user.user_id):
            await websocket.accept()
            await websocket.close(
                code=4402,
                reason="Not enough CP for voice. Top up from Billing & Usage.",
            )
            logger.warning("Voice WebSocket rejected (below CP floor) user=%s", voice_user.user_id)
            return

        # Shape/Brainstorm voice must bind the same activated library graph as
        # text chat. Guests and Polymarket/tools may run without a memory graph.
        needs_session_graph = mode in {SHAPE_MODE, BRAINSTORM_MODE} and not guest
        voice_thread: str | None = None
        voice_zep_user_id: str | None = None
        chat_session_id: str | None = None
        guest_client = _voice_guest_client_key(websocket) if guest else None
        if guest and guest_client is None:
            # Must accept before close so browsers get a close code, not a 403.
            await websocket.accept()
            await websocket.close(code=4401, reason="Sign in to use voice.")
            logger.warning("Guest voice refused: the visitor's address is not known")
            return
        if needs_session_graph:
            if zep is None:
                await websocket.accept()
                await websocket.close(
                    code=4503,
                    reason="Memory graph is not configured (ZEP_API_KEY).",
                )
                return
            try:
                if not requested_graph_id:
                    requested_graph_id = get_active_graph_id(voice_user.user_id) or None
                selected = resolve_selected_graph(
                    user_id=voice_user.user_id,
                    graph_id=requested_graph_id,
                    memory_zep=zep,
                    required=True,
                )
            except SelectedGraphError as exc:
                await websocket.accept()
                await websocket.close(code=4400, reason=str(exc)[:120])
                logger.warning(
                    "Voice WebSocket rejected (no graph) user=%s: %s",
                    voice_user.user_id,
                    exc,
                )
                return
            if selected is None or not selected.thread_id or not selected.zep_user_id:
                await websocket.accept()
                await websocket.close(
                    code=4400,
                    reason="Select or create a memory graph before using voice.",
                )
                return
            voice_thread = selected.thread_id
            voice_zep_user_id = selected.zep_user_id
            # Continue the same durable Brainstorm session text chat uses.
            # Shape stores no session; its memories go to the graph's thread.
            try:
                if mode == BRAINSTORM_MODE:
                    from storage.brainstorm_store import get_brainstorm_store

                    bs = get_brainstorm_store()
                    if bs is not None:
                        row = bs.ensure_active_session(
                            voice_user.user_id, graph_id=selected.graph_id
                        )
                        chat_session_id = row.session_id
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "Voice chat session resolve failed user=%s mode=%s: %s",
                    voice_user.user_id,
                    mode,
                    exc,
                )
            if chat_session_id:
                session_thread = brainstorm_session_thread_id(
                    voice_zep_user_id, chat_session_id
                )
                try:
                    await asyncio.to_thread(ensure_thread, zep, session_thread, voice_zep_user_id)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("voice session thread ensure failed: %s", exc)
                voice_thread = session_thread
            logger.info(
                "Voice session graph=%s zep_user=%s thread=%s mode=%s chat_session=%s",
                selected.graph_id,
                voice_zep_user_id,
                voice_thread,
                mode,
                chat_session_id or "-",
            )
        elif guest:
            logger.info("Voice guest Brainstorm session client=%s", guest_client or "-")
        elif zep is not None:
            # Optional context for Polymarket voice when a graph is active.
            try:
                if not requested_graph_id:
                    requested_graph_id = get_active_graph_id(voice_user.user_id) or None
                selected = resolve_selected_graph(
                    user_id=voice_user.user_id,
                    graph_id=requested_graph_id,
                    memory_zep=zep,
                    required=False,
                )
            except SelectedGraphError:
                selected = None
            if selected is not None and selected.thread_id and selected.zep_user_id:
                voice_thread = selected.thread_id
                voice_zep_user_id = selected.zep_user_id

        await websocket.accept()
        try:
            try:
                voice_session_id = str(UUID(websocket.query_params.get("voice_session_id") or ""))
            except ValueError:
                voice_session_id = str(uuid4())

            def claim_turn() -> bool:
                if not guest_client:
                    return True
                return claim_guest_turn(guest_client)

            await voice_agent.start_voice_session(
                websocket,
                mode=mode,
                user_id=voice_user.user_id,
                thread_id=voice_thread,
                zep_user_id=voice_zep_user_id,
                chat_session_id=chat_session_id,
                voice_session_id=voice_session_id,
                guest_turn_claimer=claim_turn if guest else None,
                guest_cap_reply=_GUEST_VOICE_CAP_REPLY if guest else None,
            )
        except Exception:
            logger.exception("Voice WebSocket session failed")
