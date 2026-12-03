"""Orchestrator deploy form schema (backend config; ontology unchanged).

Defines deploy-panel fields, defaults, validation, and draft parsing for
Agents mode. The tool catalog lives in AgentConfig.tool_catalog and the
agent_registry tool_catalog column.
"""
from __future__ import annotations

from typing import Any

from agents.config import (
    AgentConfig,
    normalize_agent_name,
    normalize_status_value,
    normalize_trading_mode,
)
from contracts.agent.model_profiles import (
    AGENT_MODEL_IDS,
    AGENT_MODEL_LABELS,
    DEFAULT_AGENT_MODEL,
    SELECT_AGENT_MODEL_ERROR,
    model_binding_for_model,
    normalize_agent_model,
)
from contracts.agent.config import REASONING_EFFORT_DEFAULT, REASONING_EFFORTS
from agents.scoring import policy_from_user_input
from contracts.agent.config import (
    normalize_memory_temperature,
    normalize_memory_scope_hops,
    normalize_reasoning_guard,
)
from contracts.agent.scoring_policy import (
    MAX_FRACTION,
    ScoringPolicy,
)
from unified_mcp.manifest import RETIRED_TOOLS, TOOL_MANIFEST, TOOL_NAMES

SCORING_MODE_OPTIONS = (
    {
        "value": "probability_gap",
        "label": "Probability gap (P minus market)",
        "hint": "Score = your estimated probability minus the market's implied probability. Simple absolute mispricing.",
    },
    {
        "value": "gap_over_price",
        "label": "Gap over price (relative mispricing)",
        "hint": "Score = (P minus market) divided by market price. Rewards the same gap more on cheaper markets.",
    },
)

# Mirrors ontology.AiAgent field descriptions / vocabularies (display only).
AI_AGENT_ROLES = (
    "Monitoring",
    "Research",
    "Analysis",
    "Execution",
    "Risk",
    "Orchestration",
)

AI_AGENT_STATUSES = (
    "Active",
    "Paused",
    "Disabled",
    "Testing",
)

TRADING_MODE_OPTIONS = (
    {"value": "paper", "label": "Paper trade", "hint": "Simulated entries with P&L audit trail (recommended)."},
    {"value": "live", "label": "Live", "hint": "Real CLOB execution from your Conduence-custodied trading wallet."},
)

def normalize_tool_catalog(raw: Any) -> list[str]:
    """Parse + dedupe the tool catalog. ``find_markets`` is always required and
    prepended when missing. Unknown names are rejected against the MCP
    manifest in ``build_agent_config``."""
    tools = _parse_string_list(raw)
    out: list[str] = []
    seen: set[str] = set()
    for name in tools:
        if name in seen:
            continue
        seen.add(name)
        out.append(name)
    if "find_markets" not in seen:
        out.insert(0, "find_markets")
    return out


def normalize_role(value: str | None) -> str:
    raw = str(value or "").strip()
    if not raw:
        return "Orchestration"
    for role in AI_AGENT_ROLES:
        if raw.lower() == role.lower():
            return role
    return "Orchestration"


def normalize_status(value: str | None) -> str:
    return normalize_status_value(value)


def manifest_catalog() -> dict[str, Any]:
    """Catalog for deploy UI: direct Unified MCP tools (pure manifest).

    Excludes ``server_only`` tools — a human-facing listing, not the dispatch
    table.
    """
    tools = [
        {
            "name": tool["name"],
            "capability": tool["capability"],
            "description": tool["description"],
        }
        for tool in TOOL_MANIFEST
        if not tool.get("server_only")
    ]
    tools.sort(key=lambda t: (t["capability"], t["name"]))
    return {"tools": tools}


def _tool_options() -> list[dict[str, Any]]:
    return [
        {
            "value": tool["name"],
            "label": tool["name"],
            "capability": tool["capability"],
            "hint": tool["description"],
        }
        for tool in sorted(
            (t for t in TOOL_MANIFEST if not t.get("server_only")),
            key=lambda t: (t["capability"], t["name"]),
        )
    ]


def _all_tool_names() -> list[str]:
    return sorted(
        str(tool["name"])
        for tool in TOOL_MANIFEST
        if not tool.get("server_only")
    )


# New agents receive every tool they can call. Server-only manifest entries
# remain control-plane implementation details and never enter an agent config.
DEFAULT_TOOL_CATALOG: tuple[str, ...] = tuple(_all_tool_names())


def deploy_form_schema() -> dict[str, Any]:
    """Client-facing field list for the agent deploy panel."""
    return {
        "entity_type": "AiAgent",
        "catalog": manifest_catalog(),
        "fields": [
            {
                "key": "name",
                "label": "Name",
                "type": "text",
                "required": True,
                "max_length": 48,
                "placeholder": "e.g. Bob",
            },
            {
                "key": "role",
                "label": "Role",
                "type": "select",
                "required": True,
                "default": "Orchestration",
                "options": [{"value": r, "label": r} for r in AI_AGENT_ROLES],
            },
            {
                "key": "user_prompt",
                "label": "User prompt",
                "type": "textarea",
                "rows": 4,
                "required": True,
                "placeholder": "User prompt / instructions for this orchestrator",
                "hint": "Full runtime user_prompt — the sole instruction text for this agent.",
            },
            {
                "key": "threshold",
                # Labelled inactive for the same reason min_score /
                # min_confidence / min_conviction are, below: it gates nothing.
                # ``AgentConfig.effective_threshold()`` has no callers anywhere
                # — the value is stored, round-tripped and displayed, and never
                # compared against anything. The old hint ("Minimum confidence /
                # price-move gate for wake decisions") described a gate that has
                # not existed since the deterministic scorer was removed, which
                # is worse than saying nothing: an operator reading it believes
                # they have a selectivity control they do not have.
                #
                # Deliberately relabelled rather than wired up. A confidence
                # floor would not have prevented any of the churn it looks like
                # it should — the stated confidences on the closed-in-minutes
                # positions were 0.90, 0.94, 0.65 and 0.90. The number is not a
                # stable property of the agent's belief; the same position went
                # from 0.94 to an implied 0.23 in ten minutes. Gating on it
                # would add a knob that filters almost nothing while reading as
                # though it filters a lot.
                "label": "Confidence threshold (inactive)",
                "type": "number",
                "min": 0,
                "max": 1,
                "step": 0.01,
                "placeholder": "0.55",
                "default": 0.55,
                "hint": (
                    "Stored on the agent but not enforced — no code reads it. "
                    "Entry selectivity comes from sizing: an edge narrower than "
                    "your stated uncertainty sizes to zero."
                ),
            },
            {
                "key": "scoring_policy",
                "label": "Scoring policy",
                "type": "scoring_policy",
                "hint": (
                    "How every candidate market this agent finds gets scored. "
                    "The best-scoring market that clears your thresholds is "
                    "entered; if none clear them, the event is skipped."
                ),
                "default": ScoringPolicy().to_dict(),
                "fields": {
                    "starting_capital_usd": {
                        "label": "Starting capital (USD)",
                        "required": True,
                        "type": "number",
                        "step": 1,
                        "default": 10000,
                        "hint": (
                            "Paper capital this agent starts with — any amount above "
                            "zero, no upper cap. It sizes against "
                            "this amount, less any net realized loss (profit never "
                            "raises it), and every stake is also capped at whatever "
                            "cash is not already in a position."
                        ),
                    },
                    # The four knobs below are stored and returned but nothing in
                    # the loop reads them: the rewrite removed the numeric
                    # pre-screen they gated in favour of the agent's own
                    # judgement plus purely factual vetoes. Their hints used to
                    # claim they filtered candidates, which was untrue and read
                    # as an explanation for entries they had no part in. Kept
                    # rather than deleted so existing agent configs keep
                    # round-tripping; say plainly that they are inert.
                    "mode": {
                        "label": "Formula (inactive)",
                        "required": True,
                        "type": "select",
                        "options": [dict(opt) for opt in SCORING_MODE_OPTIONS],
                        "default": "probability_gap",
                        "hint": "Not currently read. The agent states its own probability and edge.",
                    },
                    "min_score": {
                        "label": "Minimum score to qualify (inactive)",
                        "required": True,
                        "type": "number",
                        "min": 0,
                        "max": 1,
                        "step": 0.01,
                        "default": 0.05,
                        "hint": (
                            "Not currently read. Entries are not pre-screened on edge; "
                            "sizing decides, and an edge inside the agent's own "
                            "uncertainty sizes to zero on its own."
                        ),
                    },
                    "min_confidence": {
                        "label": "Minimum evidence confidence (inactive)",
                        "required": True,
                        "type": "number",
                        "min": 0,
                        "max": 1,
                        "step": 0.01,
                        "default": 0.55,
                        "hint": (
                            "Not currently read. Confidence is used per entry, to set "
                            "the uncertainty band sizing bets against."
                        ),
                    },
                    "min_conviction": {
                        "label": "Minimum conviction (inactive)",
                        "required": True,
                        "type": "number",
                        "min": 0,
                        "max": 1,
                        "step": 0.01,
                        "default": 0.03,
                        "hint": "Not currently read.",
                    },
                    "kelly_fraction": {
                        "label": "Kelly fraction",
                        "required": True,
                        "type": "number",
                        "min": 0,
                        "max": 1,
                        "step": 0.01,
                        "default": 0.25,
                        "hint": "Fraction of full Kelly stake to size positions with.",
                    },
                    "max_stake_fraction": {
                        "label": "Max stake (% of bankroll)",
                        "required": True,
                        "type": "number",
                        "min": 0,
                        "max": 1,
                        "step": 0.01,
                        "default": MAX_FRACTION,
                        "hint": (
                            "Hard cap on bankroll fraction per position, after Kelly "
                            "sizing. This, not Kelly, is what bounds single-trade risk."
                        ),
                    },
                },
            },
            {
                "key": "tool_catalog",
                "label": "MCP tools",
                "type": "multiselect",
                "options": _tool_options(),
                "default": list(DEFAULT_TOOL_CATALOG),
                "size": 12,
                "hint": "Unified MCP tools this orchestrator may use. Defaults cover markets, news, and wallet lookup.",
            },
            {
                "key": "enabled_triggers",
                "label": "Triggers",
                "type": "multiselect",
                "options": [],
                "default": [],
                "size": 6,
                "hint": "Triggers you saved in Agents mode. Create triggers first if this list is empty.",
            },
            {
                "key": "graphs",
                "label": "Knowledge graphs",
                "type": "multiselect",
                "required": True,
                "options": [],
                "default": [],
                "hint": "Select one or more graphs. Order is priority (first = 1 = highest).",
            },
            {
                "key": "user_graph_priority",
                "label": "User graph priority",
                "type": "number",
                "required": False,
                "default": None,
                "hint": "Optional: where your personal user graph ranks (1 = highest). Leave empty to skip.",
            },
            {
                "key": "memory_scope_hops",
                "label": "Memory reach",
                "type": "select",
                "required": False,
                "default": 3,
                "options": [
                    {"value": 1, "label": "1 hop — what the event directly affects"},
                    {"value": 2, "label": "2 hops — and what that affects"},
                    {"value": 3, "label": "3 hops — third-order effects"},
                ],
                "hint": "How far along your memory's cause→effect links this agent may research and trade.",
            },
            {
                "key": "memory_temperature",
                "label": "Memory temperature",
                "type": "select",
                "required": False,
                "default": "low",
                "options": [
                    {"value": "low", "label": "Low: stay in memory; 80% of a trade's claims cite it"},
                    {"value": "medium", "label": "Medium: may go outside memory; 40% of claims cite it"},
                    {"value": "high", "label": "High: reason freely; trades are flagged in or out of memory"},
                ],
                "hint": "How far this agent may reason and trade beyond your memory. Low skips events your memory does not cover.",
            },
            {
                "key": "reasoning_guard",
                "label": "Reasoning guardrail",
                "type": "select",
                "required": False,
                "default": "off",
                "options": [
                    {"value": "off", "label": "Off"},
                    {"value": "on", "label": "On: steer reasoning back inside your memory as it streams"},
                ],
                "hint": "Watches the agent's reasoning while it is written and steers it back when it leaves your memory. A cheap DeepSeek V4.1 Flash judge reads it; adds a small cost per wake.",
            },
            {
                "key": "status",
                "label": "Status",
                "type": "select",
                "required": True,
                "default": "Active",
                "options": [
                    {"value": s, "label": s}
                    for s in AI_AGENT_STATUSES
                    if s in ("Active", "Paused")
                ],
            },
            {
                "key": "trading_mode",
                "label": "Trading mode",
                "type": "select",
                "required": True,
                "default": "paper",
                "options": [
                    {"value": opt["value"], "label": opt["label"]} for opt in TRADING_MODE_OPTIONS
                ],
                "hint": "Paper = simulated positions and P&L. Live = real CLOB orders from your Conduence-custodied trading wallet.",
            },
            {
                "key": "model",
                "label": "Model",
                "type": "select",
                "required": True,
                "default": DEFAULT_AGENT_MODEL,
                "options": [
                    {
                        "value": model,
                        "label": AGENT_MODEL_LABELS[model],
                        "hint": "Used for load context, reasoning, and decision.",
                    }
                    for model in AGENT_MODEL_IDS
                ],
                "hint": "Choose one deployment for this agent's entire trading loop.",
            },
            {
                "key": "reasoning_effort",
                "label": "Reasoning effort",
                "type": "select",
                "required": False,
                "default": REASONING_EFFORT_DEFAULT,
                "options": [
                    {"value": level, "label": level.capitalize()} for level in REASONING_EFFORTS
                ],
                # Levels each model offers, and the thinking tokens each may
                # spend per Reasoning or Decision call. "default" is always offered.
                "think_budgets": {
                    model: dict(model_binding_for_model(model).think_budgets)  # type: ignore[union-attr]
                    for model in AGENT_MODEL_IDS
                },
                # False: the model ignores the cap; its budget is a measured size.
                "think_cap_enforced": {
                    model: model_binding_for_model(model).think_cap_enforced  # type: ignore[union-attr]
                    for model in AGENT_MODEL_IDS
                },
                "hint": "How hard Reasoning and Decision think. Higher levels may spend more thinking tokens per call, so wakes run longer and cost more.",
            },
        ],
    }


def _parse_threshold(raw: Any) -> float | None:
    if raw is None or raw == "":
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    if value < 0 or value > 1:
        return None
    return value


def _parse_string_list(raw: Any) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return []
        return [part.strip() for part in text.split(",") if part.strip()]
    if isinstance(raw, (list, tuple, set)):
        out: list[str] = []
        seen: set[str] = set()
        for item in raw:
            value = str(item or "").strip()
            if not value or value in seen:
                continue
            seen.add(value)
            out.append(value)
        return out
    return []


def validate_agent_config_complete(config: AgentConfig) -> list[str]:
    """Return list of missing/invalid field names.

    Says nothing about the trading wallet. One wallet is provisioned per user
    (``POST /api/user/wallet``) and the control plane is the only thing that
    signs with it, so wallet readiness is a property of the owner, not of any
    agent config. ``lifecycle`` and ``deploy`` check it where a live switch
    actually needs it.
    """
    issues: list[str] = []
    if not str(config.name or "").strip():
        issues.append("name")
    if not str(config.user_prompt or "").strip():
        issues.append("user_prompt")

    tools = [str(t).strip() for t in (config.tool_catalog or []) if str(t).strip()]
    if not tools or "find_markets" not in tools:
        issues.append("tool_catalog")

    if not config.graphs:
        issues.append("graphs")

    if model_binding_for_model(config.model) is None:
        issues.append("model")

    try:
        policy_error = config.scoring_policy.validate()
    except Exception:  # noqa: BLE001
        policy_error = "invalid"
    if policy_error:
        issues.append("scoring_policy")

    return issues


def build_agent_config(user_id: str, payload: dict[str, Any]) -> tuple[AgentConfig | None, str | None]:
    """Validate deploy form payload and build an ``AgentConfig``."""
    name = normalize_agent_name(str(payload.get("name") or ""))
    if not name:
        return None, "Agent name is required."

    user_prompt = str(payload.get("user_prompt") or "").strip()
    if not user_prompt:
        return None, "User prompt is required."

    threshold = _parse_threshold(payload.get("threshold"))
    if payload.get("threshold") not in (None, "") and threshold is None:
        return None, "Threshold must be a number between 0 and 1."

    tool_catalog = (
        list(DEFAULT_TOOL_CATALOG)
        if "tool_catalog" not in payload or payload.get("tool_catalog") is None
        else normalize_tool_catalog(payload.get("tool_catalog"))
    )
    enabled_triggers = _parse_string_list(payload.get("enabled_triggers"))

    from agents.config import GraphBinding, normalize_graph_bindings
    from graph.store import get_user_graph

    graphs = normalize_graph_bindings(payload.get("graphs"))
    if not graphs:
        # Compat: single graph_id
        legacy_gid = str(payload.get("graph_id") or "").strip()
        if legacy_gid:
            graphs = [GraphBinding(graph_id=legacy_gid, priority=1)]
    if not graphs:
        return None, "Select or create at least one knowledge graph before creating an agent."

    for binding in graphs:
        if get_user_graph(user_id, binding.graph_id) is None:
            return None, f"Graph '{binding.graph_id}' was not found."

    ugp_raw = payload.get("user_graph_priority")
    user_graph_priority: int | None
    if ugp_raw in (None, "", False):
        user_graph_priority = None
    else:
        try:
            user_graph_priority = int(ugp_raw)
        except (TypeError, ValueError):
            return None, "user_graph_priority must be an integer (1 = highest)."

    tool_catalog = [t for t in tool_catalog if t not in RETIRED_TOOLS]
    if "find_markets" not in tool_catalog:
        tool_catalog = ["find_markets", *tool_catalog]

    if not tool_catalog:
        return None, "Select at least one Unified MCP tool for this orchestrator."

    unknown_tools = [t for t in tool_catalog if t not in TOOL_NAMES]
    if unknown_tools:
        return None, f"Unknown MCP tool(s): {', '.join(unknown_tools)}."

    model = normalize_agent_model(payload.get("model"))
    if not model:
        return None, SELECT_AGENT_MODEL_ERROR
    model_binding = model_binding_for_model(model)
    assert model_binding is not None

    primary = min(graphs, key=lambda g: (g.priority, g.graph_id))
    scoring_policy, policy_error = policy_from_user_input(payload.get("scoring_policy"))
    if policy_error:
        return None, policy_error
    assert scoring_policy is not None

    # Per-agent concurrency: clamped into 1..MAX_AGENT_MAX_SLOTS by
    # normalize_max_slots, so a user-supplied value can never be a deploy error
    # — only an out-of-range number becomes the clamped one.
    from agents.config import normalize_max_slots

    config = AgentConfig(
        user_id=user_id,
        name=name,
        user_prompt=user_prompt,
        role=normalize_role(payload.get("role")),
        threshold=threshold,
        status=normalize_status(payload.get("status")),
        trading_mode=normalize_trading_mode(payload.get("trading_mode")),
        scoring_policy=scoring_policy,
        tool_catalog=tool_catalog,
        enabled_triggers=enabled_triggers,
        graphs=graphs,
        graph_id=primary.graph_id,
        user_graph_priority=user_graph_priority,
        memory_scope_hops=normalize_memory_scope_hops(payload.get("memory_scope_hops")),
        memory_temperature=normalize_memory_temperature(payload.get("memory_temperature")),
        reasoning_guard=normalize_reasoning_guard(payload.get("reasoning_guard")),
        reasoning_effort=str(payload.get("reasoning_effort") or ""),
        llm_provider=model_binding.provider,
        model=model_binding.model,
        max_slots=normalize_max_slots(payload.get("max_slots")),
    )
    config.refresh_derived_fields()
    issues = validate_agent_config_complete(config)
    if issues:
        return None, f"Incomplete agent config: {', '.join(issues)}"
    return config, None
