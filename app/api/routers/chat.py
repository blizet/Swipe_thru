"""Regular chat and Brainstorm streaming.

Extracted from the former monolith app/api/server.py (cleanup.md Phase 2).
"""
from __future__ import annotations

import functools
import os
import threading
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from fastapi import APIRouter

from chat.brainstorm import session_state as brainstorm_state
from chat.brainstorm.market_lookup import parse_selections
from chat.brainstorm.session_state import SessionState
from chat.brainstorm.session_summary import fold_summary, run_quietly
from chat.brainstorm.working_set import WorkingSet, render_for_reply, render_session_memory
from billing.turn_usage import TurnMeter, current_meter, metering, unmetered
from chat import guest_budget
from chat.brainstorm.agent import memoryless_prompt_chars
from chat.brainstorm.tool_policy import withhold_tools
from chat.guest_access import (
    GUEST_COOKIE,
    GUEST_COOKIE_MAX_AGE,
    GuestIdentity,
    brake_key,
    claim_guest_turn,
    guest_identity,
    guest_turn_available,
)
from chat.guardrails.turn_classifier import (
    TurnClassification,
    classify_brainstorm_turn,
    merged_classifier_enabled,
)
from chat.history_window import trim_brainstorm_history
from chat.shape.agent import search_graph_for_shape
from core import utc_clock
from core.telemetry import incr
from graph.graph_snapshot import attach_whole_graph
from api.deps import (
    AgentRegistry,
    Any,
    ApiError,
    AuthedUser,
    BRAINSTORM_MODE,
    Depends,
    INPUT_GUARDRAIL_TRIPWIRE_REPLY,
    InputGuardrailResult,
    JSONResponse,
    Request,
    SHAPE_MODE,
    SelectedGraphError,
    StreamingResponse,
    UserSession,
    Zep,
    _STREAM_STAGE_LABELS,
    _brainstorm_ui_payload,
    _scrub_polymarket_turns_from_session_history,
    app_state,
    apply_client_snapshot,
    asyncio,
    brainstorm_session_thread_id,
    compose_thesis_for_save,
    config_status,
    display_family_for_tool,
    distill_memory_text,
    ensure_thread,
    generate_discussion_reply_with_tools,
    generate_shape_reply,
    get_active_graph_id,
    get_current_user,
    get_session,
    get_session_graph_payload,
    invalidate_session_graph_cache,
    is_contextual_memory_affirmation,
    is_memory_save_refusal,
    is_shape_recall_question,
    is_thesis_save_request,
    is_user_session_graph,
    json,
    logger,
    normalize_chat_mode,
    perf_counter,
    prepare_discussion_turn,
    prompt_graph_evidence,
    re,
    refresh_from_zep,
    resolve_selected_graph,
    resolve_session_graph_context,
    run_input_guardrail,
    sanitize_prose_no_dashes,
    save_shape_message_to_zep,
    set_active_graph_id,
    settings,
    should_skip_zep_ingest,
    stream_discussion_reply,
    suppress,
    thesis_memory_text,
    tool_display_label,
    zep,
)

router = APIRouter()

# Words that mark a turn as stating or testing a view worth drafting as a
# thesis. "will" used to be here, and it matched nearly every question.
_THESIS_SIGNAL_RE = re.compile(
    r"\b(thesis|believe|expect|bullish|bearish|priced)\b", re.IGNORECASE
)

# What a stream shows when a turn fails. The exception itself goes to the log;
# its text can carry provider URLs, ids or stack detail the user should not see.
_STREAM_FAILED_MESSAGE = "Couldn't finish this reply. Please try again."


@dataclass(frozen=True)
class _GraphBinding:
    """The library graph a Brainstorm turn runs against."""

    graph_id: str
    zep_user_id: str
    thread_id: str


def _verified_session_state(body: dict[str, Any], user_id: str) -> SessionState | None:
    """The session copy the page sent back, if this process signed it for this
    user, session and graph recently. ``None`` means the turn reads instead."""
    keys = brainstorm_state.signing_keys()
    session_id = str(body.get("brainstorm_session_id") or "").strip()
    graph_id = str(body.get("graph_id") or "").strip()
    if not keys or not session_id or not graph_id:
        return None
    state = brainstorm_state.verify(
        body.get("session_state"),
        keys=keys,
        now=utc_clock.utc_now(),
        user_id=user_id,
        session_id=session_id,
        graph_id=graph_id,
    )
    # A summary was being written when this copy was made; the row has it now.
    if state is not None and state.summary_pending:
        return None
    return state


def _signed_session_state(state: SessionState | None) -> dict[str, Any] | None:
    keys = brainstorm_state.signing_keys()
    if state is None or not keys:
        return None
    return brainstorm_state.sign(state, key=keys[0], issued_at=utc_clock.utc_now())


def _session_state_from_row(
    row: Any, messages: list[dict[str, Any]], binding: _GraphBinding
) -> SessionState:
    return SessionState.from_stored(
        row,
        messages,
        graph_id=binding.graph_id,
        zep_user_id=binding.zep_user_id,
        graph_thread_id=binding.thread_id,
    )


async def _read_session_state(
    bs: Any,
    *,
    user_id: str,
    requested_session_id: str | None,
    title_hint: str,
    binding: _GraphBinding,
) -> SessionState:
    """One read of the session a turn names, or the active one when it names
    none it owns. The path a turn takes without a valid signed copy."""
    row, stored = (
        await asyncio.to_thread(bs.get_session_with_messages, requested_session_id)
        if requested_session_id
        else (None, [])
    )
    if row is None or row.user_id != user_id:
        row = await asyncio.to_thread(
            bs.ensure_active_session, user_id, title_hint=title_hint, graph_id=binding.graph_id
        )
        stored = await asyncio.to_thread(bs.get_messages, row.session_id)
        if not row.message_count and zep is not None:
            # A session created by this turn: its Zep thread is made now, off
            # the reply path (Zep warms the graph on thread create). Thesis
            # saves also create it lazily.
            _in_background(
                ensure_thread,
                zep,
                brainstorm_session_thread_id(binding.zep_user_id, row.session_id),
                binding.zep_user_id,
            )
    else:
        # Remembers the session for the next page load; nothing in this turn
        # reads it back, so it does not hold the reply.
        _in_background(bs.set_active_session_id, user_id, row.session_id)
    history = _scrub_polymarket_turns_from_session_history(list(stored))
    return _session_state_from_row(row, history, binding)


#: Appended to a reply the model stopped mid-way, so a reopened chat shows
#: the answer was cut off rather than presenting it as complete.
_INTERRUPTED_SUFFIX = " … (reply interrupted)"


async def _save_interrupted_reply(
    bs: Any,
    context: SessionState | None,
    user_message: str,
    partial: str,
    binding: _GraphBinding,
) -> None:
    """Keep the question and what the user already saw of a failed reply.

    The page keeps showing that text; without this, a reload lost both.
    Best effort: a failure here only costs the stored copy.
    """
    text = partial.strip()
    if not text or context is None or bs is None:
        return
    try:
        await _save_brainstorm_turn(
            bs,
            context,
            [("user", user_message), ("assistant", text + _INTERRUPTED_SUFFIX)],
            binding=binding,
        )
    except Exception:  # noqa: BLE001
        logger.warning("interrupted reply save failed", exc_info=True)


def _merged(existing: tuple[str, ...], new: list[str]) -> list[str]:
    return list(dict.fromkeys([*existing, *(s for s in new if s)]))


async def _save_brainstorm_turn(
    bs: Any,
    before: SessionState,
    turns: list[Any],
    *,
    considered_node_names: list[str] | None = None,
    considered_edge_ids: list[str] | None = None,
    working_set: WorkingSet | None = None,
    binding: _GraphBinding,
) -> tuple[dict[str, Any] | None, bool]:
    """Save one turn and return the signed copy for the next turn, plus
    whether another turn had saved first.

    The save expects the version the turn read. When another tab saved in
    between, this turn is appended after it, its working set joined with the
    other tab's, and the next copy is re-read so the page sees both. When
    turns folded out of the window, no copy is issued, the next turn reads the
    row, and their summary is written in the background. The considered lists
    are this turn's; the store adds them to the session's.
    """
    append = functools.partial(
        bs.append_turn,
        before.session_id,
        before.user_id,
        turns,
        considered_node_names=considered_node_names,
        considered_edge_ids=considered_edge_ids,
    )
    ours = working_set.to_dict() if working_set is not None else None
    result = await asyncio.to_thread(append, expected_version=before.version, working_set=ours)
    if result.status == "conflict":
        if working_set is not None:
            theirs = await asyncio.to_thread(bs.get_session, before.session_id)
            if theirs is not None:
                ours = working_set.merged_over(WorkingSet.from_dict(theirs.working_set)).to_dict()
        result = await asyncio.to_thread(append, working_set=ours)
        if result.folded:
            _in_background(run_quietly, fold_summary, bs, settings, before.session_id)
        if not result.ok:
            return None, True
        row, stored = await asyncio.to_thread(bs.get_session_with_messages, before.session_id)
        if row is None or result.folded:
            return None, True
        fresh = _session_state_from_row(
            row, _scrub_polymarket_turns_from_session_history(list(stored)), binding
        )
        return _signed_session_state(fresh), True
    if result.folded:
        _in_background(run_quietly, fold_summary, bs, settings, before.session_id)
    if not result.ok or result.folded:
        return None, False
    text_turns = [(str(turn[0]), str(turn[1])) for turn in turns]
    after = before.after_turn(
        text_turns,
        version=result.version,
        considered_node_names=_merged(before.considered_node_names, considered_node_names or []),
        considered_edge_ids=_merged(before.considered_edge_ids, considered_edge_ids or []),
        working_set=working_set,
    )
    return _signed_session_state(after), False


def _add_lookup_cards(payload: dict[str, Any], prep: Any) -> None:
    """A market lookup's list and a wallet's card, for the page to render."""
    if prep.markets:
        payload["markets"] = prep.markets
        payload["sort_mode"] = "VOLUME"
    if prep.wallet:
        payload["wallet"] = prep.wallet


def _session_prompt_blocks(context: SessionState | None) -> tuple[str, str]:
    """The reply's cached session memory and its per-turn working-set block."""
    if context is None:
        return "", ""
    return (
        render_session_memory(context.summary),
        render_for_reply(context.working_set),
    )


def _working_set_after(
    context: SessionState,
    *,
    user_message: str,
    market_cards: list[dict[str, Any]],
    thesis_draft: dict[str, Any] | None,
    subjects: tuple[str, ...] = (),
) -> WorkingSet:
    return context.working_set.updated(
        user_message=user_message,
        market_cards=market_cards,
        thesis=str((thesis_draft or {}).get("statement") or ""),
        subjects=subjects,
        seen_at=utc_clock.utc_now(),
    )


def _resolve_graph_context(
    body: dict[str, Any], cache_key: str
) -> str | None:
    """Use browser session graph when provided, else the server cache.

    ``cache_key`` is the Zep user id whose graph is cached (auth user for
    legacy/tools paths, or a library graph's ``zep_user_id`` for Session/Brainstorm).
    """
    raw = body.get("session_graph")
    if isinstance(raw, dict):
        apply_client_snapshot(raw, cache_key)
        return resolve_session_graph_context(raw, cache_key)
    return resolve_session_graph_context(None, cache_key)


async def _thesis_turn_response(
    session: UserSession,
    reply: str,
    *,
    action: str,
    ingested_to_zep: bool,
    user_message: str,
    extra: dict[str, Any] | None = None,
    brainstorm_session_id: str | None = None,
) -> JSONResponse:
    reply = sanitize_prose_no_dashes(reply)
    from storage.brainstorm_store import get_brainstorm_store

    bs = get_brainstorm_store()
    if brainstorm_session_id and bs is not None:
        bs.append_messages(
            brainstorm_session_id,
            session.user_id,
            [("user", user_message), ("assistant", reply)],
        )
    else:
        session.conversation_history.append({"role": "user", "content": user_message})
        session.conversation_history.append({"role": "assistant", "content": reply})
    payload: dict[str, Any] = {
        "reply": reply,
        "action": action,
        "ingested_to_zep": ingested_to_zep,
    }
    if brainstorm_session_id:
        payload["brainstorm_session_id"] = brainstorm_session_id
    if extra:
        payload.update(extra)
    return JSONResponse(payload)


def _save_to_session_thread(
    zep_client: Zep, thread_id: str, thread_user_id: str, text: str
) -> str | None:
    """Save one turn to a Brainstorm session's Zep thread, creating the thread
    first if Zep reports it missing. Turns no longer create it on every call."""
    try:
        return save_shape_message_to_zep(zep_client, thread_id, text, source="thesis")
    except ApiError as exc:
        if exc.status_code != 404 or not thread_user_id:
            raise
    ensure_thread(zep_client, thread_id, thread_user_id)
    return save_shape_message_to_zep(zep_client, thread_id, text, source="thesis")


async def _handle_thesis_save_turn(
    session: UserSession,
    active_thread: str,
    user_message: str,
    *,
    conversation_history: list[dict[str, str]] | None = None,
    brainstorm_session_id: str | None = None,
    memory_zep: Zep | None = None,
    thread_user_id: str = "",
    session_row: Any = None,
) -> JSONResponse | None:
    """Brainstorm save-thesis flow: the only sanctioned Zep write from that mode.

    Returns a response when this turn was consumed by the flow (confirmation,
    refusal, or a new save request); returns None to fall through to the normal
    Brainstorm reply path.

    Writes go to the selected memory graph via ``memory_zep`` (memory project).
    ``session_row`` is the row the turn already read, so a pending save needs
    no second read; ``thread_user_id`` lets a save create the session's thread
    if it does not exist yet.
    """
    from storage.brainstorm_store import get_brainstorm_store

    history = conversation_history if conversation_history is not None else session.conversation_history
    bs = get_brainstorm_store()
    pending: dict[str, Any] | None = None
    if brainstorm_session_id and bs is not None:
        row = session_row
        if row is None or getattr(row, "session_id", None) != brainstorm_session_id:
            row = await asyncio.to_thread(bs.get_session, brainstorm_session_id)
        pending = row.pending_thesis_save if row else None
    if pending is None:
        pending = session.pending_thesis_save
    zep_client = memory_zep if memory_zep is not None else zep

    def _clear_pending() -> None:
        session.pending_thesis_save = None
        if brainstorm_session_id and bs is not None:
            bs.update_session(brainstorm_session_id, pending_thesis_save=None)

    def _set_pending(payload: dict[str, Any]) -> None:
        session.pending_thesis_save = payload
        if brainstorm_session_id and bs is not None:
            bs.update_session(brainstorm_session_id, pending_thesis_save=payload)

    if pending is not None:
        if is_memory_save_refusal(user_message, responding_to_prompt=True):
            _clear_pending()
            return await _thesis_turn_response(
                session,
                "Okay, I won't save it. We can keep refining the thesis.",
                action="thesis_save_cancelled",
                ingested_to_zep=False,
                user_message=user_message,
                brainstorm_session_id=brainstorm_session_id,
            )
        if is_contextual_memory_affirmation(user_message) or is_thesis_save_request(user_message):
            _clear_pending()
            memory_text = str(pending.get("memory_text") or "")
            episode_uuid: str | None = None
            try:
                if zep_client is None:
                    raise RuntimeError("memory graph client unavailable")
                episode_uuid = await asyncio.to_thread(
                    _save_to_session_thread,
                    zep_client,
                    active_thread,
                    thread_user_id,
                    memory_text,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("thesis save to zep failed: %s", exc)
            saved = episode_uuid is not None
            if saved:
                reply = (
                    "Saved. The thesis is in your memory graph now, with its "
                    "invalidation conditions, so your agents can reason with it "
                    "and we can revisit it when the evidence moves."
                )
                if brainstorm_session_id and bs is not None:
                    thesis = pending.get("thesis")
                    if isinstance(thesis, dict):
                        from storage.brainstorm_store import save_confirmed_thesis

                        save_confirmed_thesis(
                            user_id=session.user_id,
                            brainstorm_session_id=brainstorm_session_id,
                            thesis=thesis,
                            memory_text=memory_text,
                            zep_episode_id=episode_uuid,
                        )
            else:
                reply = "I couldn't reach the memory graph to save it. Try again in a moment."
            return await _thesis_turn_response(
                session,
                reply,
                action="thesis_saved" if saved else "thesis_save_failed",
                ingested_to_zep=saved,
                user_message=user_message,
                brainstorm_session_id=brainstorm_session_id,
            )
        _clear_pending()
        return None

    if not is_thesis_save_request(user_message):
        return None

    thesis = await asyncio.to_thread(
        compose_thesis_for_save, settings, history, user_message
    )
    if thesis is None:
        return await _thesis_turn_response(
            session,
            "I don't have a settled thesis from this conversation to save yet. "
            "Walk me through the view first and we can lock it in once it holds up.",
            action="thesis_save_failed",
            ingested_to_zep=False,
            user_message=user_message,
            brainstorm_session_id=brainstorm_session_id,
        )

    memory_text = thesis_memory_text(thesis)
    pending_payload = {"memory_text": memory_text, "thesis": thesis}
    _set_pending(pending_payload)
    reply = (
        f"Here's the thesis I'd save to your memory graph: {memory_text} "
        "Say yes to confirm, or tell me what to change."
    )
    return await _thesis_turn_response(
        session,
        reply,
        action="thesis_save_confirmation",
        ingested_to_zep=False,
        user_message=user_message,
        extra={"pending_thesis_save": pending_payload},
        brainstorm_session_id=brainstorm_session_id,
    )


async def _ingest_shape_memory(
    thread_id: str,
    memory_text: str,
    *,
    memory_zep: Zep | None = None,
) -> str | None:
    """POST distilled memory to the selected library graph; return episode UUID."""
    # No fallback client: the only caller that relied on one was the agent
    # instruction path, and the library graph it writes to lives in ZEP_API_KEY.
    client = memory_zep
    if client is None:
        return None
    try:
        return await asyncio.to_thread(
            save_shape_message_to_zep, client, thread_id, memory_text, source="teaching"
        )
    except ApiError as exc:
        logger.warning("shape memory ingest failed: %s", exc)
    except Exception as exc:  # noqa: BLE001
        logger.warning("shape memory ingest failed: %s", exc)
    return None


def _should_skip_input_guardrail(mode: str) -> bool:
    """Skip scope guardrail on Agents (plain LLM panel)."""
    return (mode or "").strip().lower() == "agents"


def _log_input_guardrail_result(
    result: InputGuardrailResult,
    *,
    latency_ms: float,
    message_length: int,
) -> None:
    logger.info(
        "input_guardrail_result",
        extra={
            "latency_ms": round(latency_ms, 2),
            "confidence": result.confidence,
            "category": result.category,
            "recommended_tools": result.recommended_tools,
            "tripwire_triggered": not result.allowed,
            "message_length": message_length,
        },
    )


def _last_assistant_turn(history: list[dict[str, Any]]) -> str | None:
    """Return the most recent assistant reply, if any, for guardrail context."""
    for turn in reversed(history or []):
        if turn.get("role") == "assistant":
            content = str(turn.get("content") or "").strip()
            if content:
                return content
    return None


async def _run_chat_input_guardrail(
    user_message: str,
    *,
    prior_assistant_turn: str | None = None,
) -> InputGuardrailResult:
    started = perf_counter()
    result = await run_input_guardrail(user_message, prior_assistant_turn)
    _log_input_guardrail_result(
        result,
        latency_ms=(perf_counter() - started) * 1000,
        message_length=len(user_message or ""),
    )
    return result


async def _classify_turn(
    user_message: str,
    *,
    prior_assistant_turn: str | None,
    working_set: WorkingSet | None,
    cache_scope: str,
) -> TurnClassification:
    """The guardrail verdict for a streamed Brainstorm turn, and its tool plan
    when the merged classifier is on (one luna call instead of two calls)."""
    if not merged_classifier_enabled():
        guardrail = await _run_chat_input_guardrail(
            user_message, prior_assistant_turn=prior_assistant_turn
        )
        return TurnClassification(guardrail=guardrail)
    started = perf_counter()
    classification = await classify_brainstorm_turn(
        settings,
        user_message,
        prior_assistant_turn=prior_assistant_turn,
        working_set=working_set,
        cache_scope=cache_scope,
    )
    _log_input_guardrail_result(
        classification.guardrail,
        latency_ms=(perf_counter() - started) * 1000,
        message_length=len(user_message or ""),
    )
    return classification


def _thesis_requested(classification: TurnClassification, user_message: str) -> bool:
    """Whether this turn states or tests a view, so a thesis draft is worth
    writing: the classifier's call when it made one, else the keyword check."""
    if classification.thesis_signal is not None:
        return classification.thesis_signal
    return bool(_THESIS_SIGNAL_RE.search(user_message))


def _input_guardrail_tripwire_response(
    session: UserSession, user_message: str
) -> JSONResponse:
    session.conversation_history.append({"role": "user", "content": user_message})
    session.conversation_history.append(
        {"role": "assistant", "content": INPUT_GUARDRAIL_TRIPWIRE_REPLY}
    )
    return JSONResponse(
        {
            "tripwire_triggered": True,
            "reply": INPUT_GUARDRAIL_TRIPWIRE_REPLY,
            "ingested_to_zep": False,
        }
    )


@router.post("/api/chat")

async def chat(request: Request, user: AuthedUser = Depends(get_current_user)):

    session = get_session(user.user_id)



    if not config_status.ready or zep is None:

        return JSONResponse(

            {"error": "API keys not configured. Set "

             + ", ".join(config_status.missing_keys) + " in .env and restart."},

            status_code=503,

        )



    body = await request.json()

    user_message   = (body.get("message") or "").strip()

    mode           = normalize_chat_mode(body.get("mode"))

    if not user_message:

        return JSONResponse({"error": "message is required"}, status_code=400)

    conversation_history: list[dict[str, Any]] = session.conversation_history
    # Shape stores nothing; its session is the transcript the page sends.
    shape_history = _page_turns(body.get("history")) if mode == SHAPE_MODE else []

    if not _should_skip_input_guardrail(mode):
        prior_assistant_turn = _last_assistant_turn(
            shape_history if mode == SHAPE_MODE else conversation_history
        )
        guardrail_result = await _run_chat_input_guardrail(
            user_message, prior_assistant_turn=prior_assistant_turn
        )
        if not guardrail_result.allowed:
            return _input_guardrail_tripwire_response(session, user_message)

    mode_normalized = mode

    needs_session_graph = mode_normalized in {BRAINSTORM_MODE, SHAPE_MODE}

    selected_library_graph = None
    graph_cache_key = ""
    memory_thread_id: str | None = None
    memory_zep_client: Zep | None = None
    response_graph_id: str | None = None

    if needs_session_graph:
        requested_graph_id = str(body.get("graph_id") or "").strip() or None
        if not requested_graph_id:
            requested_graph_id = get_active_graph_id(user.user_id) or None
        if is_user_session_graph(requested_graph_id) or not requested_graph_id:
            return JSONResponse(
                {"error": "Create or select a memory graph before chatting."},
                status_code=400,
            )
        try:
            selected_library_graph = await asyncio.to_thread(
                resolve_selected_graph,
                user_id=user.user_id,
                graph_id=requested_graph_id,
                memory_zep=zep,
                required=True,
            )
        except SelectedGraphError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        if selected_library_graph is None:
            return JSONResponse(
                {"error": "Create or select a memory graph before chatting."},
                status_code=400,
            )
        graph_cache_key = selected_library_graph.zep_user_id
        memory_thread_id = selected_library_graph.thread_id
        memory_zep_client = zep
        response_graph_id = selected_library_graph.graph_id

    graph_context = _resolve_graph_context(body, graph_cache_key)
    if (
        needs_session_graph
        and not graph_context
        and zep is not None
        and selected_library_graph is not None
        and selected_library_graph.zep_user_id
    ):
        try:
            await asyncio.to_thread(refresh_from_zep, zep, selected_library_graph.zep_user_id)
            graph_context = _resolve_graph_context(body, graph_cache_key)
        except Exception as exc:  # noqa: BLE001
            logger.warning("library graph refresh failed: %s", exc)

    try:
        # Session memory lives in the explicitly selected graph's own thread.
        active_thread = memory_thread_id or ""
        if not active_thread and needs_session_graph:
            return JSONResponse(
                {"error": "Create or select a memory graph before chatting."},
                status_code=400,
            )



        is_shape_mode = mode_normalized == SHAPE_MODE
        library_zep = memory_zep_client or zep
        library_user_id = (
            selected_library_graph.zep_user_id
            if selected_library_graph is not None
            else user.user_id
        )

        if not is_shape_mode:
            from storage.brainstorm_store import get_brainstorm_store

            bs = get_brainstorm_store()
            brainstorm_session_id: str | None = None
            brainstorm_history: list[dict[str, str]] = conversation_history
            row = None
            if bs is not None:
                requested = str(body.get("brainstorm_session_id") or "").strip() or None
                row, stored_messages = (
                    await asyncio.to_thread(bs.get_session_with_messages, requested)
                    if requested
                    else (None, [])
                )
                if row is not None and row.user_id == user.user_id:
                    _in_background(bs.set_active_session_id, user.user_id, row.session_id)
                else:
                    row = await asyncio.to_thread(
                        bs.ensure_active_session,
                        user.user_id,
                        title_hint=user_message,
                        graph_id=response_graph_id or "",
                    )
                    stored_messages = await asyncio.to_thread(bs.get_messages, row.session_id)
                    if not row.message_count and library_zep is not None:
                        _in_background(
                            ensure_thread,
                            library_zep,
                            brainstorm_session_thread_id(library_user_id, row.session_id),
                            library_user_id,
                        )
                brainstorm_session_id = row.session_id
                brainstorm_history = _scrub_polymarket_turns_from_session_history(
                    list(stored_messages)
                )

            if bs is not None and brainstorm_session_id:
                active_thread = brainstorm_session_thread_id(library_user_id, brainstorm_session_id)

            thesis_response = await _handle_thesis_save_turn(
                session,
                active_thread,
                user_message,
                conversation_history=brainstorm_history,
                brainstorm_session_id=brainstorm_session_id,
                memory_zep=library_zep,
                thread_user_id=library_user_id,
                session_row=row,
            )
            if thesis_response is not None:
                return thesis_response

            ingested_to_zep = False
            discussion_client = library_zep if library_zep is not None else zep
            if discussion_client is None:
                return JSONResponse(
                    {"error": "Chat graph client is not configured."},
                    status_code=503,
                )
            # What the session has covered, for the tools and the prompt.
            session_view = (
                _session_state_from_row(
                    row,
                    brainstorm_history,
                    _GraphBinding(response_graph_id or "", library_user_id, ""),
                )
                if row is not None
                else None
            )
            session_memory, working_context = _session_prompt_blocks(session_view)
            session_kwargs: dict[str, Any] = {
                "working_set": session_view.working_set if session_view else None,
                "session_memory": session_memory,
                "working_context": working_context,
            }
            try:
                (
                    discussion_reply,
                    _ctx,
                    live_sources,
                    tool_usage,
                    market_cards,
                    considered_nodes,
                    considered_edges,
                ) = await generate_discussion_reply_with_tools(
                    zep=discussion_client,
                    settings=settings,
                    thread_id=active_thread,
                    user_id=library_user_id,
                    user_message=user_message,
                    conversation_history=brainstorm_history,
                    graph_context=graph_context,
                    brainstorm_session_id=brainstorm_session_id,
                    billing_user_id=user.user_id,
                    **session_kwargs,
                )
            except ApiError as exc:
                if exc.status_code != 404:
                    raise
                if selected_library_graph is not None and zep is not None:
                    from graph.store import ensure_graph_provisioned

                    selected_library_graph = ensure_graph_provisioned(
                        memory_zep=zep,
                        graph=selected_library_graph,
                        owner_first_name=user.first_name,
                        owner_last_name=user.last_name,
                        owner_email=user.email,
                    )
                    library_user_id = selected_library_graph.zep_user_id
                    if brainstorm_session_id:
                        active_thread = brainstorm_session_thread_id(library_user_id, brainstorm_session_id)
                        try:
                            await asyncio.to_thread(ensure_thread, zep, active_thread, library_user_id)
                        except Exception as exc2:  # noqa: BLE001
                            logger.warning("session thread re-ensure after graph recovery failed: %s", exc2)
                    else:
                        active_thread = selected_library_graph.thread_id
                else:
                    return JSONResponse(
                        {"error": "Create or select a memory graph before chatting."},
                        status_code=400,
                    )
                (
                    discussion_reply,
                    _ctx,
                    live_sources,
                    tool_usage,
                    market_cards,
                    considered_nodes,
                    considered_edges,
                ) = await generate_discussion_reply_with_tools(
                    zep=discussion_client,
                    settings=settings,
                    thread_id=active_thread,
                    user_id=library_user_id,
                    user_message=user_message,
                    conversation_history=brainstorm_history,
                    graph_context=graph_context,
                    brainstorm_session_id=brainstorm_session_id,
                    billing_user_id=user.user_id,
                    **session_kwargs,
                )

            reply = sanitize_prose_no_dashes(discussion_reply.strip())
            considered_node_names_cumulative: list[str] = []
            considered_edge_ids_cumulative: list[str] = []
            # Brainstorm receives the whole cached graph in addition to focused
            # search hits. Track both surfaces so the Memory panel represents
            # all graph evidence made available to this answer, not just the
            # optional focused-search subset.
            whole_context_nodes: list[dict[str, Any]] = []
            whole_context_edges: list[dict[str, Any]] = []
            if graph_context:
                whole_context_nodes, whole_context_edges = prompt_graph_evidence(
                    get_session_graph_payload(library_user_id) or {}
                )
            turn_node_names: list[str] = []
            turn_edge_ids: list[str] = []
            if brainstorm_session_id and bs is not None and row is not None:
                turn_node_names = [
                    str(node.get("name") or "").strip()
                    for node in whole_context_nodes
                ]
                turn_node_names.extend(
                    str(node.get("name") or "").strip()
                    for node in considered_nodes
                    if isinstance(node, dict)
                )
                turn_edge_ids = [
                    str(edge.get("id") or "").strip()
                    for edge in whole_context_edges
                ]
                turn_edge_ids.extend(
                    str(edge.get("id") or "").strip()
                    for edge in considered_edges
                    if isinstance(edge, dict)
                )
                if turn_node_names or turn_edge_ids:
                    # The session's whole set, for the page; the save below
                    # adds this turn's in the same statement as the turn.
                    considered_node_names_cumulative = _merged(
                        tuple(row.considered_node_names or ()), turn_node_names
                    )
                    considered_edge_ids_cumulative = _merged(
                        tuple(row.considered_edge_ids or ()), turn_edge_ids
                    )
            else:
                conversation_history.append({"role": "user", "content": user_message})
                conversation_history.append({"role": "assistant", "content": reply})
            thesis_draft: dict[str, Any] | None = None
            if (
                brainstorm_session_id
                and bs is not None
                and _THESIS_SIGNAL_RE.search(user_message)
            ):
                draft_input = brainstorm_history + [
                    {"role": "user", "content": user_message},
                    {"role": "assistant", "content": reply},
                ]
                composed = await asyncio.to_thread(
                    compose_thesis_for_save, settings, draft_input, ""
                )
                if composed is not None:
                    from storage.brainstorm_store import save_thesis_draft

                    thesis_draft = save_thesis_draft(
                        user_id=user.user_id,
                        brainstorm_session_id=brainstorm_session_id,
                        thesis=composed,
                    )
            payload: dict[str, Any] = {
                "reply": reply,
                "ingested_to_zep": ingested_to_zep,
            }
            if live_sources:
                payload["live_sources"] = live_sources
            if tool_usage:
                payload["tool_usage"] = tool_usage
            # Market cards show only for a market lookup ("show me markets
            # related to X"); this turn's markets still feed the working set.
            if considered_nodes:
                payload["considered_nodes"] = considered_nodes
            if considered_edges:
                payload["considered_edges"] = considered_edges
            if considered_node_names_cumulative:
                payload["considered_node_names"] = considered_node_names_cumulative
            if considered_edge_ids_cumulative:
                payload["considered_edge_ids"] = considered_edge_ids_cumulative
            if brainstorm_session_id:
                payload["brainstorm_session_id"] = brainstorm_session_id
            if thesis_draft is not None:
                payload["thesis_draft"] = thesis_draft
            if response_graph_id:
                payload["graph_id"] = response_graph_id
            if brainstorm_session_id and bs is not None and row is not None:
                ui_payload = _brainstorm_ui_payload(payload)
                turns = (
                    [("user", user_message), ("assistant", reply, ui_payload)]
                    if ui_payload is not None
                    else [("user", user_message), ("assistant", reply)]
                )
                binding = _GraphBinding(
                    graph_id=response_graph_id or "",
                    zep_user_id=library_user_id,
                    thread_id=(
                        selected_library_graph.thread_id if selected_library_graph else ""
                    )
                    or "",
                )
                before = _session_state_from_row(row, brainstorm_history, binding)
                signed, refreshed = await _save_brainstorm_turn(
                    bs,
                    before,
                    turns,
                    considered_node_names=turn_node_names,
                    considered_edge_ids=turn_edge_ids,
                    working_set=_working_set_after(
                        before,
                        user_message=user_message,
                        market_cards=market_cards,
                        thesis_draft=thesis_draft,
                    ),
                    binding=binding,
                )
                # The page falls back here when a stream cannot start; its
                # next turn can still skip the read.
                payload["session_state"] = signed
                if refreshed:
                    payload["state_refreshed"] = True
            return JSONResponse(payload)

        # Shape keeps no thread of its own: memories go to the selected
        # graph's thread, and earlier sessions are reached with query_graph.
        recall_from_memory = is_shape_recall_question(user_message)
        ingested_to_zep = False
        memory_text: str | None = None
        episode_uuid: str | None = None
        capture_status = "recall" if recall_from_memory else "skipped"
        capture_reason = "recall_query" if recall_from_memory else "not_memory_worthy"

        # Shape mode ingests only the user's side (the mind we're mapping),
        # distilled into a self-contained statement so answers to the
        # assistant's follow-up questions keep their context. The distiller
        # runs concurrently with reply generation, and the Zep POST itself is
        # fast (~300-600ms), so we await it and report an accurate flag.
        distill_task: asyncio.Task[str | None] | None = None
        if not recall_from_memory and not should_skip_zep_ingest(user_message):
            distill_task = asyncio.create_task(
                asyncio.to_thread(
                    distill_memory_text,
                    settings,
                    list(shape_history),
                    user_message,
                )
            )
        elif not recall_from_memory:
            capture_reason = "ephemeral_or_refused"
            logger.info("shape memory capture skipped by policy: %r", user_message[:80])

        shape_client = library_zep if library_zep is not None else zep
        shape_reply, _ctx = await asyncio.to_thread(
            generate_shape_reply,
            zep=shape_client,
            settings=settings,
            thread_id=active_thread,
            user_id=user.user_id,
            user_message=user_message,
            conversation_history=shape_history,
            recall_from_memory=recall_from_memory,
            graph_context=graph_context,
            query_graph=(
                functools.partial(search_graph_for_shape, shape_client, library_user_id)
                if shape_client is not None
                else None
            ),
        )

        if distill_task is not None:
            try:
                memory_text = await distill_task
            except Exception as exc:  # noqa: BLE001
                logger.warning("memory distiller task failed: %s", exc)
                capture_status = "failed"
                capture_reason = "distillation_failed"
            if memory_text:
                episode_uuid = await _ingest_shape_memory(
                    active_thread,
                    memory_text,
                    memory_zep=library_zep,
                )
                ingested_to_zep = episode_uuid is not None
                if ingested_to_zep:
                    capture_status = "saved"
                    capture_reason = "durable_memory"
                    invalidate_session_graph_cache(graph_cache_key)
                else:
                    capture_status = "failed"
                    capture_reason = "ingest_failed"
            elif capture_status != "failed":
                capture_status = "skipped"
                capture_reason = "not_memory_worthy"

        reply = sanitize_prose_no_dashes(shape_reply.strip())

        payload: dict[str, Any] = {
            "reply": reply,
            "ingested_to_zep": ingested_to_zep,
            "memory_capture": {
                "status": capture_status,
                "reason": capture_reason,
            },
        }
        if ingested_to_zep and memory_text:
            payload["memory_text"] = memory_text
            payload["memory_capture"]["memory_text"] = memory_text
        if episode_uuid:
            payload["episode_uuid"] = episode_uuid
            payload["memory_capture"]["episode_uuid"] = episode_uuid
        if response_graph_id:
            payload["graph_id"] = response_graph_id

        return JSONResponse(payload)



    except ApiError as exc:

        body = getattr(exc, "body", None)
        if isinstance(body, dict) and body.get("message"):
            msg = str(body["message"])
        else:
            msg = f"Memory service error ({getattr(exc, 'status_code', '?')})"
        return JSONResponse({"error": msg}, status_code=502)

    except Exception as exc:

        import traceback; traceback.print_exc()

        return JSONResponse({"error": str(exc) or "Something went wrong."}, status_code=500)


class _ProseStreamSanitizer:
    """Apply ``sanitize_prose_no_dashes`` across chunk boundaries.

    The substitutions are multi-character (`" — "` → `". "`), so sanitizing
    each delta independently would mangle any replacement that straddles two
    chunks. Holding back a trailing run of spaces and dashes guarantees every
    pattern is intact by the time it is rewritten.
    """

    _HOLD_RE = re.compile(r"[ —–]{0,3}$")

    def __init__(self) -> None:
        self._pending = ""

    def feed(self, chunk: str) -> str:
        self._pending += chunk
        hold_at = self._HOLD_RE.search(self._pending).start()
        emit, self._pending = self._pending[:hold_at], self._pending[hold_at:]
        return sanitize_prose_no_dashes(emit)

    def flush(self) -> str:
        out, self._pending = self._pending, ""
        return sanitize_prose_no_dashes(out)


def _resolve_once(future: asyncio.Future[None]) -> None:
    if not future.done():
        future.set_result(None)


def _memory_search_for_ui(prep: Any, graph_user_id: str) -> dict[str, Any] | None:
    """The turn's memory search as Zep ran it, plus the whole-graph block the
    model also had, so the Evidence panel shows everything the reply drew on."""
    search = getattr(prep, "memory_search", None)
    if not search:
        return None
    if not getattr(prep, "graph_context", None) or not graph_user_id:
        return search
    return attach_whole_graph(search, get_session_graph_payload(graph_user_id))


def _sse(event: dict[str, Any]) -> str:
    return f"data: {json.dumps(event, default=str)}\n\n"


def _tool_event(display_tool: str, envelope: dict[str, Any]) -> dict[str, Any]:
    rows = [row for row in (envelope.get("data") or []) if isinstance(row, dict)]
    ok = bool(envelope.get("success"))
    return {
        "type": "tool",
        "tool": display_tool,
        "label": tool_display_label(display_tool),
        "status": "ok" if ok else "error",
        "count": len(rows),
        "cached": bool(envelope.get("cached")),
        "error": None if ok else str(envelope.get("error") or "unavailable"),
    }


class _HeldFrames:
    """A turn's progress frames, held until its guardrail lets it through.

    Live data is fetched while the guardrail runs, and a refused turn must
    not show the sources it would have read.
    """

    def __init__(self, emit: Callable[[dict[str, Any]], None]) -> None:
        self._emit = emit
        self._held: list[dict[str, Any]] | None = []

    def __call__(self, frame: dict[str, Any]) -> None:
        if self._held is None:
            self._emit(frame)
        else:
            self._held.append(frame)

    def release(self) -> None:
        held, self._held = self._held or [], None
        for frame in held:
            self._emit(frame)


def _start_early_prep(
    prepare: Callable[[list[dict[str, Any]] | None, tuple[str, ...]], Awaitable[Any]],
) -> asyncio.Task[Any] | None:
    """The turn's live-data fetch, started alongside its guardrail.

    With no classifier plan to wait for, the router's families run through the
    deterministic adapters (an empty plan), so the fetch needs nothing the
    guardrail decides and the planner call is skipped. ``None`` when the
    merged classifier plans the turn: its plan has to come first.
    """
    if merged_classifier_enabled():
        return None
    return asyncio.create_task(prepare([], ()))


def _drop(task: asyncio.Task[Any] | None) -> None:
    """Stop a fetch the turn will not use."""
    if task is None:
        return
    if not task.done():
        task.cancel()
    elif not task.cancelled():
        task.exception()  # retrieved, so an unused failure is not reported as lost


@router.post("/api/chat/brainstorm/stream")
async def chat_brainstorm_stream(
    request: Request, user: AuthedUser = Depends(get_current_user)
):
    """Server-sent-events variant of a Brainstorm turn."""
    if not config_status.ready or zep is None:
        return JSONResponse(
            {
                "error": "API keys not configured. Set "
                + ", ".join(config_status.missing_keys)
                + " in .env and restart."
            },
            status_code=503,
        )

    body = await request.json()
    user_message = (body.get("message") or "").strip()
    if not user_message:
        return JSONResponse({"error": "message is required"}, status_code=400)

    session = get_session(user.user_id)
    requested_graph_id = str(body.get("graph_id") or "").strip() or None
    if is_user_session_graph(requested_graph_id) or not requested_graph_id:
        return JSONResponse(
            {"error": "Create or select a memory graph before chatting."},
            status_code=400,
        )
    requested_session_id = str(body.get("brainstorm_session_id") or "").strip() or None
    # Sub-topic chips the user picked on the previous reply ("Show markets").
    market_selections = parse_selections(body.get("market_chip_selections"))
    # A valid signed copy from the previous turn carries the graph binding and
    # the session's turns, so this turn makes no database read before the
    # reply. Without one, the graph and session are read as before.
    verified_state = _verified_session_state(body, user.user_id)
    if verified_state is not None:
        binding = _GraphBinding(
            graph_id=verified_state.graph_id,
            zep_user_id=verified_state.zep_user_id,
            thread_id=verified_state.graph_thread_id,
        )
    else:
        try:
            selected_library_graph = await asyncio.to_thread(
                resolve_selected_graph,
                user_id=user.user_id,
                graph_id=requested_graph_id,
                memory_zep=zep,
                required=True,
            )
        except SelectedGraphError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        if selected_library_graph is None:
            return JSONResponse(
                {"error": "Create or select a memory graph before chatting."},
                status_code=400,
            )
        binding = _GraphBinding(
            graph_id=selected_library_graph.graph_id,
            zep_user_id=selected_library_graph.zep_user_id,
            thread_id=selected_library_graph.thread_id or "",
        )

    graph_cache_key = binding.zep_user_id
    active_thread = binding.thread_id
    library_user_id = binding.zep_user_id
    response_graph_id = binding.graph_id
    cached_graph_context = _resolve_graph_context(body, graph_cache_key)

    async def _graph_context() -> str | None:
        """The whole-graph block, refreshed from Zep only on a cold cache.

        Started with the turn and awaited just before the tools, so a cold
        fetch overlaps the guardrail instead of delaying the stream's start.
        """
        if cached_graph_context or not library_user_id:
            return cached_graph_context
        try:
            await asyncio.to_thread(refresh_from_zep, zep, library_user_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("library graph refresh failed: %s", exc)
            return cached_graph_context
        return _resolve_graph_context(body, graph_cache_key)

    async def _run_turn(_emit: Callable[[dict[str, Any]], None]) -> None:
        """Drive the turn, pushing each event through ``_emit``."""
        graph_task = asyncio.create_task(_graph_context())
        bs: Any = None
        context: SessionState | None = verified_state
        shown: list[str] = []
        early_prep: asyncio.Task[Any] | None = None
        try:
            _emit({"type": "stage", "stage": "checking",
                   "label": _STREAM_STAGE_LABELS["checking"]})

            from storage.brainstorm_store import get_brainstorm_store

            bs = get_brainstorm_store()
            if context is not None and bs is not None:
                # The copy skips the read, not the "last session" pointer the
                # next page load restores; that write stays off the reply path.
                _in_background(bs.set_active_session_id, user.user_id, context.session_id)
            if context is None and bs is not None:
                context = await _read_session_state(
                    bs,
                    user_id=user.user_id,
                    requested_session_id=requested_session_id,
                    title_hint=user_message,
                    binding=binding,
                )
            brainstorm_session_id = context.session_id if context else None
            brainstorm_history: list[dict[str, str]] = (
                context.history() if context else session.conversation_history
            )
            # The reply this message answers, so "yes" or "the first one" is
            # judged in context. Stored sessions never fed the in-memory list.
            prior_turn = (
                context.last_assistant_turn()
                if context
                else _last_assistant_turn(session.conversation_history)
            )

            frames = _HeldFrames(_emit)

            def _on_plan(calls: list[dict[str, Any]]) -> None:
                frames(_sources_stage_event(calls))

            def _on_tool(display_tool: str, envelope: dict[str, Any]) -> None:
                frames(_tool_event(display_tool, envelope))

            def _on_graph_ready(
                nodes: list[dict[str, Any]], edges: list[dict[str, Any]]
            ) -> None:
                frames({
                    "type": "graph",
                    "nodes": len(nodes),
                    "edges": len(edges),
                    "label": _STREAM_STAGE_LABELS["graph"],
                })

            def _prepare(
                planned_calls: list[dict[str, Any]] | None, subjects: tuple[str, ...]
            ) -> Awaitable[Any]:
                return prepare_discussion_turn(
                    zep=zep,
                    settings=settings,
                    user_id=library_user_id,
                    user_message=user_message,
                    progress=_on_tool,
                    on_plan=_on_plan,
                    on_graph_ready=_on_graph_ready,
                    working_set=context.working_set if context else None,
                    planned_calls=planned_calls,
                    subjects=subjects,
                    market_selections=market_selections,
                )

            early_prep = _start_early_prep(_prepare)
            classification = await _classify_turn(
                user_message,
                prior_assistant_turn=prior_turn,
                working_set=context.working_set if context else None,
                cache_scope=user.user_id,
            )
            if not classification.guardrail.allowed:
                session.conversation_history.append(
                    {"role": "user", "content": user_message}
                )
                session.conversation_history.append(
                    {"role": "assistant", "content": INPUT_GUARDRAIL_TRIPWIRE_REPLY}
                )
                _emit({"type": "delta", "text": INPUT_GUARDRAIL_TRIPWIRE_REPLY})
                _emit({
                    "type": "done",
                    "payload": {
                        "tripwire_triggered": True,
                        "reply": INPUT_GUARDRAIL_TRIPWIRE_REPLY,
                        "ingested_to_zep": False,
                        # Nothing was stored, so the copy the page holds is current.
                        "session_state": _signed_session_state(context),
                    },
                })
                return

            # Its own name: assigning ``active_thread`` here would make it local
            # to this function and hide the graph thread it falls back to.
            session_thread = (
                brainstorm_session_thread_id(library_user_id, brainstorm_session_id)
                if bs is not None and brainstorm_session_id
                else active_thread
            )

            # The save-thesis flow owns its turn end to end; hand its reply
            # through as a single frame rather than duplicating the logic.
            thesis_response = await _handle_thesis_save_turn(
                session,
                session_thread,
                user_message,
                conversation_history=brainstorm_history,
                brainstorm_session_id=brainstorm_session_id,
                memory_zep=zep,
                thread_user_id=library_user_id,
                session_row=context,
            )
            if thesis_response is not None:
                payload = json.loads(bytes(thesis_response.body).decode("utf-8"))
                # The flow stored turns without a version check: the next
                # turn reads the row instead of trusting an old copy.
                payload["session_state"] = None
                if payload.get("reply"):
                    _emit({"type": "delta", "text": str(payload["reply"])})
                _emit({"type": "done", "payload": payload})
                return

            _emit({"type": "stage", "stage": "routing",
                   "label": _STREAM_STAGE_LABELS["routing"]})
            frames.release()

            graph_context = await graph_task
            prep = await (
                early_prep
                if early_prep is not None
                else _prepare(classification.tool_calls, classification.subjects)
            )
            prep.graph_context = graph_context

            if prep.market_clarification is not None:
                # A category, or a name spread over several: the chips are the
                # reply, with one fixed line and no model call.
                reply = prep.market_reply
                _emit({"type": "delta", "text": reply})
                pick_payload: dict[str, Any] = {
                    "reply": reply,
                    "ingested_to_zep": False,
                    "pending_market_selection": prep.market_clarification,
                }
                if response_graph_id:
                    pick_payload["graph_id"] = response_graph_id
                if context is not None and bs is not None:
                    pick_payload["brainstorm_session_id"] = context.session_id
                    ui_payload = _brainstorm_ui_payload(pick_payload)
                    signed, refreshed = await _save_brainstorm_turn(
                        bs,
                        context,
                        [("user", user_message), ("assistant", reply, ui_payload)]
                        if ui_payload is not None
                        else [("user", user_message), ("assistant", reply)],
                        binding=binding,
                    )
                    pick_payload["session_state"] = signed
                    if refreshed:
                        pick_payload["state_refreshed"] = True
                _emit({"type": "done", "payload": pick_payload})
                return

            if prep.scope_refusal:
                reply = sanitize_prose_no_dashes(prep.scope_refusal)
                _emit({"type": "delta", "text": reply})
                refusal_payload: dict[str, Any] = {"reply": reply, "ingested_to_zep": False}
                if context is not None and bs is not None:
                    refusal_payload["brainstorm_session_id"] = context.session_id
                    signed, refreshed = await _save_brainstorm_turn(
                        bs,
                        context,
                        [("user", user_message), ("assistant", reply)],
                        binding=binding,
                    )
                    refusal_payload["session_state"] = signed
                    if refreshed:
                        refusal_payload["state_refreshed"] = True
                _emit({"type": "done", "payload": refusal_payload})
                return

            _emit({"type": "stage", "stage": "composing",
                   "label": _STREAM_STAGE_LABELS["composing"]})

            session_memory, working_context = _session_prompt_blocks(context)
            reply = await _stream_reply(
                _emit,
                prep,
                user_message=user_message,
                conversation_history=brainstorm_history,
                brainstorm_session_id=brainstorm_session_id,
                shown=shown,
                session_memory=session_memory,
                working_context=working_context,
            )
            # The whole reply arrived; from here a failure is not a cut-off
            # reply, and saving "what was shown" could store the turn twice.
            shown.clear()

            _emit({"type": "stage", "stage": "extras",
                   "label": _STREAM_STAGE_LABELS["extras"]})

            # Everything below happens while the user is already reading.
            payload: dict[str, Any] = {"reply": reply, "ingested_to_zep": False}
            if prep.live_sources:
                payload["live_sources"] = prep.live_sources
            if prep.tool_usage:
                payload["tool_usage"] = prep.tool_usage
            _add_lookup_cards(payload, prep)
            if prep.considered_nodes:
                payload["considered_nodes"] = prep.considered_nodes
            if prep.considered_edges:
                payload["considered_edges"] = prep.considered_edges
            memory_search = _memory_search_for_ui(prep, library_user_id)
            if memory_search:
                payload["memory_search"] = memory_search
            if brainstorm_session_id:
                payload["brainstorm_session_id"] = brainstorm_session_id
            if response_graph_id:
                payload["graph_id"] = response_graph_id

            wants_thesis = bool(
                brainstorm_session_id
                and bs is not None
                and _thesis_requested(classification, user_message)
            )
            composed = None
            if wants_thesis:
                draft_input = brainstorm_history + [
                    {"role": "user", "content": user_message},
                    {"role": "assistant", "content": reply},
                ]
                try:
                    composed = await asyncio.to_thread(
                        compose_thesis_for_save, settings, draft_input, ""
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning("thesis draft failed: %s", exc)

            thesis_draft = None
            if composed is not None and brainstorm_session_id:
                from storage.brainstorm_store import save_thesis_draft

                thesis_draft = await asyncio.to_thread(
                    save_thesis_draft,
                    user_id=user.user_id,
                    brainstorm_session_id=brainstorm_session_id,
                    thesis=composed,
                )
            if thesis_draft is not None:
                payload["thesis_draft"] = thesis_draft
            # Market cards show only for a market lookup ("show me markets
            # related to X"); this turn's markets still feed the working set.

            # Gate considered-node tracking on the request's whole-graph
            # snapshot, not this turn's focused hits. Focused retrieval is
            # current-turn only and is no longer merged into graph_context.
            whole_nodes: list[dict[str, Any]] = []
            whole_edges: list[dict[str, Any]] = []
            if graph_context:
                whole_nodes, whole_edges = prompt_graph_evidence(
                    get_session_graph_payload(library_user_id) or {}
                )
            if context is not None and bs is not None:
                node_names = [
                    str(n.get("name") or "").strip()
                    for n in [*whole_nodes, *prep.considered_nodes]
                    if isinstance(n, dict)
                ]
                edge_ids = [
                    str(e.get("id") or "").strip()
                    for e in [*whole_edges, *prep.considered_edges]
                    if isinstance(e, dict)
                ]
                # The page shows the session's whole set, from the copy this
                # turn already holds; the save below adds this turn's to it in
                # the same statement as the turn.
                names_cum = _merged(context.considered_node_names, node_names)
                ids_cum = _merged(context.considered_edge_ids, edge_ids)
                if names_cum:
                    payload["considered_node_names"] = names_cum
                if ids_cum:
                    payload["considered_edge_ids"] = ids_cum

                ui_payload = _brainstorm_ui_payload(payload)
                turns = (
                    [("user", user_message), ("assistant", reply, ui_payload)]
                    if ui_payload is not None
                    else [("user", user_message), ("assistant", reply)]
                )
                signed, refreshed = await _save_brainstorm_turn(
                    bs,
                    context,
                    turns,
                    considered_node_names=node_names,
                    considered_edge_ids=edge_ids,
                    working_set=_working_set_after(
                        context,
                        user_message=user_message,
                        market_cards=prep.market_cards or prep.listed_markets,
                        thesis_draft=thesis_draft,
                        subjects=classification.subjects,
                    ),
                    binding=binding,
                )
                payload["session_state"] = signed
                if refreshed:
                    payload["state_refreshed"] = True
            else:
                session.conversation_history.append(
                    {"role": "user", "content": user_message}
                )
                session.conversation_history.append(
                    {"role": "assistant", "content": reply}
                )

            # Saved before `done`: a client that leaves now keeps its answer.
            _emit({"type": "done", "payload": payload})
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            logger.exception("brainstorm stream failed")
            await _save_interrupted_reply(bs, context, user_message, "".join(shown), binding)
            _emit({"type": "error", "error": _STREAM_FAILED_MESSAGE})
        finally:
            _drop(early_prep)

    return _sse_response(_charged(_run_turn, user_id=user.user_id))


# ---------------------------------------------------------------------------
# Guest Brainstorm
# ---------------------------------------------------------------------------

_GUEST_MESSAGE_CHARS = 4_000
_GUEST_HISTORY_TURN_CHARS = 8_000


def _guest_identity(request: Request) -> GuestIdentity:
    return guest_identity(
        headers=request.headers,
        cookies=request.cookies,
        peer_host=request.client.host if request.client else None,
    )


_GUEST_UNAVAILABLE = "Guest chat is unavailable right now. Sign in to keep going."
_GUEST_TURN_TOO_LARGE = (
    "There isn't enough of your free CP left to answer this one. Sign in to keep going."
)
#: How long a settle waits for a reply whose reader left to finish on its thread.
_GUEST_SETTLE_WAIT_S = 180.0
#: A guest turn that has not begun streaming by then never will (the reader left
#: before its first byte), and its hold is settled as spent on nothing.
_GUEST_START_GRACE_S = 30.0
#: A call handed to a worker thread registers when the thread starts, which can
#: lag the cancel that handed it over. A settle sees the meter idle this long
#: before it believes it.
_GUEST_SETTLE_GRACE_S = 0.3


async def _wait_for_calls(meter: TurnMeter) -> None:
    """Return once no model call of this turn is running, or at the deadline.

    A reader that leaves does not stop the reply thread, so a settle has to wait
    for it. Idle must hold for a moment: a call handed to a worker thread shows
    on the meter only once that thread starts, which can lag the cancel.
    """
    deadline = perf_counter() + _GUEST_SETTLE_WAIT_S
    while perf_counter() < deadline:
        if meter.idle():
            await asyncio.sleep(_GUEST_SETTLE_GRACE_S)
            if meter.idle():
                return
            continue
        await asyncio.sleep(0.25)


def _guest_refusal_response(refusal: guest_budget.GuestRefusal) -> JSONResponse:
    if refusal.reason == guest_budget.BUSY:
        return JSONResponse(
            {"error": "Your last question is still being answered. Try again when it finishes."},
            status_code=409,
        )
    if refusal.transient:
        # A shared limit that other visitors' turns in flight are holding.
        return JSONResponse(
            {"error": "Free chat is busy right now. Try again in a minute."}, status_code=429
        )
    if refusal.reason == guest_budget.EVERYONE:
        error = "Free chat is full for today. Sign in to keep going."
    elif refusal.reason == guest_budget.NETWORK:
        error = "Free chat has reached its limit for your network today. Sign in to keep going."
    else:
        error = f"You've used your {guest_budget.limit_cp()} free CP. Sign in to keep going."
    return JSONResponse({"error": error, "auth_required": True}, status_code=429)


def _keep_guest_cookie(response: Any, identity: GuestIdentity) -> Any:
    """Give a new visitor their signed id. It holds no balance, so an old copy
    of the cookie buys nothing."""
    if identity.new_cookie:
        response.set_cookie(
            GUEST_COOKIE,
            identity.new_cookie,
            max_age=int(GUEST_COOKIE_MAX_AGE.total_seconds()),
            path="/api/chat/brainstorm/guest",
            httponly=True,
            samesite="lax",
            # The browser talks to the frontend's origin, which proxies here
            # over plain HTTP, so the request scheme says nothing.
            secure=(os.environ.get("FRONTEND_URL") or "").strip().startswith("https://"),
        )
    return response


async def _settle_guest_turn(
    held: guest_budget.GuestHold, meter: TurnMeter
) -> dict[str, Any] | None:
    """Charge a finished or abandoned guest turn what it measured."""
    await _wait_for_calls(meter)
    usage = meter.summary()
    millicp = int(usage["millicp"])
    if not meter.idle():
        millicp = max(millicp, held.granted_millicp)
    logger.info("guest turn usage hold=%s %s", held.hold_id, usage)
    try:
        return await asyncio.to_thread(
            guest_budget.settle, held, millicp=millicp, usage=usage
        )
    except guest_budget.GuestBudgetUnavailable:
        # The open hold still counts against the visitor, and is charged in
        # full when it expires.
        incr("guest_cp_settle_failed")
        logger.exception("guest turn settle failed hold=%s", held.hold_id)
        return None


def _page_turns(raw: Any) -> list[dict[str, str]]:
    """The transcript a page sends back for a thread nobody stores.

    Only user and assistant text survives, each turn capped.
    """
    if not isinstance(raw, list):
        return []
    turns: list[dict[str, str]] = []
    for row in raw:
        if not isinstance(row, dict):
            continue
        role = str(row.get("role") or "").strip().lower()
        content = str(row.get("content") or "").strip()
        if role in {"user", "assistant"} and content:
            turns.append({"role": role, "content": content[:_GUEST_HISTORY_TURN_CHARS]})
    return _scrub_polymarket_turns_from_session_history(turns)


def _guest_history(raw: Any) -> list[dict[str, str]]:
    """A guest's transcript, reduced to the window the prompt keeps anyway."""
    return trim_brainstorm_history(_page_turns(raw))


@router.post("/api/chat/brainstorm/guest/stream")
async def chat_brainstorm_guest_stream(request: Request):
    """Brainstorm for a visitor who has not signed in.

    The same live-data fan-out and streamed reply as the signed-in route,
    minus everything an account owns: no memory graph, no stored thread, no
    thesis draft. The Unified MCP calls run on the control plane's service
    token, so they need no session either.
    """
    if not config_status.ready:
        return JSONResponse(
            {
                "error": "API keys not configured. Set "
                + ", ".join(config_status.missing_keys)
                + " in .env and restart."
            },
            status_code=503,
        )

    body = await request.json()
    user_message = (body.get("message") or "").strip()
    if not user_message:
        return JSONResponse({"error": "message is required"}, status_code=400)
    if len(user_message) > _GUEST_MESSAGE_CHARS:
        return JSONResponse(
            {"error": f"Keep a message under {_GUEST_MESSAGE_CHARS:,} characters."},
            status_code=400,
        )
    if guest_budget.message_too_large(user_message):
        return JSONResponse(
            {"error": "That message is too long for a free turn. Shorten it, or sign in."},
            status_code=400,
        )
    identity = _guest_identity(request)
    brake = brake_key(identity)
    if not guest_turn_available(brake):
        return JSONResponse(
            {
                "error": "You've used this hour's free Brainstorm turns. Sign in to keep going.",
                "auth_required": True,
            },
            status_code=429,
        )
    history = _guest_history(body.get("history"))
    market_selections = parse_selections(body.get("market_chip_selections"))

    try:
        held = await asyncio.to_thread(guest_budget.hold, identity)
    except guest_budget.GuestBudgetUnavailable:
        incr("guest_cp_hold_failed")
        logger.exception("guest turn refused: budget unavailable")
        return JSONResponse(
            {"error": _GUEST_UNAVAILABLE, "auth_required": True}, status_code=503
        )
    if isinstance(held, guest_budget.GuestRefusal):
        return _keep_guest_cookie(_guest_refusal_response(held), identity)
    # Counted only now: a turn the budget refused made no model call, and a
    # retry while another tab's turn runs must not use up the hour.
    claim_guest_turn(brake)
    meter = TurnMeter()

    async def _settle_if_never_started() -> None:
        # Starlette runs the turn only when it first reads the response body. A
        # reader that leaves before that would leave the hold open until it
        # expired, charged in full.
        await asyncio.sleep(_GUEST_START_GRACE_S)
        await _settle_guest_turn(held, meter)

    never_started = asyncio.create_task(_settle_if_never_started())
    _background_tasks.add(never_started)
    never_started.add_done_callback(_background_tasks.discard)

    async def _run_turn(_emit: Callable[[dict[str, Any]], None]) -> None:
        never_started.cancel()
        try:
            with metering(meter), withhold_tools(guest_budget.WITHHELD_TOOLS):
                await _answer(_emit)
        finally:
            # Its own task: a visitor who leaves mid-turn still pays for it.
            settling = asyncio.create_task(_settle_guest_turn(held, meter))
            _background_tasks.add(settling)
            settling.add_done_callback(_background_tasks.discard)
        left = await asyncio.shield(settling)
        if left is not None:
            _emit({"type": "guest_cp", "balance": left})

    async def _answer(_emit: Callable[[dict[str, Any]], None]) -> None:
        early_prep: asyncio.Task[Any] | None = None
        try:
            _emit({"type": "stage", "stage": "checking",
                   "label": _STREAM_STAGE_LABELS["checking"]})
            frames = _HeldFrames(_emit)

            def _on_plan(calls: list[dict[str, Any]]) -> None:
                frames(_sources_stage_event(calls))

            def _on_tool(display_tool: str, envelope: dict[str, Any]) -> None:
                frames(_tool_event(display_tool, envelope))

            def _prepare(
                planned_calls: list[dict[str, Any]] | None, subjects: tuple[str, ...]
            ) -> Awaitable[Any]:
                return prepare_discussion_turn(
                    zep=None,
                    settings=settings,
                    user_id="",
                    user_message=user_message,
                    progress=_on_tool,
                    on_plan=_on_plan,
                    planned_calls=planned_calls,
                    subjects=subjects,
                    market_selections=market_selections,
                )

            early_prep = _start_early_prep(_prepare)
            classification = await _classify_turn(
                user_message,
                prior_assistant_turn=_last_assistant_turn(history),
                working_set=None,
                cache_scope="guest",
            )
            if not classification.guardrail.allowed:
                _emit({"type": "delta", "text": INPUT_GUARDRAIL_TRIPWIRE_REPLY})
                _emit({
                    "type": "done",
                    "payload": {
                        "tripwire_triggered": True,
                        "reply": INPUT_GUARDRAIL_TRIPWIRE_REPLY,
                        "ingested_to_zep": False,
                        "guest": True,
                    },
                })
                return

            _emit({"type": "stage", "stage": "routing",
                   "label": _STREAM_STAGE_LABELS["routing"]})
            frames.release()

            prep = await (
                early_prep
                if early_prep is not None
                else _prepare(classification.tool_calls, classification.subjects)
            )
            if prep.market_clarification is not None:
                _emit({"type": "delta", "text": prep.market_reply})
                _emit({
                    "type": "done",
                    "payload": {
                        "reply": prep.market_reply,
                        "ingested_to_zep": False,
                        "guest": True,
                        "pending_market_selection": prep.market_clarification,
                    },
                })
                return
            if prep.scope_refusal:
                reply = sanitize_prose_no_dashes(prep.scope_refusal)
                _emit({"type": "delta", "text": reply})
                _emit({
                    "type": "done",
                    "payload": {"reply": reply, "ingested_to_zep": False, "guest": True},
                })
                return

            fitted = guest_budget.fit_reply(
                left_millicp=held.granted_millicp - meter.millicp(),
                fixed_tokens=memoryless_prompt_chars(briefing_mode=prep.briefing_mode) // 3
                + guest_budget.estimate_tokens(user_message),
                history=history,
                tool_context=prep.tool_context,
            )
            if fitted is None:
                _emit({"type": "delta", "text": _GUEST_TURN_TOO_LARGE})
                _emit({
                    "type": "done",
                    "payload": {
                        "reply": _GUEST_TURN_TOO_LARGE,
                        "ingested_to_zep": False,
                        "guest": True,
                    },
                })
                return
            prep.tool_context = fitted.tool_context

            _emit({"type": "stage", "stage": "composing",
                   "label": _STREAM_STAGE_LABELS["composing"]})
            reply = await _stream_reply(
                _emit,
                prep,
                user_message=user_message,
                conversation_history=fitted.history,
                brainstorm_session_id=None,
                output_cap=fitted.output_cap,
            )

            _emit({"type": "stage", "stage": "extras",
                   "label": _STREAM_STAGE_LABELS["extras"]})
            payload: dict[str, Any] = {
                "reply": reply,
                "ingested_to_zep": False,
                "guest": True,
            }
            if prep.live_sources:
                payload["live_sources"] = prep.live_sources
            if prep.tool_usage:
                payload["tool_usage"] = prep.tool_usage
            _add_lookup_cards(payload, prep)
            _emit({"type": "done", "payload": payload})
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            logger.exception("guest brainstorm stream failed")
            _emit({"type": "error", "error": _STREAM_FAILED_MESSAGE})
        finally:
            _drop(early_prep)

    return _keep_guest_cookie(_sse_response(_run_turn), identity)


@router.get("/api/chat/brainstorm/guest/budget")
async def chat_brainstorm_guest_budget(request: Request):
    """What a signed-out visitor has left, for the page to show."""
    try:
        left = await asyncio.to_thread(guest_budget.balance, _guest_identity(request))
    except guest_budget.GuestBudgetUnavailable:
        logger.warning("guest balance unavailable", exc_info=True)
        return JSONResponse({"error": _GUEST_UNAVAILABLE}, status_code=503)
    return JSONResponse(left, headers={"Cache-Control": "no-store"})


def _sources_stage_event(calls: list[dict[str, Any]]) -> dict[str, Any]:
    """The stage frame naming the live-data calls the planner chose."""
    return {
        "type": "stage",
        "stage": "sources",
        "label": _STREAM_STAGE_LABELS["sources"],
        "calls": [
            {
                "tool": str(c.get("tool") or ""),
                "family": display_family_for_tool(str(c.get("tool") or "")),
            }
            for c in calls
        ],
    }


async def _stream_reply(
    emit: Callable[[dict[str, Any]], None],
    prep: Any,
    *,
    user_message: str,
    conversation_history: list[dict[str, str]],
    brainstorm_session_id: str | None,
    shown: list[str] | None = None,
    session_memory: str = "",
    working_context: str = "",
    output_cap: int | None = None,
) -> str:
    """Emit the reply as delta frames while it streams; return it whole.

    The provider SDK stream is synchronous and blocking; pump it from a worker
    thread so the event loop keeps flushing SSE frames. ``shown`` collects the
    text already sent, so a turn that fails mid-reply can keep what the user saw.
    """
    loop = asyncio.get_running_loop()
    sanitizer = _ProseStreamSanitizer()
    chunks: list[str] = []
    sent = shown if shown is not None else []
    # Resolved by the worker behind its last delta. A pump that ends before the
    # loop registers for its result resolves to_thread synchronously, so the
    # await below can return while those deltas still wait to run, and the
    # caller's `done` would overtake them.
    drained = loop.create_future()
    # The reply's thread registers its model call only once it starts running. A
    # reader that leaves before that would be settled as idle, and the reply, up
    # to the whole hold, would run unpaid. So the call is reserved here, on the
    # loop, and released when the thread ends, whatever became of the reader.
    meter = current_meter()
    if meter is not None:
        meter.call_opened()
    # Whoever gets here first owns closing that call: the worker, once it starts,
    # or this coroutine, if it is cancelled before a worker ever picks the pump
    # up (the queued future is dropped and the pump never runs).
    claim = threading.Lock()
    claimed = False

    def _pump() -> None:
        nonlocal claimed
        with claim:
            if claimed:
                return  # abandoned before it started: the loop already closed the call
            claimed = True
        try:
            _pump_deltas()
        finally:
            try:
                loop.call_soon_threadsafe(_resolve_once, drained)
            finally:
                if meter is not None:
                    meter.call_closed(None)

    def _abandon_if_unstarted() -> None:
        nonlocal claimed
        with claim:
            if claimed:
                return
            claimed = True
        if meter is not None:
            meter.call_closed(None)

    def _pump_deltas() -> None:
        for delta in stream_discussion_reply(
            settings=settings,
            user_message=user_message,
            conversation_history=conversation_history,
            extra_system_context=prep.tool_context,
            use_live_data=prep.use_live_data,
            briefing_mode=prep.briefing_mode,
            graph_context=prep.graph_context,
            focused_context=prep.focused_context,
            brainstorm_session_id=brainstorm_session_id,
            session_memory=session_memory,
            working_context=working_context,
            output_cap=output_cap,
        ):
            chunks.append(delta)
            text = sanitizer.feed(delta)
            if text:
                sent.append(text)
                loop.call_soon_threadsafe(emit, {"type": "delta", "text": text})
        tail = sanitizer.flush()
        if tail:
            sent.append(tail)
            loop.call_soon_threadsafe(emit, {"type": "delta", "text": tail})

    try:
        await asyncio.to_thread(_pump)
    except asyncio.CancelledError:
        _abandon_if_unstarted()
        raise
    except Exception:
        # The worker has finished; its sentinel is already queued, so the
        # caller's error frame follows the text the user saw.
        await drained
        raise
    await drained
    reply = sanitize_prose_no_dashes("".join(chunks).strip())
    if not reply:
        raise RuntimeError("empty reply from model")
    return reply


_OUT_OF_CP_MESSAGE = (
    "Not enough CP to run this operation. Top up from Billing & Usage (minimum $5)."
)


async def _settle_signed_in_turn(
    reservation: Any, meter: TurnMeter, *, user_id: str
) -> None:
    """Charge a finished or abandoned signed-in turn what it measured.

    Waits for a model call a departed reader left running, then settles the
    hold at the turn's measured millicp (model calls plus paid tools). A call
    still open at the deadline is charged the whole hold rather than nothing.
    """
    from billing.meter import finalize_chat_turn, release_chat_turn

    await _wait_for_calls(meter)
    usage = meter.summary()
    millicp = int(usage["millicp"])
    if not meter.idle():
        millicp = max(millicp, int(getattr(reservation, "millicp", 0) or 0))
    logger.info("brainstorm turn usage user=%s %s", user_id, usage)
    try:
        if millicp > 0:
            await asyncio.to_thread(
                finalize_chat_turn,
                reservation,
                usage,
                metadata={"rate_card_version": usage["rate_card_version"]},
                actual_millicp=millicp,
            )
        else:
            await asyncio.to_thread(release_chat_turn, reservation)
    except Exception:  # noqa: BLE001
        # The hold stays open and the reaper releases it; say so loudly because
        # an unsettled hold is usage nobody was charged for.
        incr("brainstorm_cp_settle_failed")
        logger.exception("brainstorm turn settle failed user=%s", user_id)


def _charged(
    run_turn: Callable[[Callable[[dict[str, Any]], None]], Awaitable[None]],
    *,
    user_id: str,
) -> Callable[[Callable[[dict[str, Any]], None]], Awaitable[None]]:
    """Reserve CP before a signed-in streamed turn and settle it afterwards.

    Mirrors the blocking route (``metered_generate_reply``): the 10 CP floor
    refuses the turn before any model call, and the hold is replaced by what
    the turn actually used. Settling runs on its own task, so a client that
    leaves mid-reply is still charged for the reply that finishes without it.
    """

    async def _run(emit: Callable[[dict[str, Any]], None]) -> None:
        from billing.cp_wallet import InsufficientCpError, new_entry_id
        from billing.meter import reserve_chat_turn

        try:
            reservation = await asyncio.to_thread(
                reserve_chat_turn,
                user_id=user_id,
                surface="brainstorm",
                turn_id=new_entry_id("turn"),
            )
        except InsufficientCpError:
            emit({"type": "error", "error": _OUT_OF_CP_MESSAGE})
            return
        except Exception:  # noqa: BLE001
            incr("brainstorm_cp_reserve_failed")
            logger.exception("brainstorm turn reserve failed user=%s", user_id)
            emit({"type": "error", "error": _STREAM_FAILED_MESSAGE})
            return

        meter = TurnMeter()
        try:
            with metering(meter):
                await run_turn(emit)
        finally:
            if reservation is not None:
                settling = asyncio.create_task(
                    _settle_signed_in_turn(reservation, meter, user_id=user_id)
                )
                _background_tasks.add(settling)
                settling.add_done_callback(_background_tasks.discard)
            else:
                logger.info(
                    "brainstorm turn usage user=%s %s", user_id, meter.summary()
                )

    return _run


def _sse_response(
    run_turn: Callable[[Callable[[dict[str, Any]], None]], Awaitable[None]],
) -> StreamingResponse:
    """Serve one turn as server-sent events.

    ``run_turn`` pushes frames through the callable it is handed; the stream
    closes when it returns, and a client leaving mid-turn cancels it.
    """
    queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()

    async def _drive() -> None:
        try:
            await run_turn(queue.put_nowait)
        finally:
            queue.put_nowait(None)

    async def event_source():
        task = asyncio.create_task(_drive())
        try:
            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=15.0)
                except asyncio.TimeoutError:
                    # Proxies drop an idle connection; a comment frame is not
                    # delivered to the client's event handler.
                    yield ": keep-alive\n\n"
                    continue
                if event is None:
                    break
                yield _sse(event)
        finally:
            if not task.done():
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task

    return StreamingResponse(
        event_source(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


# Fire-and-forget work the reply does not wait on. Held here so a pending task
# is not garbage-collected before it runs.
_background_tasks: set[asyncio.Task[Any]] = set()


def _in_background(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> None:
    """Run a blocking call in a worker thread without holding up the turn."""

    async def _run() -> None:
        try:
            await asyncio.to_thread(fn, *args, **kwargs)
        except Exception:  # noqa: BLE001 — logged; the turn has moved on
            logger.warning("background %s failed", getattr(fn, "__name__", fn), exc_info=True)

    # A task copies the context it is created in. Created here it would carry
    # the turn's meter, and the turn's settle would wait on this call too.
    with unmetered():
        task = asyncio.create_task(_run())
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


