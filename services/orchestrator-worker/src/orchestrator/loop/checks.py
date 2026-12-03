"""Rollout switch for behavioural checks: off, shadow, or on — one per check.

A new veto that could refuse good entries ships in ``shadow`` first: it runs,
records what it WOULD have refused (``loop_audit.shadow_vetoes``), and refuses
nothing. Promoted to ``on`` only after its shadow record on real wakes has been
read. ``off`` disables it entirely.

Each check reads ``ORCHESTRATOR_CHECK_<NAME>``; unset (or unrecognised) means
the check's default for the agent's ``memory_temperature`` (``MODE_DEFAULTS``),
and ``shadow`` for a check that level does not name.

A check is promoted from ``shadow`` to ``on`` for a level only after its shadow
record has been read. ``low`` runs the mechanical ones (the cited evidence
exists, the entity is not a placeholder, memory is cited, external research
names a scope entity), the judgement ones the old ``closed_world`` mode ran
(the market is about its entity, the side follows memory's direction, the
market settles inside memory's horizon), every claim's support, and the 80%
memory floor.
``medium`` keeps the two that catch an invented id or entity and the 40% floor;
it may research and trade outside memory. ``high`` refuses nothing for memory:
every memory check is a record of what it saw.
"""
from __future__ import annotations

import os
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from orchestrator.loop.state import WakeState

MODES = ("off", "shadow", "on")

# The checks, by name. The audit and the doctrine refer to them by these names.
EVIDENCE_EXISTS = "evidence_exists"
PLACEHOLDER_ENTITY = "placeholder_entity"
MARKET_ABOUT_ENTITY = "market_about_entity"
INVALIDATES_AS_CONTEXT = "invalidates_as_context"
MEMORY_DIRECTION = "memory_direction"
MEMORY_CITATION = "memory_citation"
MEMORY_HORIZON = "memory_horizon"
OPERATOR_RULE_CAP = "operator_rule_cap"
BROKEN_PATH_REVIEW = "broken_path_review"
PREFILTER = "prefilter"
# External research (web, news, twitter) must name an in-scope entity.
EXTERNAL_ANCHOR = "external_anchor"
# Every claim an entry makes cites memory or evidence this wake held.
CLAIM_EVIDENCE = "claim_evidence"
# A number a claim states appears in the evidence it cites.
CLAIM_SUPPORT = "claim_support"
# At least the temperature's share of an entry's claims cite memory.
MEMORY_SHARE = "memory_share"

ALL_CHECKS = (
    EVIDENCE_EXISTS,
    PLACEHOLDER_ENTITY,
    MARKET_ABOUT_ENTITY,
    INVALIDATES_AS_CONTEXT,
    MEMORY_DIRECTION,
    MEMORY_CITATION,
    MEMORY_HORIZON,
    OPERATOR_RULE_CAP,
    BROKEN_PATH_REVIEW,
    PREFILTER,
    EXTERNAL_ANCHOR,
    CLAIM_EVIDENCE,
    CLAIM_SUPPORT,
    MEMORY_SHARE,
)

LOW = "low"
MEDIUM = "medium"
HIGH = "high"

# What each memory temperature runs when the environment does not say. A check
# a table does not name is ``shadow``.
MODE_DEFAULTS: dict[str, dict[str, str]] = {
    LOW: {
        EVIDENCE_EXISTS: "on",
        PLACEHOLDER_ENTITY: "on",
        MEMORY_CITATION: "on",
        EXTERNAL_ANCHOR: "on",
        MARKET_ABOUT_ENTITY: "on",
        MEMORY_DIRECTION: "on",
        MEMORY_HORIZON: "on",
        CLAIM_EVIDENCE: "on",
        MEMORY_SHARE: "on",
    },
    MEDIUM: {
        EVIDENCE_EXISTS: "on",
        PLACEHOLDER_ENTITY: "on",
        MEMORY_SHARE: "on",
    },
    HIGH: {},
}


def env_name(name: str) -> str:
    return f"ORCHESTRATOR_CHECK_{str(name).strip().upper()}"


def check_mode(name: str, *, default: str = "shadow", temperature: str = LOW) -> str:
    """The environment's word, else the temperature's default, else ``default``.

    At ``high`` the environment may switch a check off or to shadow but never
    on: an operator who chose high asked that memory refuse nothing.
    """
    raw = os.environ.get(env_name(name), "").strip().lower()
    if raw in MODES:
        return "shadow" if raw == "on" and temperature == HIGH else raw
    table = MODE_DEFAULTS[temperature] if temperature in MODE_DEFAULTS else MODE_DEFAULTS[LOW]
    chosen = table.get(name, default)
    return chosen if chosen in MODES else "shadow"


def memory_temperature(state: WakeState) -> str:
    """The wake's agent's memory temperature; ``low`` when it names none."""
    from contracts.agent.config import normalize_memory_temperature

    return normalize_memory_temperature(
        getattr(state.config, "memory_temperature", None)
    )


def memory_floor(state: WakeState) -> float:
    """The least share of an entry's claims that must cite memory."""
    from contracts.agent.config import memory_grounded_floor

    return memory_grounded_floor(memory_temperature(state))


def mode_for(state: WakeState, name: str) -> str:
    """``check_mode`` for the wake's own agent."""
    return check_mode(name, temperature=memory_temperature(state))


def record_shadow(state: WakeState, check: str, market: str, reason: str, detail: str = "") -> None:
    """Record a would-be veto. Keyed by (check, market, reason): the veto pass
    runs more than once per wake (before and after sizing, under the commit
    lock) and must stay repeatable, so a re-run overwrites rather than appends.
    The reason is part of the key because one check can say two different
    things about the same market or position (a missing review, and an
    adjustment it would have vetoed); neither may hide the other."""
    rows = state.audit.shadow_vetoes
    if not isinstance(rows, dict):
        return
    rows[f"{check}:{str(market or '').lower()}:{reason}"] = {
        "check": check,
        "market": str(market or ""),
        "would_veto": reason,
        "detail": str(detail or "")[:300],
    }


def clear_entry_shadow(state: WakeState) -> None:
    """Forget the shadow rows about ENTRIES, ahead of recomputing them.

    Every entry is judged afresh on each veto pass (before and after sizing,
    under the commit lock), so a row an earlier pass wrote that this pass would
    not write — a cap check against a stake that has since been re-sized — must
    not survive. Position rows (``broken_path_review``) are kept: a position
    already flushed mid-wake is skipped on later passes, and its row is the only
    record of what was said about it.
    """
    rows = state.audit.shadow_vetoes
    if not isinstance(rows, dict):
        return
    for key in [k for k, row in rows.items() if row.get("check") != BROKEN_PATH_REVIEW]:
        del rows[key]


def apply(state: WakeState, entry: Any, check: str, reason: str, detail: str = "") -> bool:
    """Act on a failed check per its mode. True when the entry is now vetoed."""
    mode = mode_for(state, check)
    if mode == "off":
        return False
    if mode == "shadow":
        # An entry is about a market; an adjustment or an exit, about a position.
        ref = getattr(entry, "market_ref", "") or getattr(entry, "position_ref", "")
        record_shadow(state, check, ref, reason, detail)
        return False
    entry.veto_reason = reason
    return True
