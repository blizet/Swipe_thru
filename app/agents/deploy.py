"""Deploy /agents desk helpers (composer Agents chat mode removed).

User-owned orchestrators (Bob, Atlas, …) are created and managed from the
/agents desk APIs. Trading execution runs only on trigger-bound events via
the orchestrator runtime — never from chat.

This module keeps the deploy/open-markets/trading-mode helpers the desk
still calls: ``deploy_agent``, ``build_open_markets_view`` /
``build_open_markets_by_agent``, and ``apply_trading_mode_change``.
``provision_agent_runtime`` lives in ``agents.lifecycle``.
"""
from __future__ import annotations

import logging
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from agents.config import AgentConfig, normalize_trading_mode
from agents.schema import build_agent_config
from agents.store import AgentRegistry, AgentStoreError

logger = logging.getLogger(__name__)

def _orchestrator_agent_meta(config: AgentConfig | None) -> dict[str, str] | None:
    if config is None:
        return None
    return {
        "agent_id": config.agent_id,
        "name": config.name,
        "role": config.role,
    }


def _tool_trail_summary(tool_trail: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "round": entry.get("round"),
            "tool": entry.get("tool"),
            "success": entry.get("success"),
            "error": entry.get("error"),
        }
        for entry in tool_trail
        if entry.get("tool")
    ]


def _build_agent_routing(
    *,
    agents_action: str,
    orchestrator_agent: AgentConfig | None = None,
    goal: str = "",
    tool_trail: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    routing: dict[str, Any] = {"agents_action": agents_action}
    orch_meta = _orchestrator_agent_meta(orchestrator_agent)
    if orch_meta:
        routing["orchestrator_agent"] = orch_meta
    if goal.strip():
        routing["goal"] = goal.strip()
    if tool_trail:
        routing["tools"] = _tool_trail_summary(tool_trail)
    return routing


def _log_agent_routing(
    *,
    agents_action: str,
    orchestrator_agent: AgentConfig | None = None,
    goal: str = "",
    tool_trail: list[dict[str, Any]] | None = None,
) -> None:
    """Emit a single-line routing summary to the server terminal."""
    routing = _build_agent_routing(
        agents_action=agents_action,
        orchestrator_agent=orchestrator_agent,
        goal=goal,
        tool_trail=tool_trail,
    )
    parts = [f"task={routing['agents_action']}"]
    orch = routing.get("orchestrator_agent")
    if orch:
        parts.append(f"orchestrator={orch['name']}({orch['role']})")
    if routing.get("goal"):
        parts.append(f"goal={routing['goal']!r}")
    tools = routing.get("tools") or []
    if tools:
        tool_bits = [
            f"{t['tool']}:{'ok' if t.get('success') else 'fail'}"
            for t in tools
        ]
        parts.append(f"tools={', '.join(tool_bits)}")
    logger.info("[agents] %s", " ".join(parts))


def build_open_markets_by_agent(
    agents: list[AgentConfig],
    registry: AgentRegistry | None = None,
) -> list[dict[str, Any]]:
    """Group each agent's open watchlist markets for the side panel."""
    rows: list[dict[str, Any]] = []
    # One user-wide read grouped here, instead of one positions query per
    # agent. The store returns each agent's rows oldest-entry first, and
    # grouping keeps that relative order.
    positions_by_agent: dict[str, list[Any]] = {}
    if registry is not None:
        for position in registry.list_simulated_positions():
            positions_by_agent.setdefault(position.agent_id, []).append(position)
    for agent in agents:
        open_sims: dict[str, Any] = {}
        closed_sims: list[dict[str, Any]] = []
        for position in positions_by_agent.get(agent.agent_id, []):
            if position.status == "open":
                open_sims[position.condition_id] = position
            elif position.status == "closed":
                closed_sims.append(position.to_market_panel_dict())

        markets: list[dict[str, Any]] = []
        seen: set[str] = set()
        for market in agent.open_markets:
            key = market.condition_id or market.title.strip().lower()
            seen.add(key)
            sim = open_sims.get(market.condition_id)
            if sim is not None:
                panel = sim.to_market_panel_dict()
                # Prefer real entry time when watchlist added_at was never set (0).
                panel["added_at"] = int(market.added_at or 0) or int(
                    getattr(sim, "entry_at", 0) or 0
                )
                panel["source_goal"] = market.source_goal or sim.source_goal
                if not panel.get("market_url"):
                    panel["market_url"] = market.market_url
                markets.append(panel)
            else:
                row = market.to_dict()
                markets.append(row)

        for cid, position in open_sims.items():
            if cid in seen:
                continue
            panel = position.to_market_panel_dict()
            panel["added_at"] = int(getattr(position, "entry_at", 0) or 0)
            markets.append(panel)

        closed_sims.sort(
            key=lambda row: int((row.get("simulation") or {}).get("exit_at") or 0),
            reverse=True,
        )
        rows.append(
            {
                "agent": {
                    "agent_id": agent.agent_id,
                    "name": agent.name,
                    "role": agent.role,
                },
                "markets": markets,
                "closed_trades": closed_sims,
            }
        )
    return rows


_REJECT_ACTIONS = frozenset({"ignore_event", "avoid_market"})


def _evidence_summaries(evidence: list[dict[str, Any]], *, limit: int = 6) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for item in evidence or []:
        if not isinstance(item, dict):
            continue
        summary = str(item.get("summary") or "").strip()
        if not summary:
            continue
        out.append(
            {
                "polarity": str(item.get("polarity") or "").strip(),
                "source": str(item.get("source") or item.get("tool_name") or "").strip(),
                "summary": summary,
            }
        )
        if len(out) >= limit:
            break
    return out


_TRIGGER_TRIGGERED_RE = re.compile(
    r"^Trigger\s+['\"][^'\"]+['\"]\s+triggered:\s*",
    re.IGNORECASE,
)
_TRIGGER_TRIGGERED_ONLY_RE = re.compile(
    r"^Trigger\s+['\"][^'\"]+['\"]\s+triggered\s*$",
    re.IGNORECASE,
)


def _clean_event_title(raw: str) -> str:
    """Drop wake boilerplate like ``Trigger 'foo' triggered: …`` from titles."""
    text = str(raw or "").strip()
    if not text:
        return ""
    stripped = _TRIGGER_TRIGGERED_RE.sub("", text).strip()
    if not stripped:
        stripped = _TRIGGER_TRIGGERED_ONLY_RE.sub("", text).strip()
    return stripped or text


_PLATFORM = "Polymarket"


def _is_polymarket_market(condition_id: Any) -> bool:
    """Whether a run's market is a Polymarket one: a condition id, or none recorded.

    Runs recorded before Polymarket became the only venue can carry ids of
    other venues; their markets are not listed.
    """
    cid = str(condition_id or "").strip().lower()
    return not cid or cid.startswith("0x")


def _aligned_markets_from_run(run: Any) -> list[dict[str, Any]]:
    """Markets explored during a wake run (from context_snapshot or decision)."""
    snapshot = run.context_snapshot if isinstance(run.context_snapshot, dict) else {}
    raw = snapshot.get("aligned_markets")
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    if isinstance(raw, list):
        for item in raw:
            if not isinstance(item, dict):
                continue
            title = str(
                item.get("title") or item.get("question") or item.get("market_ref") or ""
            ).strip()
            condition_id = str(item.get("condition_id") or "").strip().lower()
            slug = str(item.get("slug") or "").strip()
            event_slug = str(item.get("event_slug") or item.get("eventSlug") or "").strip()
            key = condition_id or slug or event_slug or title.lower()
            if not key or key in seen or not _is_polymarket_market(condition_id):
                continue
            seen.add(key)
            market_url = item.get("market_url") or item.get("url")
            out.append(
                {
                    "title": title or condition_id or slug or "Market",
                    "question": title,
                    "condition_id": condition_id,
                    "slug": slug,
                    "event_slug": event_slug,
                    "market_url": market_url,
                    "platform": _PLATFORM,
                }
            )
    market_ref = str(run.market_ref or "").strip()
    if market_ref:
        key = (
            str(run.condition_id or "").strip().lower()
            or str(run.slug or "").strip()
            or market_ref.lower()
        )
        if key not in seen and _is_polymarket_market(run.condition_id):
            out.insert(
                0,
                {
                    "title": market_ref,
                    "question": market_ref,
                    "condition_id": str(run.condition_id or "").strip().lower(),
                    "slug": str(run.slug or "").strip(),
                    "market_url": run.market_url,
                    "platform": _PLATFORM,
                },
            )
    return out


def _rejected_market_row(run: Any) -> dict[str, Any] | None:
    """One rejected-event row for the panel, or ``None`` if the run was not one."""
    action = str(run.final_action or "").strip().lower()
    status = str(run.status or "").strip().lower()
    outcome = getattr(run, "execution_outcome", {}) or {}
    # A partly executed run was entered; only a run every intent refused is rejected.
    refused = str(outcome.get("status") or "").strip().lower() == "rejected"
    execution_error = str(outcome.get("error") or "").strip() if refused else ""
    if action not in _REJECT_ACTIONS and status != "ignored" and not refused:
        return None
    reason = str(run.reasoning_summary or "").strip()
    error = str(run.error or "").strip()
    why = f"Execution rejected: {execution_error}" if execution_error else reason or error
    market_ref = str(run.market_ref or "").strip()
    event_id = str(run.event_id or "").strip()
    details = run.event_details if isinstance(run.event_details, dict) else {}
    event_title = _clean_event_title(
        str(
            details.get("summary")
            or details.get("headline")
            or details.get("heading")
            or ""
        ).strip()
    )
    title = (
        event_title
        or market_ref
        or (f"Event {event_id}" if event_id else "Rejected event")
    )
    return {
        "run_id": run.run_id,
        "event_id": event_id,
        "action": action or "ignore_event",
        "status": "execution_rejected" if refused else status or "ignored",
        "kind": run.kind,
        "source": run.source,
        "condition_id": str(run.condition_id or "").strip().lower(),
        "market_id": str(run.market_id or "").strip(),
        "title": title,
        "market_ref": market_ref,
        "slug": str(run.slug or "").strip(),
        "market_url": run.market_url,
        "aligned_markets": _aligned_markets_from_run(run),
        "event_details": details,
        "platform": _PLATFORM,
        "rejected_at": run.created_at or run.completed_at or run.utc_now,
        "started_at": run.created_at or run.utc_now,
        "completed_at": run.completed_at,
        "rejection_reason": why,
        "error": error,
        "thesis_snapshot": str(run.thesis_snapshot or "").strip(),
        "trigger_id": run.trigger_id,
        "estimated_prob": run.estimated_prob,
        "market_implied_prob": run.market_implied_prob,
        "conviction_before": run.conviction_before,
        "conviction_after": run.conviction_after,
        "active_rule_ids": list(run.active_rule_ids or []),
        "evidence": _evidence_summaries(list(run.evidence or [])),
        "source_goal": why,
        "simulation": {
            "status": "rejected",
            "entry_thesis": why,
        },
    }


def _rejected_markets_for_agent(
    user_id: str,
    agent_id: str,
    *,
    limit: int = 500,
) -> list[dict[str, Any]]:
    """Rejected wake events from ``orchestrator_runs`` (ignore / avoid).

    ``rejected_only`` makes the database drop every run that is not a rejection
    *before* ``limit`` applies, so the newest ``limit`` rejections are exact and
    the read is bounded. This used to pull the agent's entire run history (an
    agent with thousands of wakes meant megabytes per request) because filtering
    after a small pre-fetch limit silently dropped older skipped events.
    """
    from persistence import get_ledger

    try:
        runs = get_ledger().list_runs(
            user_id,
            agent_id=agent_id,
            limit=limit,
            slim=True,
            rejected_only=True,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "rejected markets list_runs failed for %s: %s",
            agent_id,
            exc,
        )
        return []
    rejected: list[dict[str, Any]] = []
    for run in runs:
        row = _rejected_market_row(run)
        if row is None:
            continue
        rejected.append(row)
        if len(rejected) >= limit:
            break
    return rejected


#: One request per agent, a handful at a time, on one pool shared by every
#: request: each read is bounded, so the wall time is the slowest agent rather
#: than the sum, and a burst of page loads cannot multiply the fan-out.
_REJECTED_READ_WORKERS = 5
_rejected_pool: ThreadPoolExecutor | None = None
_rejected_pool_lock = threading.Lock()


def _rejected_read_pool() -> ThreadPoolExecutor:
    global _rejected_pool
    pool = _rejected_pool
    if pool is None:
        with _rejected_pool_lock:
            if _rejected_pool is None:
                _rejected_pool = ThreadPoolExecutor(
                    max_workers=_REJECTED_READ_WORKERS,
                    thread_name_prefix="rejected-markets",
                )
            pool = _rejected_pool
    return pool


def attach_rejected_markets(
    by_agent: list[dict[str, Any]],
    *,
    user_id: str,
) -> list[dict[str, Any]]:
    """Attach per-agent rejected events from ``orchestrator_runs``."""
    agent_ids = [str((row.get("agent") or {}).get("agent_id") or "") for row in by_agent]
    wanted = [aid for aid in dict.fromkeys(agent_ids) if aid]

    def _one(agent_id: str) -> list[dict[str, Any]]:
        try:
            return _rejected_markets_for_agent(user_id, agent_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("attach_rejected_markets failed for %s: %s", agent_id, exc)
            return []

    if len(wanted) > 1:
        rejected = dict(zip(wanted, _rejected_read_pool().map(_one, wanted)))
    else:
        rejected = {aid: _one(aid) for aid in wanted}
    for row, agent_id in zip(by_agent, agent_ids):
        row["rejected_markets"] = rejected.get(agent_id, []) if agent_id else []
    return by_agent


def build_open_markets_view(registry: AgentRegistry, zep=None) -> list[dict[str, Any]]:
    """Group open markets by agent from the durable store (DB / JSON)."""
    _ = zep  # kept for call-site compatibility; markets are not synced from Zep
    agents = registry.list_agents()
    by_agent = build_open_markets_by_agent(agents, registry)
    return attach_rejected_markets(by_agent, user_id=registry.user_id)


class AgentsTurnOutcome:
    """Result envelope the server serializes for the frontend."""

    def __init__(
        self,
        reply: str,
        *,
        action: str = "agents_reply",
        agents: list[AgentConfig] | None = None,
        draft: dict[str, Any] | None = None,
        missing_fields: list[str] | None = None,
        open_markets_by_agent: list[dict[str, Any]] | None = None,
        pending_trading_mode: dict[str, Any] | None = None,
        triggers: list[dict[str, Any]] | None = None,
    ) -> None:
        self.reply = reply
        self.action = action
        self.agents = agents or []
        self.draft = draft
        self.missing_fields = missing_fields or []
        self.open_markets_by_agent = open_markets_by_agent or []
        self.pending_trading_mode = pending_trading_mode
        self.triggers = triggers or []

    def to_api_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"reply": self.reply, "action": self.action}
        if self.agents:
            payload["agents"] = [a.to_api_dict() for a in self.agents]
        if self.draft is not None:
            payload["draft"] = self.draft
        if self.missing_fields:
            payload["missing_fields"] = self.missing_fields
        if self.open_markets_by_agent:
            payload["open_markets_by_agent"] = self.open_markets_by_agent
            payload["total_open_markets"] = sum(
                len(row.get("markets") or []) for row in self.open_markets_by_agent
            )
        if self.pending_trading_mode:
            payload["pending_trading_mode"] = self.pending_trading_mode
        if self.triggers:
            payload["triggers"] = self.triggers
        return payload


def deploy_agent(
    registry: AgentRegistry,
    payload: dict[str, Any],
) -> tuple[AgentConfig | None, str | None]:
    """Persist one complete agent configuration from the deploy form.

    Runtime provisioning and trigger-route publication run synchronously in
    the API lifecycle after this durable configuration is created.
    """
    config, error = build_agent_config(registry.user_id, payload)
    if error or config is None:
        return None, error or "Invalid agent configuration."

    config.status = "Testing"  # Active only after sandbox + routes are healthy

    try:
        registry.create(config)
    except AgentStoreError as exc:
        return None, str(exc)

    _log_agent_routing(
        agents_action="deploy_agent",
        orchestrator_agent=config,
    )
    return config, None


def apply_trading_mode_change(
    registry: AgentRegistry,
    config: AgentConfig,
    trading_mode: str,
    *,
    confirmed: bool = False,
) -> AgentsTurnOutcome:
    """Set paper/live mode with live-switch confirmation.

    Live mode requires a wallet that already exists*: it is created explicitly
    (``POST /api/user/wallet``) and must already cover the requested starting
    capital. The route handlers attach the owner's wallet address onto the
    agent row and run the funding gate before this (synchronous) function ever
    runs. There is no user-supplied wallet address or private key path, and no
    wallet is generated here.
    """
    mode = normalize_trading_mode(trading_mode)
    current = normalize_trading_mode(config.trading_mode)

    if mode == current:
        return AgentsTurnOutcome(
            f"{config.name} is already in {mode} mode.",
            action="agents_list",
            agents=registry.list_agents(),
        )

    if mode == "live" and not confirmed:
        return AgentsTurnOutcome(
            (
                f"Switch {config.name} to live trading mode? All your agents "
                "share one Conduence-custodied trading wallet — you fund it, "
                "you never handle a private key. Live mode places real CLOB "
                "orders with real funds. Confirm below or reply: "
                "\"yes, switch {name} to live\"."
            ).format(name=config.name),
            action="agent_trading_mode_confirm",
            agents=[config],
            pending_trading_mode={
                "agent_id": config.agent_id,
                "agent_name": config.name,
                "trading_mode": "live",
            },
        )

    if mode == "live" and not registry.has_user_wallet():
        return AgentsTurnOutcome(
            (
                f"{config.name} could not be switched to live mode: wallet "
                "provisioning did not complete. Try again."
            ),
            action="agents_list",
            agents=registry.list_agents(),
        )

    config.trading_mode = mode
    registry.update(config)
    _log_agent_routing(
        agents_action="update_trading_mode",
        orchestrator_agent=config,
    )
    mode_label = "paper (simulated)" if mode == "paper" else "live"
    return AgentsTurnOutcome(
        f"{config.name} is now in {mode_label} trading mode.",
        action="agent_trading_mode_updated",
        agents=registry.list_agents(),
    )
