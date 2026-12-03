"""Orchestrator agent configuration model.

An orchestrator agent is user-created and user-owned: a named identity with a
user prompt, tool allowlist, and the open markets it currently tracks.

Configs are plain serializable dataclasses so the same object round-trips
through the durable store (Supabase/JSON), the Zep graph mirror, and the API.
"""
from __future__ import annotations

import logging
import re
import time
import uuid
from dataclasses import asdict, dataclass, field
from typing import Any

from contracts.agent.model_profiles import effective_reasoning_effort, resolve_agent_model
from contracts.agent.config import (
    MEMORY_TEMPERATURE_DEFAULT,
    MEMORY_SCOPE_HOPS_DEFAULT,
    REASONING_EFFORT_DEFAULT,
    REASONING_GUARD_DEFAULT,
    GraphBinding,
    normalize_graph_bindings,
    normalize_memory_temperature,
    normalize_reasoning_guard,
    normalize_memory_scope_hops,
    normalize_status_value,
    normalize_trading_mode,
    string_list,
)
from contracts.agent.scoring_policy import ScoringPolicy

_logger = logging.getLogger(__name__)


def _now_ms() -> int:
    return int(time.time() * 1000)


def new_agent_id() -> str:
    """Plain UUID — ``agent_registry.agent_id`` is a uuid PK in the v2 schema."""
    return str(uuid.uuid4())


def normalize_agent_name(name: str) -> str:
    """Canonical display name — trimmed, single-spaced, max 48 chars."""
    return re.sub(r"\s+", " ", str(name or "").strip())[:48]


DEFAULT_THRESHOLD = 0.55

#: Concurrent wakes a new agent gets. Five, matching the research lanes a
#: 6-slot account used to share across every agent it had — so a single-agent
#: account sees the same concurrency it had before, and a multi-agent account
#: gets more rather than less.
DEFAULT_AGENT_MAX_SLOTS = 1

#: Ceiling on the per-agent value. Not a billing limit — slot-seconds are metered
#: on release either way — but a typo of 5000 in the editor should not be able to
#: aim an unbounded fan-out at the fleet.
MAX_AGENT_MAX_SLOTS = 64


def normalize_max_slots(value: Any) -> int:
    """Clamp a user-supplied slot count into ``1..MAX_AGENT_MAX_SLOTS``.

    Zero and garbage both become the default rather than zero: an agent
    configured to run nothing is almost never what was meant, and it fails
    silently — the agent simply stops trading with no error anywhere.
    """
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return DEFAULT_AGENT_MAX_SLOTS
    if parsed <= 0:
        return DEFAULT_AGENT_MAX_SLOTS
    return min(parsed, MAX_AGENT_MAX_SLOTS)


def primary_graph_id(graphs: list[GraphBinding], fallback: str = "") -> str:
    if not graphs:
        return str(fallback or "").strip()
    return min(graphs, key=lambda g: (g.priority, g.graph_id)).graph_id


@dataclass
class OpenMarket:
    """One prediction market an orchestrator agent keeps open on its watchlist."""

    condition_id: str
    title: str = ""
    slug: str = ""
    market_url: str | None = None
    platform: str = "Polymarket"
    source_goal: str = ""  # the goal that surfaced this market
    graph_synced: bool = False  # watch entry originated from a graph MONITORS edge
    added_at: int = field(default_factory=_now_ms)
    last_price: float | None = None  # primary outcome price at last sweep
    last_checked_at: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "OpenMarket":
        market_url_raw = raw.get("market_url") if raw.get("market_url") is not None else raw.get("url")
        return cls(
            condition_id=str(raw.get("condition_id") or "").strip().lower(),
            title=str(raw.get("title") or ""),
            slug=str(raw.get("slug") or ""),
            market_url=(
                str(market_url_raw).strip()
                if market_url_raw not in (None, "")
                else None
            ),
            platform=str(raw.get("platform") or "Polymarket"),
            source_goal=str(raw.get("source_goal") or ""),
            graph_synced=bool(raw.get("graph_synced")),
            added_at=int(raw.get("added_at") or _now_ms()),
            last_price=raw.get("last_price"),
            last_checked_at=raw.get("last_checked_at"),
        )


@dataclass(kw_only=True)
class AgentConfig:
    """One user-owned orchestrator agent."""

    user_id: str
    agent_id: str = field(default_factory=new_agent_id)
    name: str
    # Reusable memory binds (priority 1 = highest). graph_id mirrors primary for compat.
    graphs: list[GraphBinding] = field(default_factory=list)
    graph_id: str = ""
    # Where the single Conduence user graph sits in priority order (null = skip).
    user_graph_priority: int | None = None
    # How many cause→effect hops past an event's seeds this agent may research
    # and trade (1..3). See orchestrator.loop.memory_scope.
    memory_scope_hops: int = MEMORY_SCOPE_HOPS_DEFAULT
    # How far wakes may reason and trade outside the operator's memory: "low"
    # (default), "medium" or "high". See contracts.agent.config.MEMORY_TEMPERATURES.
    memory_temperature: str = MEMORY_TEMPERATURE_DEFAULT
    # "on" watches each wake's reasoning as it streams and steers it back inside
    # the memory boundary; "off" (default) does not. See orchestrator.loop.guard.
    reasoning_guard: str = REASONING_GUARD_DEFAULT
    # "default" or a level (low|medium|high) its model offers, for Reasoning and
    # Decision. See contracts.agent.model_profiles.effective_reasoning_effort.
    reasoning_effort: str = REASONING_EFFORT_DEFAULT
    user_prompt: str = ""
    # Retained for backward compatibility with agents stored before the
    # instruction-graph feature was removed.
    user_prompt_seed_hash: str = ""
    role: str = "Orchestration"
    threshold: float | None = None
    status: str = "Active"
    trading_mode: str = "paper"  # paper | live
    trading_paused: bool = False
    # True only when Stripe billing paused this agent. It lets resubscription
    # resume system-paused agents without reviving user-paused ones.
    billing_paused: bool = False
    # none / low_cp / user / runtime_unhealthy — billing_paused alone cannot
    # distinguish a CP floor pause from a user pause.
    pause_reason: str = ""
    paused_from_status: str = ""
    # Trader-chosen, preset-based scoring formula for candidate markets (no
    # free-form expressions). Defaults reproduce today's hardcoded gates.
    scoring_policy: ScoringPolicy = field(default_factory=ScoringPolicy)
    # Selected MCP tools — the agent's one and only tool selection/catalog.
    tool_catalog: list[str] = field(default_factory=list)
    enabled_triggers: list[str] = field(default_factory=list)
    # Retained only so older persisted rows still deserialize. New agents select
    # ``model`` directly, and every loop state uses that exact deployment.
    llm_complexity: str = ""
    llm_provider: str = ""
    model: str = ""
    # Wakes this agent may run at once. Enforced in the dispatcher's memory by
    # ``DispatcherState.try_admit`` and priced by claim_pool_slot quota; zero
    # or unset means the deploy default.
    max_slots: int = DEFAULT_AGENT_MAX_SLOTS
    open_markets: list[OpenMarket] = field(default_factory=list)
    created_at: int = field(default_factory=_now_ms)
    updated_at: int = field(default_factory=_now_ms)

    def __post_init__(self) -> None:
        # Same rule as the sandbox's WakeConfig (contracts.agent.model_profiles).
        # A stored model that is not approved is a data problem worth a
        # warning; rows saved before explicit model selection carry none, and
        # are loaded too often to warn on every read.
        binding, fallback = resolve_agent_model(self.model)
        if fallback:
            log = _logger.warning if fallback["reason"] == "unknown_model" else _logger.debug
            log(
                "agent model fallback agent_id=%s requested=%r used=%s",
                getattr(self, "agent_id", ""),
                fallback["requested"],
                fallback["used"],
            )
        self.llm_provider = binding.provider
        self.model = binding.model
        self.reasoning_effort = effective_reasoning_effort(self.model, self.reasoning_effort)
        self.tool_catalog = string_list(self.tool_catalog)
        # Normalized here rather than at each call site: this value reaches the
        # dispatcher's admission gate, and a stored 0 from an older row would
        # silently stop the agent being woken at all.
        self.max_slots = normalize_max_slots(self.max_slots)

    def sync_primary_graph_fields(self) -> None:
        """Keep the legacy graph_id aligned with the highest-priority memory bind."""
        if not self.graphs and self.graph_id:
            self.graphs = [
                GraphBinding(
                    graph_id=self.graph_id,
                    priority=1,
                )
            ]
        if self.graphs:
            primary = min(self.graphs, key=lambda g: (g.priority, g.graph_id))
            self.graph_id = primary.graph_id

    def touch(self) -> None:
        # ``updated_at`` is also the per-agent runtime snapshot epoch.  A
        # second edit in the same millisecond must still outrank the snapshot
        # already accepted by a shared sandbox worker.
        self.updated_at = max(int(self.updated_at or 0) + 1, _now_ms())

    @property
    def is_active(self) -> bool:
        return normalize_status_value(self.status) == "Active"

    # NOTE: dead. No caller anywhere in app/ or blaxel/ — the loop,
    # the veto layer and sizing all ignore ``threshold`` entirely. Kept because
    # the value is persisted on every existing agent and surfaced in the deploy
    # form (now labelled inactive there, see agent/schema.py). Do not wire it up
    # without reading that comment first: a confidence floor would not have
    # stopped any of the churn it appears designed to stop.
    def effective_threshold(self) -> float:
        if self.threshold is None:
            return DEFAULT_THRESHOLD
        return float(self.threshold)

    def refresh_derived_fields(self) -> None:
        self.tool_catalog = string_list(self.tool_catalog)

    def monitor_market(
        self,
        market: dict[str, Any],
        *,
        source_goal: str = "",
        graph_synced: bool = False,
    ) -> bool:
        """Add one aligned market to the watch list. Returns False when known."""
        condition_id = str(
            market.get("conditionId") or market.get("condition_id") or ""
        ).strip().lower()
        title = str(market.get("question") or market.get("title") or "")
        if not condition_id and not title.strip():
            return False
        if condition_id and any(m.condition_id == condition_id for m in self.open_markets):
            return False
        if title.strip() and any(
            m.title.strip().lower() == title.strip().lower() for m in self.open_markets
        ):
            return False
        self.open_markets.append(
            OpenMarket(
                condition_id=condition_id,
                title=title,
                slug=str(market.get("slug") or ""),
                market_url=(
                    str(market.get("market_url") or market.get("url") or "").strip()
                    or None
                ),
                platform=str(market.get("platform") or "Polymarket"),
                source_goal=source_goal,
                graph_synced=graph_synced,
            )
        )
        self.touch()
        return True

    def unmonitor_market(self, *, condition_id: str = "", title: str = "") -> bool:
        """Remove one market from the watch list. Returns False when not found."""
        cid = (condition_id or "").strip().lower()
        title_norm = (title or "").strip().lower()
        before = len(self.open_markets)
        self.open_markets = [
            m
            for m in self.open_markets
            if not (
                (cid and m.condition_id == cid)
                or (title_norm and m.title.strip().lower() == title_norm)
            )
        ]
        if len(self.open_markets) == before:
            return False
        self.touch()
        return True

    def to_dict(self) -> dict[str, Any]:
        self.sync_primary_graph_fields()
        payload = asdict(self)
        payload["open_markets"] = [m.to_dict() for m in self.open_markets]
        payload["graphs"] = [g.to_dict() for g in self.graphs]
        payload["tool_catalog"] = list(self.tool_catalog)
        payload["enabled_triggers"] = list(self.enabled_triggers)
        payload["scoring_policy"] = self.scoring_policy.to_dict()
        return payload

    def to_registry_dict(self) -> dict[str, Any]:
        """Agent row payload for durable store — open markets live in their own table."""
        payload = self.to_dict()
        payload.pop("open_markets", None)
        return payload

    def to_api_dict(self) -> dict[str, Any]:
        """Client-facing shape (no user_id echo — the caller is the owner)."""
        self.sync_primary_graph_fields()
        return {
            "agent_id": self.agent_id,
            "graph_id": self.graph_id or "",
            "graphs": [g.to_dict() for g in self.graphs],
            "user_graph_priority": self.user_graph_priority,
            "memory_scope_hops": int(self.memory_scope_hops),
            "memory_temperature": normalize_memory_temperature(self.memory_temperature),
            "reasoning_guard": normalize_reasoning_guard(self.reasoning_guard),
            "reasoning_effort": effective_reasoning_effort(self.model, self.reasoning_effort),
            "name": self.name,
            "user_prompt": self.user_prompt,
            "role": self.role,
            "threshold": self.threshold,
            "status": self.status,
            "trading_mode": normalize_trading_mode(self.trading_mode),
            "trading_paused": bool(self.trading_paused),
            "billing_paused": bool(self.billing_paused),
            "pause_reason": str(self.pause_reason or ""),
            "paused_from_status": str(self.paused_from_status or ""),
            "scoring_policy": self.scoring_policy.to_dict(),
            "tool_catalog": list(self.tool_catalog),
            "enabled_triggers": list(self.enabled_triggers),
            "llm_complexity": self.llm_complexity,
            "llm_provider": self.llm_provider,
            "model": self.model,
            "max_slots": self.max_slots,
            "open_markets": [m.to_dict() for m in self.open_markets],
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "AgentConfig":
        user_prompt = str(raw.get("user_prompt") or "").strip()

        open_raw = raw.get("open_markets") or raw.get("monitored_markets") or []
        threshold_raw = raw.get("threshold")
        threshold: float | None
        if threshold_raw in (None, ""):
            threshold = None
        else:
            try:
                threshold = float(threshold_raw)
            except (TypeError, ValueError):
                threshold = None

        tool_catalog = string_list(raw.get("tool_catalog"))
        enabled_triggers = string_list(
            raw.get("enabled_triggers") or raw.get("enabled_strategies")
        )

        graph_id = str(raw.get("graph_id") or "").strip()
        graphs = normalize_graph_bindings(
            raw.get("graphs"),
            legacy_graph_id=graph_id,
            # Memory bindings are re-provisioned from their graph rows in the
            # memory project, never from a stored Zep user id.
            legacy_zep_user_id="",
        )
        if graphs and not graph_id:
            graph_id = primary_graph_id(graphs)
        user_graph_priority_raw = raw.get("user_graph_priority")
        user_graph_priority: int | None
        if user_graph_priority_raw in (None, "", False):
            user_graph_priority = None
        else:
            try:
                user_graph_priority = int(user_graph_priority_raw)
            except (TypeError, ValueError):
                user_graph_priority = None

        cfg = cls(
            user_id=str(raw.get("user_id") or ""),
            agent_id=str(raw.get("agent_id") or new_agent_id()),
            graphs=graphs,
            graph_id=graph_id,
            user_graph_priority=user_graph_priority,
            memory_scope_hops=normalize_memory_scope_hops(raw.get("memory_scope_hops")),
            memory_temperature=normalize_memory_temperature(raw.get("memory_temperature")),
            reasoning_guard=normalize_reasoning_guard(raw.get("reasoning_guard")),
            reasoning_effort=str(raw.get("reasoning_effort") or ""),
            name=normalize_agent_name(raw.get("name") or ""),
            user_prompt=user_prompt,
            user_prompt_seed_hash=str(raw.get("user_prompt_seed_hash") or "").strip(),
            role=str(raw.get("role") or "Orchestration").strip() or "Orchestration",
            threshold=threshold,
            status=str(raw.get("status") or "Active").strip() or "Active",
            trading_mode=normalize_trading_mode(raw.get("trading_mode")),
            trading_paused=bool(raw.get("trading_paused")),
            billing_paused=bool(raw.get("billing_paused")),
            pause_reason=str(raw.get("pause_reason") or "").strip(),
            paused_from_status=str(raw.get("paused_from_status") or "").strip(),
            scoring_policy=ScoringPolicy.from_dict(raw.get("scoring_policy")),
            tool_catalog=tool_catalog,
            enabled_triggers=enabled_triggers,
            llm_complexity=str(raw.get("llm_complexity") or ""),
            llm_provider=str(raw.get("llm_provider") or "").strip().lower(),
            model=str(raw.get("model") or "").strip(),
            max_slots=normalize_max_slots(raw.get("max_slots")),
            open_markets=[
                OpenMarket.from_dict(m)
                for m in open_raw
                if isinstance(m, dict)
            ],
            created_at=int(raw.get("created_at") or _now_ms()),
            updated_at=int(raw.get("updated_at") or _now_ms()),
        )
        cfg.sync_primary_graph_fields()
        return cfg
