"""Shared FastAPI app, configuration, and helpers for api.routers.*.

Extracted from the former monolith app/api/server.py (cleanup.md Phase 2):
the routers import config/singletons/helpers from here; app/api/server.py
is composition-only.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from time import perf_counter
import time
from typing import Any
from fastapi import Depends, FastAPI, Request, WebSocket
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import (
    FileResponse,
    JSONResponse,
    RedirectResponse,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles
try:
    from core.telemetry import enable_traceability

    enable_traceability(service_name="conduence-control-plane")
except Exception:  # noqa: BLE001
    pass
import chat.app_state as app_state
from api.auth import (
    AuthedUser,
    AuthError,
    get_current_user,
    public_auth_config,
    resolve_user_from_token,
)
from chat.user_state import UserSession, ensure_user_provisioned, get_session
from clients.newsliquid import (
    NewsLiquidTriggerError,
    create_trigger,
    delete_trigger,
    trigger_form_schema,
    update_trigger,
)
from agents.store import AgentRegistry
from agents.deploy import apply_trading_mode_change, build_open_markets_view, deploy_agent
from agents.schema import deploy_form_schema
from triggers.store import (
    find_trigger_link,
    find_trigger_by_id,
    list_user_triggers,
    save_user_trigger,
    delete_user_trigger,
    update_user_trigger,
)
from graph.store import (
    agents_using_graph,
    create_and_provision_graph,
    delete_user_graph,
    get_user_graph,
    list_user_graphs,
)
from chat.brainstorm.agent import (
    compose_thesis_for_save,
    generate_discussion_reply_with_tools,
    prepare_discussion_turn,
    stream_discussion_reply,
    thesis_memory_text,
)
from chat.brainstorm.discussion_tools import tool_display_label
from chat.brainstorm.tool_policy import display_family_for_tool
from chat.mode import BRAINSTORM_MODE, SHAPE_MODE, normalize_chat_mode
from chat.shape.agent import (
    generate_shape_reply,
    memory_turn_by_episode_uuid,
    remove_turn_by_episode_uuid,
    save_shape_message_to_zep,
)
from chat.shape.memory_distiller import distill_memory_text
from core.config import infer_provider_from_model, load_settings_status
from chat.guardrails import (
    INPUT_GUARDRAIL_TRIPWIRE_REPLY,
    InputGuardrailResult,
    run_input_guardrail,
)
from formatting.prose import sanitize_prose_no_dashes
from graph.session_graph_cache import (
    apply_client_snapshot,
    get_payload as get_session_graph_payload,
    invalidate as invalidate_session_graph_cache,
    put_payload as put_session_graph_payload,
    refresh_from_zep,
    resolve_context as resolve_session_graph_context,
    start_background_refresh as start_background_graph_refresh,
)
from graph.graph_snapshot import prompt_graph_evidence
from chat.intent import (
    TurnIntent,
    is_contextual_memory_affirmation,
    is_memory_save_refusal,
    is_thesis_save_request,
    is_shape_recall_question,
    resolve_intent,
    should_skip_zep_ingest,
)
from chat.selected_graph import (
    USER_GRAPH_ID,
    SelectedGraphError,
    get_active_graph_id,
    is_user_session_graph,
    resolve_selected_graph,
    set_active_graph_id,
)
from agents.predexon_mcp import (
    enrich_market_from_charts,
    fetch_market_by_condition_id,
    get_polymarket_candlesticks,
    get_polymarket_open_interest,
)
from agents.predexon_mcp import (
    fetch_similar_wallets,
    fetch_wallet_detail,
    normalize_wallet_address,
)
from agents.predexon_mcp import (
    fetch_cohort_stats,
    fetch_market_context,
    fetch_smart_money_feed,
    fetch_wallet_leaderboard,
    fetch_wallets_filter,
)
from graph.zep_client import (
    add_fact_triple,
    brainstorm_session_thread_id,
    build_client,
    delete_edge as zep_delete_edge,
    delete_node as zep_delete_node,
    ensure_thread,
    shape_thread_id,
    update_edge as zep_update_edge,
    update_node as zep_update_node,
)
from graph.ontology import EDGES as ONTOLOGY_EDGES, ENTITIES as ONTOLOGY_ENTITIES
from agents.temporal import (
    directive_from_hours,
    parse_relative_directive,
    resolve as resolve_temporal_directive,
)
from zep_cloud.client import Zep
from zep_cloud.core.api_error import ApiError
API_DIR = Path(__file__).resolve().parent
APP_ROOT = API_DIR.parent
REPO_ROOT = APP_ROOT.parent
BRAND_LOGO = REPO_ROOT / "frontend" / "public" / "images" / "brand_logo.png"
logger = logging.getLogger(__name__)
IS_VERCEL = os.getenv("VERCEL") == "1"
VOICE_ENABLED = not IS_VERCEL
_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[a-zA-Z]{2,}", re.IGNORECASE)
_NAME_RE  = re.compile(

    r"""(?:i\s+am|i'm|my\s+name\s+is|name\s+is)\s+([A-Z][a-z]+(?:\s+[A-Z][a-z]+)?)""",

    re.IGNORECASE,

)
config_status = load_settings_status()
settings = config_status.settings
zep: Zep | None = None


def initialize_graph_clients() -> None:
    """Build graph clients once, before routers capture their references.

    Router modules import these compatibility singletons from this module.
    Rebinding them only in FastAPI's lifespan left every imported router with
    the original ``None`` value, so configured deployments returned 503 for
    graph and agent endpoints.  Client construction is local (it does not
    make a network request), while the background refreshes still begin in
    the lifespan below.
    """
    global zep
    if not config_status.ready:
        return
    if zep is None:
        zep = build_client(settings)


initialize_graph_clients()
_trigger_inbox_runner = None
_order_commit_task: asyncio.Task[None] | None = None
_execution_intent_task: asyncio.Task[None] | None = None
_cors_origins = [
    o.strip()
    for o in os.environ.get(
        "CORS_ORIGINS",
        "http://localhost:3000,http://127.0.0.1:3000",
    ).split(",")
    if o.strip()
]
ZEP_NODE_SUMMARY_MAX = 500
ZEP_EDGE_FACT_MAX = 250
_POLYMARKET_TOPIC_TOKENS = (
    "geopolitics",
    "politics",
    "economy",
    "crypto",
    "sports",
    "science",
    "tech",
    "business",
    "culture",
    "world",
)
from chat.brainstorm.ui_payload import brainstorm_ui_payload as _brainstorm_ui_payload
_STREAM_STAGE_LABELS = {
    "checking": "Reading your message",
    "routing": "Choosing sources",
    "sources": "Pulling live data",
    "graph": "Searching your memory",
    "composing": "Working through it",
    "extras": "Wrapping up",
}

def _env_float(name: str, default: float) -> float:
    raw = (os.environ.get(name) or "").strip()
    try:
        return float(raw) if raw else default
    except ValueError:
        return default


async def lifespan(app: FastAPI):

    global zep

    if config_status.ready:

        initialize_graph_clients()

        start_background_graph_refresh(zep)

        # NewsLiquid strategy.triggered fan-out runs in the dedicated Blaxel
        # event-dispatcher service (leader-elected WSS). This control plane
        # owns a separate WSS listener for direct trigger-owner notifications
        # and trigger-page persistence; it never drives a sandbox wake.

    # Trigger-event inbox: the control plane's own NewsLiquid listener. Every
    # frame for an active trigger bills its owner and queues their Telegram
    # alert — no agent route required. Alert rows live on notification_outbox;
    # an agent's events are the notifications for its enabled_triggers.
    # Gated by env, so API replicas and
    # tests import this app without opening a provider socket.
    try:
        global _trigger_inbox_runner

        from triggers.event_inbox import (
            TriggerEventInbox,
            TriggerEventInboxRunner,
            trigger_inbox_enabled,
        )

        if trigger_inbox_enabled():
            store = None
            try:
                from fleet.route_store import get_route_store

                store = get_route_store(require=False)
            except Exception:
                logger.exception(
                    "trigger receipt billing unavailable; "
                    "Telegram WSS listener remains active"
                )
            if store is None:
                logger.warning(
                    "trigger receipt billing disabled: no route store; "
                    "Telegram WSS listener remains active"
                )
            _trigger_inbox_runner = TriggerEventInboxRunner(
                inbox=TriggerEventInbox(
                    writer=store.insert_trigger_event if store is not None else None
                ),
            )
            _trigger_inbox_runner.start()
            logger.info("trigger-event inbox started")
    except Exception:
        logger.exception("trigger-event inbox did not start")

    # Backstop for the CP floor. Every in-process pause path is best-effort by
    # design, so a transient failure could otherwise leave an Active agent
    # spending below the floor with nothing to retry it.
    try:
        from billing.service import start_floor_sweep

        start_floor_sweep()
    except Exception:
        logger.exception("CP floor sweep did not start")

    try:
        from fleet.position_outbox import start_position_snapshot_outbox

        start_position_snapshot_outbox()
    except Exception:
        logger.exception("position snapshot outbox did not start")

    global _order_commit_task
    if _order_commit_task is None or _order_commit_task.done():
        _order_commit_task = asyncio.create_task(_order_commit_retry_loop())

    global _execution_intent_task
    if _execution_intent_task is None or _execution_intent_task.done():
        _execution_intent_task = asyncio.create_task(_execution_intent_retry_loop())

    # A control plane pinned to a template tag that no longer exists in Blaxel
    # looks entirely healthy and fails every agent creation. Say so at boot.
    try:
        from fleet.manager import get_sandbox_manager

        asyncio.create_task(get_sandbox_manager().verify_orchestrator_image())
    except Exception:
        logger.exception("orchestrator image verification did not start")

    if VOICE_ENABLED:
        import chat.voice.voice_agent as voice_agent

        try:
            await voice_agent.warm_voice_stack()
        except Exception:
            logger.exception("Voice warm-up failed")

    yield

    if _trigger_inbox_runner is not None:
        try:
            await _trigger_inbox_runner.stop()
        except Exception:
            logger.exception("trigger-event inbox shutdown failed")
        _trigger_inbox_runner = None

    try:
        from fleet.position_outbox import stop_position_snapshot_outbox

        await stop_position_snapshot_outbox()
    except Exception:
        logger.exception("position snapshot outbox shutdown failed")

    if _order_commit_task is not None:
        _order_commit_task.cancel()
        try:
            await _order_commit_task
        except asyncio.CancelledError:
            pass
        _order_commit_task = None

    if _execution_intent_task is not None:
        _execution_intent_task.cancel()
        try:
            await _execution_intent_task
        except asyncio.CancelledError:
            pass
        _execution_intent_task = None

    # Trading sessions hold pooled Polymarket clients on dedicated event-loop
    # threads (``trading.session``). They are daemon threads, so the process
    # would exit regardless, but draining them closes the SDK's sockets and
    # Privy's rather than dropping them mid-flight on a redeploy.
    try:
        from trading.session import shutdown as shutdown_trading_sessions

        await asyncio.to_thread(shutdown_trading_sessions)
    except Exception:
        logger.exception("Trading session shutdown failed")

    # Vendor clients (Predexon, 6551) and the MCP fallback client each hold a
    # keep-alive pool for the process lifetime instead of building a client per
    # call. Drain them for the same reason as the trading sessions above: close
    # sockets on redeploy rather than drop them mid-flight.
    try:
        from clients.vendor_tools import aclose_vendor_clients

        await aclose_vendor_clients()
    except Exception:
        logger.exception("vendor client shutdown failed")

    # ``RemoteExecutor`` pools one keep-alive client per event loop so a resting
    # order's status check does not re-handshake. Same reason as above.
    try:
        from trading.executor import aclose_execution_clients

        await aclose_execution_clients()
    except Exception:
        logger.exception("Execution HTTP client shutdown failed")


def _try_update_user_profile(zep_client: Zep, user_id: str, message: str) -> None:
    updates: dict = {}
    if m := _EMAIL_RE.search(message):
        updates["email"] = m.group(0)
    if m := _NAME_RE.search(message):
        parts = m.group(1).strip().split()
        updates["first_name"] = parts[0]
        if len(parts) > 1:
            updates["last_name"] = " ".join(parts[1:])
    if updates:
        try:
            zep_client.user.update(user_id=user_id, **updates)
        except Exception:
            pass


def _ensure_chat_thread(user: AuthedUser) -> str:
    """Provision (or re-verify) the user's Zep identity and web thread."""
    if zep is None:
        raise RuntimeError("Zep client is not configured.")
    return ensure_user_provisioned(zep, user)


def _reprovision_chat_thread(user: AuthedUser) -> str:
    """Force re-creation after Zep returns 404 for a thread we thought existed."""
    session = get_session(user.user_id)
    session.provisioned = False
    session.thread_id = None
    return _ensure_chat_thread(user)


def _frontend_url() -> str:
    """Next.js origin for UI redirects."""
    return (os.environ.get("FRONTEND_URL") or "").rstrip("/")


def _ui_response(path: str, request: Request):
    """302 to Next.js when FRONTEND_URL is set; otherwise 410 JSON."""
    base = _frontend_url()
    if base:
        qs = f"?{request.url.query}" if request.url.query else ""
        return RedirectResponse(url=f"{base}{path}{qs}", status_code=302)
    return JSONResponse(
        {
            "error": "UI moved",
            "frontend_url_required": True,
            "detail": "Set FRONTEND_URL to the Next.js origin, or open the frontend directly.",
            "path": path,
        },
        status_code=410,
    )


def _is_polymarket_history_noise(turn: dict[str, Any]) -> bool:
    """True when a stored turn clearly came from the Markets desk."""
    content = str(turn.get("content") or "").strip().lower()
    if not content:
        return False
    if "show markets for" in content:
        return True
    if "select the topics you want" in content or "click show markets" in content:
        return True
    if "i found markets for" in content:
        return True
    if "prediction markets across" in content:
        return True
    if "prediction market" in content and (
        content.startswith("here are") or "here are " in content[:24]
    ):
        return True
    # Chip-selection labels: "Strait of Hormuz · Geopolitics, Iran · Politics"
    if " · " in content and any(token in content for token in _POLYMARKET_TOPIC_TOKENS):
        return True
    return False


def _scrub_polymarket_turns_from_session_history(
    history: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Drop legacy Markets-desk turns that leaked into shared Session history."""
    if not history:
        return history
    drop: set[int] = set()
    for index, turn in enumerate(history):
        if not _is_polymarket_history_noise(turn):
            continue
        drop.add(index)
        role = str(turn.get("role") or "").lower()
        if role == "assistant" and index > 0:
            prev = history[index - 1]
            if str(prev.get("role") or "").lower() == "user":
                drop.add(index - 1)
        if role == "user" and index + 1 < len(history):
            nxt = history[index + 1]
            if str(nxt.get("role") or "").lower() == "assistant":
                drop.add(index + 1)
    if not drop:
        return history
    return [turn for index, turn in enumerate(history) if index not in drop]


async def _check_live_funding(registry: Any, *, requested_usd: float) -> JSONResponse | None:
    """Gate the live boundary before any row is written.

    A wallet must already exist, its on-chain balance must be readable, and the
    requested starting capital plus the other live agents' allocations must fit
    inside it. Fails closed when the balance cannot be read: live creation
    stays locked until the balance verifies.

    The balance is the Deposit Wallet's pUSD (``trading.wallet_balance``).
    """
    wallet = registry.load_user_wallet() or {}
    wallet_address = str(wallet.get("wallet_address") or "").strip()
    if not wallet_address:
        return JSONResponse(
            {
                "error": (
                    "You need a trading wallet first. Create it from the wallet "
                    "section in the agent panel (or Settings), then fund it and "
                    "try again."
                ),
                "action": "wallet_required",
            },
            status_code=409,
        )

    from trading.wallet_balance import live_capital_usd

    try:
        balance = await live_capital_usd(wallet)
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "wallet balance unreadable user_id=%s: %s", registry.user_id, exc
        )
        return JSONResponse(
            {
                "error": (
                    "Could not verify your wallet balance. Retry in a moment — "
                    "live trading stays locked until the balance is confirmed."
                ),
                "action": "wallet_balance_unverified",
            },
            status_code=503,
        )

    from trading.allocation import (
        AllocationError,
        assert_new_allocation_fits_balance,
    )

    try:
        assert_new_allocation_fits_balance(
            registry, requested_usd=requested_usd, balance_usd=balance
        )
    except AllocationError as exc:
        allocated, live_agents = _live_allocation(registry)
        return JSONResponse(
            {
                "error": str(exc),
                "action": "wallet_topup_required",
                "wallet": {
                    "pusd_balance": str(balance),
                    "allocated_usd": round(allocated, 2),
                    "live_agents": live_agents,
                    "unallocated_usd": round(
                        max(0.0, float(balance) - allocated), 2
                    ),
                    "requested_usd": round(float(requested_usd or 0), 2),
                },
            },
            status_code=402,
        )
    return None


def _live_allocation(registry: Any) -> tuple[float, int]:
    """Total allocated to this user's live agents, and how many. Never raises."""
    from trading.allocation import AllocationError, live_allocation

    try:
        return live_allocation(registry)
    except AllocationError:
        return 0.0, 0


def _deployed_usd(registry: Any) -> float | None:
    """Cost of shares held by open live positions, or None if unreadable."""
    from trading.allocation import AllocationError, deployed_usd

    try:
        return deployed_usd(registry)
    except AllocationError:
        return None


async def _user_wallet_payload(user_id: str) -> dict[str, Any]:
    """Assemble this user's wallet row into the API shape, including balance."""
    registry = AgentRegistry(user_id, zep=zep)
    wallet = registry.load_user_wallet() or {}
    wallet_address = str(wallet.get("wallet_address") or "").strip()

    allocated, live_agents = _live_allocation(registry)
    payload: dict[str, Any] = {
        "wallet_address": wallet_address,
        "withdraw_to": str(wallet.get("withdraw_to") or ""),
        "provisioned": bool(wallet_address),
        "allocated_usd": round(allocated, 2),
        "live_agents": live_agents,
        "pusd_balance": None,
        "collateral": {
            "symbol": "pUSD",
            "chain": "Polygon",
            "chain_id": 137,
            "decimals": 6,
        },
    }
    if not wallet_address:
        return payload

    from trading.wallet_balance import PUSD_CONTRACT_ADDRESS, get_pusd_balance

    payload["collateral"]["contract"] = PUSD_CONTRACT_ADDRESS
    deployed = await asyncio.to_thread(_deployed_usd, registry)
    if deployed is not None:
        payload["deployed_usd"] = round(deployed, 2)
    try:
        balance = await asyncio.to_thread(get_pusd_balance, wallet_address)
    except Exception as exc:  # noqa: BLE001
        logger.warning("wallet balance lookup failed user_id=%s: %s", user_id, exc)
        payload["balance_error"] = "Could not read the wallet balance."
        return payload
    payload["pusd_balance"] = str(balance)
    payload["unallocated_usd"] = round(max(0.0, float(balance) - allocated), 2)
    return payload


def _authorize_wake_callback(request: Request) -> JSONResponse | None:
    """Bearer check for every ``/api/internal/*`` route. Fails CLOSED.

    With neither ``CONDUENCE_WAKE_AUTH_TOKEN`` nor ``BL_API_KEY`` set the route
    cannot authenticate anyone, so it refuses with 503 (misconfigured, not
    permitted) instead of letting every caller in. A local run opts out with
    ``ALLOW_UNAUTHENTICATED_INTERNAL=1``.
    """
    from contracts.security.service_auth import AuthResult, check_bearer

    expected = (
        os.getenv("CONDUENCE_WAKE_AUTH_TOKEN") or os.getenv("BL_API_KEY") or ""
    ).strip()
    result = check_bearer(expected, request.headers.get("Authorization"))
    if result is AuthResult.UNCONFIGURED:
        logger.error(
            "internal route refused: neither CONDUENCE_WAKE_AUTH_TOKEN nor "
            "BL_API_KEY is set, so this route cannot authenticate anyone"
        )
        return JSONResponse({"error": "internal auth not configured"}, status_code=503)
    if result is AuthResult.DENIED:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    return None


async def _authorize_execution(
    request: Request, body: dict[str, Any]
) -> tuple[Any, Any, None] | tuple[None, None, JSONResponse]:
    """Return ``(registry, config, None)`` or ``(None, None, error_response)``."""
    denied = _authorize_wake_callback(request)
    if denied is not None:
        return None, None, denied

    agent_id = str(body.get("agent_id") or "").strip()
    if not agent_id:
        return None, None, JSONResponse({"error": "agent_id is required"}, status_code=400)
    user_id = str(body.get("user_id") or "").strip()
    if not user_id:
        return None, None, JSONResponse({"error": "user_id is required"}, status_code=400)

    registry = AgentRegistry(user_id, zep=zep)
    config = registry.get(agent_id)
    if config is None:
        # Also the scope check: a registry only ever sees its own user's
        # agents, so another user's agent id 404s here rather than executing.
        return None, None, JSONResponse({"error": "agent not found"}, status_code=404)
    return registry, config, None


async def _order_commit_retry_loop() -> None:
    from api.routers.internal_trading import _process_pending_order_commits
    while True:
        await _process_pending_order_commits()
        await asyncio.sleep(max(1.0, _env_float("ORDER_COMMIT_RETRY_SECONDS", 5.0)))


async def _execution_intent_retry_loop() -> None:
    """Retry high-level worker decisions only from the control plane."""
    from trading.intent_processor import process_pending_execution_intents

    while True:
        try:
            await process_pending_execution_intents()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("execution intent retry sweep failed")
        await asyncio.sleep(max(1.0, _env_float("EXECUTION_INTENT_RETRY_SECONDS", 5.0)))


def _combine_reply(discussion: str, memory_block: str | None = None) -> str:
    discussion = (discussion or "").strip()
    memory_block = (memory_block or "").strip()
    if discussion and memory_block:
        return f"{discussion}\n\n{memory_block}"
    return discussion or memory_block or ""


def _log_internal_auth_problem() -> None:
    """Say at boot, not at the first refused wake, that internal routes cannot
    authenticate anyone: a rollout missing the token otherwise looks like an
    outage with nothing in the logs to explain it."""
    from contracts.security.service_auth import startup_problem

    token = os.getenv("CONDUENCE_WAKE_AUTH_TOKEN") or os.getenv("BL_API_KEY") or ""
    problem = startup_problem(
        "control plane (CONDUENCE_WAKE_AUTH_TOKEN / BL_API_KEY)", token
    )
    if problem:
        logger.error(problem)


async def lifespan(app: FastAPI):

    global zep

    _log_internal_auth_problem()

    if config_status.ready:

        initialize_graph_clients()

        start_background_graph_refresh(zep)

        # NewsLiquid strategy.triggered fan-out runs in the dedicated Blaxel
        # event-dispatcher service (leader-elected WSS). This control plane
        # owns a separate WSS listener for direct trigger-owner notifications
        # and trigger-page persistence; it never drives a sandbox wake.

    # Trigger-event inbox: the control plane's own NewsLiquid listener. Every
    # frame for an active trigger bills its owner and queues their Telegram
    # alert — no agent route required. Alert rows live on notification_outbox;
    # an agent's events are the notifications for its enabled_triggers.
    # Gated by env, so API replicas and
    # tests import this app without opening a provider socket.
    try:
        global _trigger_inbox_runner

        from triggers.event_inbox import (
            TriggerEventInbox,
            TriggerEventInboxRunner,
            trigger_inbox_enabled,
        )

        if trigger_inbox_enabled():
            store = None
            try:
                from fleet.route_store import get_route_store

                store = get_route_store(require=False)
            except Exception:
                logger.exception(
                    "trigger receipt billing unavailable; "
                    "Telegram WSS listener remains active"
                )
            if store is None:
                logger.warning(
                    "trigger receipt billing disabled: no route store; "
                    "Telegram WSS listener remains active"
                )
            _trigger_inbox_runner = TriggerEventInboxRunner(
                inbox=TriggerEventInbox(
                    writer=store.insert_trigger_event if store is not None else None
                ),
            )
            _trigger_inbox_runner.start()
            logger.info("trigger-event inbox started")
    except Exception:
        logger.exception("trigger-event inbox did not start")

    # Backstop for the CP floor. Every in-process pause path is best-effort by
    # design, so a transient failure could otherwise leave an Active agent
    # spending below the floor with nothing to retry it.
    try:
        from billing.service import start_floor_sweep

        start_floor_sweep()
    except Exception:
        logger.exception("CP floor sweep did not start")

    try:
        from fleet.position_outbox import start_position_snapshot_outbox

        start_position_snapshot_outbox()
    except Exception:
        logger.exception("position snapshot outbox did not start")

    # Vendor tools run in this process (clients.vendor_tools): install the
    # ownership table's breakers and caps, and log any vendor with no key here,
    # before the refresh below makes its first provider call.
    try:
        from clients.vendor_tools import configure_control_plane_vendors

        configure_control_plane_vendors()
    except Exception:
        logger.exception("vendor configuration failed")

    # Market-panel data: the demand worker fetches cache misses; viewers
    # read stored rows (agents.market_refresh).
    try:
        from agents.market_refresh import start_market_refresh

        start_market_refresh()
    except Exception:
        logger.exception("market data refresh did not start")

    # Settles paused agents' resolved markets on a timer, under a lease, so the
    # open-markets and state reads do not have to (agents.reconcile_sweep).
    try:
        from agents.reconcile_sweep import start_reconcile_sweep

        start_reconcile_sweep()
    except Exception:
        logger.exception("reconcile sweep did not start")

    # Treasury: credits deposits where they land and finishes fund movements.
    # Off unless TREASURY_WATCH_ENABLED; one replica drives it under a lease.
    try:
        from treasury.watcher import start_treasury_watch

        start_treasury_watch()
    except Exception:
        logger.exception("treasury watch did not start")

    # Live stop-losses: one replica streams the held tokens' books and sells a
    # position the moment its stop is hit (trading.stop_watcher).
    try:
        from trading.stop_watcher import start_stop_watcher

        start_stop_watcher()
    except Exception:
        logger.exception("stop watcher did not start")

    global _order_commit_task
    if _order_commit_task is None or _order_commit_task.done():
        _order_commit_task = asyncio.create_task(_order_commit_retry_loop())

    global _execution_intent_task
    if _execution_intent_task is None or _execution_intent_task.done():
        _execution_intent_task = asyncio.create_task(_execution_intent_retry_loop())

    # A control plane pinned to a template tag that no longer exists in Blaxel
    # looks entirely healthy and fails every agent creation. Say so at boot.
    try:
        from fleet.manager import get_sandbox_manager

        asyncio.create_task(get_sandbox_manager().verify_orchestrator_image())
    except Exception:
        logger.exception("orchestrator image verification did not start")

    if VOICE_ENABLED:
        import chat.voice.voice_agent as voice_agent

        try:
            await voice_agent.warm_voice_stack()
        except Exception:
            logger.exception("Voice warm-up failed")

    yield

    if _trigger_inbox_runner is not None:
        try:
            await _trigger_inbox_runner.stop()
        except Exception:
            logger.exception("trigger-event inbox shutdown failed")
        _trigger_inbox_runner = None

    try:
        from fleet.position_outbox import stop_position_snapshot_outbox

        await stop_position_snapshot_outbox()
    except Exception:
        logger.exception("position snapshot outbox shutdown failed")

    try:
        from trading.stop_watcher import stop_stop_watcher

        await stop_stop_watcher()
    except Exception:
        logger.exception("stop watcher shutdown failed")

    try:
        from agents.market_refresh import stop_market_refresh

        await stop_market_refresh()
    except Exception:
        logger.exception("market data refresh shutdown failed")

    try:
        from agents.reconcile_sweep import stop_reconcile_sweep

        await stop_reconcile_sweep()
    except Exception:
        logger.exception("reconcile sweep shutdown failed")

    try:
        from treasury.watcher import stop_treasury_watch

        await stop_treasury_watch()
    except Exception:
        logger.exception("treasury watch shutdown failed")

    if _order_commit_task is not None:
        _order_commit_task.cancel()
        try:
            await _order_commit_task
        except asyncio.CancelledError:
            pass
        _order_commit_task = None

    if _execution_intent_task is not None:
        _execution_intent_task.cancel()
        try:
            await _execution_intent_task
        except asyncio.CancelledError:
            pass
        _execution_intent_task = None

    # Trading sessions hold pooled Polymarket clients on dedicated event-loop
    # threads (``trading.session``). They are daemon threads, so the process
    # would exit regardless, but draining them closes the SDK's sockets and
    # Privy's rather than dropping them mid-flight on a redeploy.
    try:
        from trading.session import shutdown as shutdown_trading_sessions

        await asyncio.to_thread(shutdown_trading_sessions)
    except Exception:
        logger.exception("Trading session shutdown failed")

    # Vendor clients (Predexon, 6551) and the MCP fallback client each hold a
    # keep-alive pool for the process lifetime instead of building a client per
    # call. Drain them for the same reason as the trading sessions above: close
    # sockets on redeploy rather than drop them mid-flight.
    try:
        from clients.vendor_tools import aclose_vendor_clients

        await aclose_vendor_clients()
    except Exception:
        logger.exception("vendor client shutdown failed")

    # ``RemoteExecutor`` pools one keep-alive client per event loop so a resting
    # order's status check does not re-handshake. Same reason as above.
    try:
        from trading.executor import aclose_execution_clients

        await aclose_execution_clients()
    except Exception:
        logger.exception("Execution HTTP client shutdown failed")

    # The Supabase stores share one keep-alive pool (core.http_pool).
    try:
        from core import http_pool

        await asyncio.to_thread(http_pool.close)
    except Exception:
        logger.exception("Supabase HTTP pool shutdown failed")


app = FastAPI(lifespan=lifespan)

_cors_origins = [
    o.strip()
    for o in os.environ.get(
        "CORS_ORIGINS",
        "http://localhost:3000,http://127.0.0.1:3000",
    ).split(",")
    if o.strip()
]

app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
# JSON payloads (agent state, open markets) are large and
# repetitive. Starlette skips ``text/event-stream`` on its own, so the SSE
# routes keep streaming unbuffered. Level 5 rather than the default 9: nearly
# the same ratio for JSON at a fraction of the CPU on a small instance.
app.add_middleware(GZipMiddleware, minimum_size=1000, compresslevel=5)

app.mount(
    "/images",
    StaticFiles(directory=str(REPO_ROOT / "frontend" / "public" / "images")),
    name="images",
)
