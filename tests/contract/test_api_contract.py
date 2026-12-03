"""Every registered route must be documented here, and every row must exist.

This is the full route inventory from Phase 0 of cleanup.md: 111 HTTP
(path, method) pairs plus the one WebSocket, framework defaults (openapi,
docs, redoc) and mounted statics excluded. Two directions, so the table is a
fence on both sides: a decorator changed without a row fails one way, a row
pointing at a route that no longer exists fails the other.

AGENTS.md requires a row here for any new or changed ``@app.*`` route — shape
only, no route body, no business outcome, no populated DB.
``app/api/server.py`` is 5,900+ lines with 100+ inline decorators and no
``APIRouter``, so a behavior test against it is explicitly banned; this file
is the thing that gates route changes until it is split.

Never open a second file for API route contracts.
"""
from __future__ import annotations

from starlette.routing import WebSocketRoute

from fastapi.routing import (
    APIWebSocketRoute,
    _EffectiveRouteContext,
    _IncludedRouter,
)

from api.server import app

# (path, method) — one row per registered route. ``WS`` marks a WebSocket.
ROUTES: tuple[tuple[str, str], ...] = (
    ("/", "GET"),
    # Pages
    ("/agents", "GET"),
    ("/chat", "GET"),
    ("/embed/graph", "GET"),
    ("/explore", "GET"),
    ("/graph", "GET"),
    ("/markets", "GET"),
    # Config
    ("/api/config", "GET"),
    ("/api/profile", "GET"),
    ("/api/voice/config", "GET"),
    # Billing
    ("/api/billing/admin/adjust", "POST"),
    ("/api/billing/checkout-session", "POST"),
    ("/api/billing/payments", "GET"),
    ("/api/billing/portal-session", "POST"),
    ("/api/billing/status", "GET"),
    ("/api/billing/usage", "GET"),
    ("/api/billing/usage/summary", "GET"),
    ("/api/billing/webhook", "POST"),
    # Graph
    ("/api/graph", "GET"),
    ("/api/graph/edges/{uuid}", "DELETE"),
    ("/api/graph/edges/{uuid}", "PATCH"),
    ("/api/graph/nodes/{uuid}", "DELETE"),
    ("/api/graph/nodes/{uuid}", "PATCH"),
    ("/api/graph/schema", "GET"),
    ("/api/graph/triples", "POST"),
    ("/api/graphs", "GET"),
    ("/api/graphs", "POST"),
    ("/api/graphs/active", "PUT"),
    ("/api/graphs/{graph_id}", "DELETE"),
    ("/api/graphs/{graph_id}", "GET"),
    # Chat and memories
    ("/api/chat", "POST"),
    ("/api/chat/brainstorm/stream", "POST"),
    ("/api/chat/brainstorm/guest/budget", "GET"),
    ("/api/chat/brainstorm/guest/stream", "POST"),
    ("/api/history", "GET"),
    ("/api/memories", "GET"),
    ("/api/memory/forget", "POST"),
    # Voice
    ("/api/voice/clear", "POST"),
    ("/api/voice/latency", "POST"),
    ("/api/voice/last-markets", "GET"),
    ("/api/voice/last-markets/clear", "POST"),
    ("/ws/voice", "WS"),
    # Brainstorm
    ("/api/brainstorm/sessions", "GET"),
    ("/api/brainstorm/sessions", "POST"),
    ("/api/brainstorm/sessions/{session_id}", "DELETE"),
    ("/api/brainstorm/sessions/{session_id}", "PATCH"),
    ("/api/brainstorm/sessions/{session_id}/messages", "GET"),
    # Markets
    ("/api/cohorts/stats", "GET"),
    ("/api/leaderboard", "GET"),
    ("/api/markets/charts", "GET"),
    ("/api/markets/detail", "GET"),
    ("/api/markets/open-interest", "GET"),
    ("/api/smart-money/activity", "GET"),
    # Wallets
    ("/api/wallets/filter", "GET"),
    ("/api/wallets/{wallet_address}/similar", "GET"),
    # Agents
    ("/api/agent-access", "GET"),
    ("/api/agent-access", "POST"),
    ("/api/agent-access/review", "GET"),
    ("/api/agent-access/decision", "POST"),
    ("/api/agents", "GET"),
    ("/api/agents", "POST"),
    ("/api/agents/open-markets", "GET"),
    ("/api/agents/schema", "GET"),
    ("/api/agents/{agent_id}", "DELETE"),
    ("/api/agents/{agent_id}", "GET"),
    ("/api/agents/{agent_id}", "PATCH"),
    ("/api/agents/{agent_id}/decisions", "GET"),
    ("/api/agents/{agent_id}/events", "GET"),
    ("/api/agents/{agent_id}/pause", "POST"),
    ("/api/agents/{agent_id}/positions/{position_id}/close", "POST"),
    ("/api/agents/{agent_id}/redeploy", "POST"),
    ("/api/agents/{agent_id}/resume", "POST"),
    ("/api/agents/{agent_id}/rules", "POST"),
    ("/api/agents/{agent_id}/runs/{run_id}", "GET"),
    ("/api/agents/{agent_id}/state", "GET"),
    # Triggers and strategies
    ("/api/strategies", "GET"),
    ("/api/strategies", "POST"),
    ("/api/strategies/schema", "GET"),
    ("/api/strategies/{trigger_id}", "DELETE"),
    ("/api/strategies/{trigger_id}/evidence", "GET"),
    ("/api/strategies/{trigger_id}/lifecycle", "PATCH"),
    ("/api/strategies/{trigger_id}/runs", "GET"),
    ("/api/triggers", "GET"),
    ("/api/triggers", "POST"),
    ("/api/triggers/schema", "GET"),
    ("/api/triggers/{trigger_id}", "DELETE"),
    ("/api/triggers/{trigger_id}", "PATCH"),
    ("/api/strategies/{trigger_id}", "PATCH"),
    ("/api/triggers/{trigger_id}/events", "GET"),
    ("/api/triggers/{trigger_id}/events/series", "GET"),
    ("/api/triggers/{trigger_id}/evidence", "GET"),
    ("/api/triggers/{trigger_id}/lifecycle", "PATCH"),
    ("/api/triggers/{trigger_id}/runs", "GET"),
    # Telegram
    ("/api/telegram/link", "DELETE"),
    ("/api/telegram/link", "POST"),
    ("/api/telegram/status", "GET"),
    ("/api/telegram/webhook", "POST"),
    # Waitlist
    ("/api/waitlist", "POST"),
    # User
    ("/api/user", "GET"),
    ("/api/user/wallet", "GET"),
    ("/api/user/wallet", "POST"),
    ("/api/user/wallet/withdraw", "POST"),
    ("/api/user/wallet/withdraw-address", "POST"),
    # Treasury
    ("/api/treasury/accounts", "POST"),
    ("/api/treasury/portfolio", "GET"),
    ("/api/treasury/sync", "POST"),
    ("/api/treasury/withdraw", "POST"),
    # Internal runtime
    ("/api/internal/agents/{agent_id}/unservable", "POST"),
    ("/api/internal/orchestrator-runs/check-batch", "POST"),
    ("/api/internal/orchestrator-runs/{event_id}", "POST"),
    ("/api/internal/reconcile-routes", "POST"),
    # Internal trading
    ("/api/internal/trading/orders", "POST"),
    ("/api/internal/trading/paper-intents", "POST"),
    ("/api/internal/trading/orders/cancel", "POST"),
    ("/api/internal/trading/orders/get", "POST"),
    ("/api/internal/trading/redeem", "POST"),
    ("/api/internal/trading/resolve-market", "POST"),
)

#: Framework defaults and mounted statics, on both sides of the comparison so
#: the inventory stays what the application declares, not what Starlette adds.
_FRAMEWORK_PREFIXES = ("/assets", "/static", "/images", "/docs", "/redoc")
_FRAMEWORK_EXACT = {"/openapi.json", "/api/docs", "/favicon.ico"}


def _expand_included(route: object) -> list[object]:
    """Unwrap FastAPI's lazy included routers into concrete routes.

    Phase 2 composes ``app`` from per-domain ``APIRouter`` modules, and this
    FastAPI represents each ``include_router`` as an ``_IncludedRouter``
    wrapper whose effective candidates are the same walk the request-time
    matcher performs. The inventory below must count the same routes the
    runtime serves, so it expands those wrappers instead of reading them
    as (path-less, methods-less) route rows.
    """
    if isinstance(route, _IncludedRouter):
        out: list[object] = []
        for candidate in route.effective_candidates():
            out.extend(_expand_included(candidate))
        return out
    if isinstance(route, _EffectiveRouteContext):
        # API routes carry path/methods on the context itself; WebSocket and
        # plain routes materialize a concrete starlette_route instead.
        return [route if route.starlette_route is None else route.starlette_route]
    return [route]


def _registered_routes() -> set[tuple[str, str]]:
    found: set[tuple[str, str]] = set()
    for wrapper in app.routes:
        for route in _expand_included(wrapper):
            path = getattr(route, "path", None)
            if not path or path in _FRAMEWORK_EXACT:
                continue
            if path.startswith(_FRAMEWORK_PREFIXES):
                continue
            methods = getattr(route, "methods", None)
            if methods:
                for method in methods:
                    found.add((path, method))
            elif isinstance(route, WebSocketRoute) or isinstance(
                getattr(route, "original_route", None), APIWebSocketRoute
            ):
                found.add((path, "WS"))
    return found


def test_every_documented_route_exists_with_its_method() -> None:
    """A row that names a route the app does not actually have is a lie."""
    registered = _registered_routes()
    missing = [row for row in ROUTES if row not in registered]
    assert not missing, f"documented route(s) missing from app.routes: {missing}"


def test_every_registered_route_is_documented() -> None:
    """A decorator changed without a row here passes review and then drifts."""
    registered = _registered_routes()
    undocumented = sorted(registered - set(ROUTES))
    assert not undocumented, (
        "app.routes registers (path, method) rows this table does not document. "
        f"Extend ROUTES in the same commit: {undocumented}"
    )


def test_the_route_table_has_no_duplicate_rows() -> None:
    assert len(ROUTES) == len(set(ROUTES))


def test_pass_record_to_dict_carries_every_stage_visit() -> None:
    """``PassRecord.to_dict`` crosses into the persisted run audit and the
    reasoning UI, so a field the loop writes but to_dict drops is a field the
    audit silently loses. Agrees: orchestrator.loop.state.PassRecord and
    orchestrator.loop.record.build_loop_audit."""
    from orchestrator.loop.state import PassRecord

    record = PassRecord(round_no=3)
    record.requested_by = "reasoning"
    record.record_visit(
        "reasoning", started_at="t1", completed_at="t2", duration_ms=4.0, lap=1
    )
    record.record_visit(
        "reasoning", started_at="t3", completed_at="t4", duration_ms=6.0, lap=2
    )
    record.record_visit(
        "decision", started_at="t5", completed_at="t6", duration_ms=2.0, act="skip"
    )

    payload = record.to_dict()

    assert payload["requested_by"] == "reasoning", (
        "PassRecord.requested_by must reach build_loop_audit — it marks which "
        "gather round a stage explicitly asked for, and the audit has to show it"
    )
    assert [v["lap"] for v in payload["reasoning_visits"]] == [1, 2]
    assert [v["act"] for v in payload["decision_visits"]] == ["skip"]
    assert payload["reasoning_duration_ms"] == 10.0
    assert payload["context_visits"] == []


def test_the_wake_budget_reaches_the_loop_audit() -> None:
    """Agrees: orchestrator.loop.state.WakeBudget and
    orchestrator.loop.record.build_loop_audit."""
    from orchestrator.loop.state import WakeBudget

    keys = set(WakeBudget(started_monotonic_s=0.0).to_dict())

    assert {"max_llm_calls", "spent_llm_calls", "spent_tool_calls", "exhausted"} <= keys
