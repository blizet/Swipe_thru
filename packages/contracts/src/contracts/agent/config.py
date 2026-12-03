"""Agent configuration normalizers both sides apply.

The control plane stores an agent (``agents.config.AgentConfig``, its registry
model); the sandbox runs one wake from the snapshot it is handed
(``orchestrator.agent.config.WakeConfig``). Every value that crosses between
them is normalized here, once, so the two can never read the same stored value
differently.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

TRADING_MODES = ("paper", "live")


def normalize_trading_mode(value: str | None) -> str:
    raw = str(value or "").strip().lower()
    if raw in {"live", "real", "production"}:
        return "live"
    return "paper"


def normalize_status_value(value: str | None) -> str:
    raw = str(value or "").strip()
    if not raw:
        return "Active"
    for status in ("Active", "Paused", "Disabled", "Testing"):
        if raw.lower() == status.lower():
            return status
    return "Active"


MEMORY_SCOPE_HOPS_DEFAULT = 3
MEMORY_SCOPE_HOPS_MAX = 3


def normalize_memory_scope_hops(value: Any) -> int:
    """How many cause→effect hops past an event's seeds the agent may trade, 1..3.

    1 is the entities the event touches and what they directly move; 3 reaches
    third-order effects. Default 3. Out of range or unreadable falls to the
    default, never to "unlimited".
    """
    if value in (None, "", False):
        return MEMORY_SCOPE_HOPS_DEFAULT
    try:
        hops = int(value)
    except (TypeError, ValueError):
        return MEMORY_SCOPE_HOPS_DEFAULT
    if hops < 1:
        return MEMORY_SCOPE_HOPS_DEFAULT
    return min(MEMORY_SCOPE_HOPS_MAX, hops)


# How far an agent's wakes may reason and trade outside its operator's memory.
# It replaced the older knowledge_mode (bounded | closed_world); both of those
# agents are "low", because a missing value is "low".
#   low     the default. An event nothing in memory is about is skipped before
#           research; research and entries stay inside the memory scope; and at
#           least 80% of an entry's claims must cite memory.
#   medium  an event outside memory is still researched, and an entry may sit
#           outside the scope, but at least 40% of its claims must cite memory.
#   high    memory never refuses a wake or a trade. Each entry is flagged as
#           inside or outside memory, with the share of its claims that cite it.
# The memory-free checks (prices, exits, exposure, sizing) refuse at every level.
MEMORY_TEMPERATURES = ("low", "medium", "high")
MEMORY_TEMPERATURE_DEFAULT = "low"
# The least share of an entry's claims that must cite memory, per temperature.
MEMORY_GROUNDED_FLOOR = {"low": 0.8, "medium": 0.4, "high": 0.0}


def normalize_memory_temperature(value: Any) -> str:
    """A known temperature, else ``"low"``: never a looser level than asked."""
    level = str(value or "").strip().lower()
    return level if level in MEMORY_TEMPERATURES else MEMORY_TEMPERATURE_DEFAULT


def memory_grounded_floor(value: Any) -> float:
    return MEMORY_GROUNDED_FLOOR[normalize_memory_temperature(value)]


# Whether an agent's reasoning is watched while it streams and steered back
# inside the memory boundary (orchestrator.loop.guard). Off unless the operator
# opts in: it spends a few cheap judge calls per wake.
REASONING_GUARDS = ("off", "on")
REASONING_GUARD_DEFAULT = "off"


def normalize_reasoning_guard(value: Any) -> str:
    """``"on"`` only for an explicit yes; anything else, or nothing, is ``"off"``."""
    raw = str(value if value is not None else "").strip().lower()
    return "on" if raw in {"on", "true", "1", "yes", "enabled"} else REASONING_GUARD_DEFAULT


# How hard an agent's Reasoning and Decision calls think.
#   default  the model's tuned per-stage efforts and caps (model_profiles.py)
#   low / medium / high  that effort for Reasoning and Decision, with the thinking
#            budget measured for the model at that level. Load Context keeps its
#            tuned effort. A level the model does not offer runs as default
#            (model_profiles.effective_reasoning_effort).
REASONING_EFFORTS = ("default", "low", "medium", "high")
REASONING_EFFORT_DEFAULT = "default"


def normalize_reasoning_effort(value: Any) -> str:
    raw = str(value if value is not None else "").strip().lower()
    return raw if raw in REASONING_EFFORTS else REASONING_EFFORT_DEFAULT


def string_list(raw: Any) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return []
        if text.startswith("["):
            try:
                import json

                parsed = json.loads(text)
                if isinstance(parsed, list):
                    return string_list(parsed)
            except Exception:  # noqa: BLE001
                pass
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


@dataclass
class GraphBinding:
    """One agent/library graph bound to an agent with conflict priority (1=highest)."""

    graph_id: str
    priority: int = 1
    zep_user_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "graph_id": self.graph_id,
            "priority": int(self.priority),
            "zep_user_id": self.zep_user_id,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "GraphBinding":
        try:
            priority = int(raw.get("priority") or 1)
        except (TypeError, ValueError):
            priority = 1
        if priority < 1:
            priority = 1
        return cls(
            graph_id=str(raw.get("graph_id") or "").strip(),
            priority=priority,
            zep_user_id=str(raw.get("zep_user_id") or "").strip(),
        )


def normalize_graph_bindings(
    raw: Any,
    *,
    legacy_graph_id: str = "",
    legacy_zep_user_id: str = "",
) -> list[GraphBinding]:
    """Parse graphs[] with compat for single graph_id."""
    out: list[GraphBinding] = []
    seen: set[str] = set()
    if isinstance(raw, list):
        for index, item in enumerate(raw):
            # The deploy schema advertises ``graphs`` as a multiselect, which
            # reads as "send the selected values" — so a list of graph ids is
            # the shape callers naturally send. Dropping strings here failed
            # the create with "select or create at least one knowledge graph",
            # naming the field they had just supplied.
            if isinstance(item, str):
                gid = item.strip()
                if not gid:
                    continue
                item = {"graph_id": gid, "priority": index + 1}
            if not isinstance(item, dict):
                continue
            binding = GraphBinding.from_dict(item)
            if not binding.graph_id or binding.graph_id in seen:
                continue
            seen.add(binding.graph_id)
            out.append(binding)
    if not out:
        gid = str(legacy_graph_id or "").strip()
        if gid:
            out.append(
                GraphBinding(
                    graph_id=gid,
                    priority=1,
                    zep_user_id=str(legacy_zep_user_id or "").strip(),
                )
            )
    out.sort(key=lambda g: (g.priority, g.graph_id))
    return out
