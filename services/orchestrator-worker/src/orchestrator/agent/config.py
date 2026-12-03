"""The agent configuration one wake runs with.

Built by the sandbox from the snapshot the dispatcher hands it
(``worker._config_to_agent``) — never read from, or written back to, a store.
The control plane's ``agents.config.AgentConfig`` is the stored agent; this
carries only what a wake reads, normalized by the same shared rules
(``contracts.agent``).
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

from contracts.agent.config import (
    MEMORY_TEMPERATURE_DEFAULT,
    MEMORY_SCOPE_HOPS_DEFAULT,
    REASONING_EFFORT_DEFAULT,
    REASONING_GUARD_DEFAULT,
    GraphBinding,
    normalize_memory_temperature,
    normalize_memory_scope_hops,
    normalize_reasoning_guard,
    normalize_status_value,
    string_list,
)
from contracts.agent.model_profiles import effective_reasoning_effort, resolve_agent_model
from contracts.agent.scoring_policy import ScoringPolicy

logger = logging.getLogger(__name__)


@dataclass(kw_only=True)
class WakeConfig:
    """One agent, as far as a single wake needs to know it."""

    user_id: str
    agent_id: str
    name: str = ""
    user_prompt: str = ""
    tool_catalog: list[str] = field(default_factory=list)
    status: str = "Active"
    trading_mode: str = "paper"  # paper | live
    trading_paused: bool = False
    threshold: float | None = None
    scoring_policy: ScoringPolicy = field(default_factory=ScoringPolicy)
    # Reusable memory binds (priority 1 = highest).
    graphs: list[GraphBinding] = field(default_factory=list)
    # Where the single Conduence user graph sits in priority order (null = skip).
    user_graph_priority: int | None = None
    # How many cause→effect hops past an event's seeds this agent may trade.
    memory_scope_hops: int = MEMORY_SCOPE_HOPS_DEFAULT
    # "low", "medium" or "high": how far the wake may go outside memory.
    memory_temperature: str = MEMORY_TEMPERATURE_DEFAULT
    # "on" watches reasoning as it streams and steers it back inside the memory.
    reasoning_guard: str = REASONING_GUARD_DEFAULT
    # "default" or a level its model offers; sets Reasoning's and Decision's
    # effort and thinking budget (contracts.agent.model_profiles).
    reasoning_effort: str = REASONING_EFFORT_DEFAULT
    # Retained only for snapshots written before explicit model selection.
    llm_complexity: str = ""
    llm_provider: str = ""
    model: str = ""
    # The model the snapshot asked for, before normalization. A retired
    # deployment remapped on purpose (grok-4.6 -> grok-4.7) shows here next to
    # ``model``; it is not a fallback.
    model_requested: str = ""
    # Set only when the requested model is missing or not an approved
    # deployment and the wake runs on the default instead:
    # ``{"requested", "used", "reason"}``. Persisted with the run, never silent.
    model_fallback: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        requested = str(self.model or "").strip()
        binding, self.model_fallback = resolve_agent_model(requested)
        if self.model_fallback:
            # Same rule as agents.config.AgentConfig: a snapshot saved before
            # explicit model selection has no model at all, which is expected
            # (debug); only an unknown deployment name is worth a warning.
            log = (
                logger.warning
                if self.model_fallback.get("reason") == "unknown_model"
                else logger.debug
            )
            log(
                "agent model fallback agent_id=%s requested=%r used=%s",
                self.agent_id,
                requested,
                binding.model,
            )
        self.model_requested = requested
        self.llm_provider = binding.provider
        self.model = binding.model
        self.tool_catalog = string_list(self.tool_catalog)
        self.memory_scope_hops = normalize_memory_scope_hops(self.memory_scope_hops)
        self.memory_temperature = normalize_memory_temperature(self.memory_temperature)
        self.reasoning_guard = normalize_reasoning_guard(self.reasoning_guard)
        self.reasoning_effort = effective_reasoning_effort(self.model, self.reasoning_effort)

    @property
    def is_active(self) -> bool:
        return normalize_status_value(self.status) == "Active"
