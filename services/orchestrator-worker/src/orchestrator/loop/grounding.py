"""Is an entry grounded in its operator's thesis? Pure checks, no state.

The memory scope proves an entry's market is about an entity the operator's
memory reaches. These checks ask the rest: does the memory say which WAY that
entity moves, and does the entry bet that way; is the entity a real one or a
placeholder the extractor named ("named exchange"); does the market's own text
concern it; does the evidence it cites exist.

One module so the live vetoes (``vetoes``) and the offline audit
(``.agents/ops/grounding_audit.py``) apply the same rule — an audit that judged
history by a different rule than the gate would measure nothing.
"""
from __future__ import annotations

import re
from functools import lru_cache
from typing import Any

# An INFLUENCES edge's ``proximity`` runs -1 (opposing) .. 1 (reinforcing).
# Below this magnitude it says nothing about direction.
MIN_SIGNED_PROXIMITY = 0.05

# ``stance`` verbs (app/graph/ontology.py ``Influences.stance``), as the
# fallback when proximity is absent. Matched as word prefixes.
_NEGATIVE_STANCE = (
    "block", "delay", "prevent", "push below", "pushes below", "lower", "reduce",
    "oppose", "cut", "weaken", "suppress", "decrease", "hurt", "dampen", "slow",
    "invalidat", "undermin", "drag", "depress", "curb", "stall", "halt",
)
_POSITIVE_STANCE = (
    "cause", "enable", "lift", "raise", "increase", "boost", "satisf", "support",
    "strengthen", "accelerat", "drive", "push above", "pushes above", "fuel",
    "spur", "expand", "trigger", "lead", "improv", "help",
)

# An entity the extractor named by role rather than by name: "named exchange",
# "contract's named event", "the market". Its scope is every market of that
# kind, which is no scope at all.
#
# A name is a placeholder only when EVERY word in it is either a qualifier
# ("named", "the", "contract's") or a generic noun ("exchange", "event"), and it
# has at least one of each kind or is a bare generic noun. "Named Storm Ida",
# "Market Basket" and "Given Imaging" each carry a specific word, so they are
# real entities; "named exchange" and "contract's named event" carry none.
_QUALIFIERS = frozenset(
    "the a an some any named unnamed unspecified specified generic relevant given "
    "certain particular specific another other contract's contracts' contract "
    "market's markets' market".split()
)
_GENERIC_NOUNS = frozenset(
    "market markets contract contracts event events entity entities outcome "
    "outcomes asset assets thing things target targets exchange exchanges person "
    "people company companies organization organisation country countries "
    "protocol token coin platform institution authority agency official source "
    "party actor candidate figure".split()
)
_WORD = re.compile(r"[A-Za-z0-9']+")

# Words that tie any market to any entity: they never prove a market is about one.
GENERIC_TOKENS = frozenset(
    "market markets contract contracts event events outcome outcomes named price "
    "prices question resolve resolution resolves yes before after end date".split()
)


def stance_sign(stance: Any) -> int:
    text = str(stance or "").strip().lower()
    if not text:
        return 0
    if any(text.startswith(v) or f" {v}" in f" {text}" for v in _NEGATIVE_STANCE):
        return -1
    if any(text.startswith(v) or f" {v}" in f" {text}" for v in _POSITIVE_STANCE):
        return 1
    return 0


def edge_sign(attributes: Any) -> int:
    """+1 reinforcing, -1 opposing, 0 unsigned — from proximity, else stance."""
    attrs = attributes if isinstance(attributes, dict) else {}
    raw = attrs.get("proximity")
    try:
        proximity = float(raw) if raw is not None else None
    except (TypeError, ValueError):
        proximity = None
    if proximity is not None and abs(proximity) >= MIN_SIGNED_PROXIMITY:
        return 1 if proximity > 0 else -1
    return stance_sign(attrs.get("stance"))


def path_sign(signs: list[int]) -> int:
    """The direction a chain of effects carries: the product of its links.

    A seed (no links) is +1 — the event itself. Any unsigned link makes the
    whole path unsigned: a direction cannot be inferred through it.
    """
    out = 1
    for sign in signs:
        if sign == 0:
            return 0
        out *= sign
    return out


def implied_side(sign: int, yes_means_for_node: Any) -> str:
    """The side memory implies, or "" when it implies none.

    ``yes_means_for_node`` is the entry's own reading of the market: does YES
    mean the scope entity goes ``up`` (happens, rises, strengthens) or
    ``down``. Memory supplies the sign; the entry supplies what the market's
    YES is about; the side follows.
    """
    reading = str(yes_means_for_node or "").strip().lower()
    if sign == 0 or reading not in {"up", "down"}:
        return ""
    return "YES" if (sign > 0) == (reading == "up") else "NO"


def is_placeholder_name(name: Any) -> bool:
    """A role name ("named exchange") rather than a name; real short names pass.

    Two-letter acronyms (US, EU, UN, G7) are real entities. Only an empty name
    or a single character is meaningless.
    """
    words = [w.lower() for w in _WORD.findall(str(name or ""))]
    if len("".join(words)) < 2:
        return True
    rest = [w for w in words if w not in _QUALIFIERS]
    if any(w not in _GENERIC_NOUNS for w in rest):
        return False  # a specific word: a real entity
    # Every word is a qualifier or a generic noun: a bare generic noun
    # ("Market") or qualified one ("named exchange"), or only qualifiers.
    return True


# A two-letter acronym ("US", "EU", "UN", "G7") written in capitals. The keyword
# index drops every word of two characters or fewer (so "is" and "to" never
# match), which would make an acronym-named entity unmatchable from its name.
_ACRONYM = re.compile(r"\b[A-Z][A-Z0-9]\b|\b[0-9][A-Z]\b")


def _tokens(text: Any) -> frozenset[str]:
    return _cached_tokens(str(text or ""))


@lru_cache(maxsize=8192)
def _cached_tokens(text: str) -> frozenset[str]:
    from orchestrator.loop.memory_scope import _STOP, tokens

    found = set(tokens(text.replace("-", " ")))
    # Capitals only: "us" in lowercase prose is the pronoun, "US" is a country.
    found |= {a.lower() for a in _ACRONYM.findall(text) if a.lower() not in _STOP}
    return frozenset(found)


def specific_tokens(text: Any) -> frozenset[str]:
    return _tokens(text) - GENERIC_TOKENS


def market_mentions(market_text: Any, entity_texts: list[Any]) -> bool:
    """Does the market's own text share a specific word with the entity?

    ``entity_texts`` is the entity's name and, optionally, the facts that touch
    it — "Strait of Hormuz" is about "tanker seizures" when memory says so.
    """
    market = specific_tokens(market_text)
    if not market:
        return False
    return any(market & specific_tokens(text) for text in entity_texts)


# The id formats an agent can cite in prose, defined ONCE: the live veto, the
# emitted-id validator, the citation audit and the offline audit all read these,
# so a change to an id's shape cannot make them disagree.
EVIDENCE_ID = re.compile(r"\bev-\d+\b", re.IGNORECASE)
MEMORY_ID = re.compile(r"\b[mf]-[0-9a-f]{4,}\b", re.IGNORECASE)
CITED_ID = re.compile(r"\b(?:ev-\d+|[mfn]-[0-9a-f]{4,})\b", re.IGNORECASE)


def cited_evidence_ids(rationale: Any, evidence_ids: Any = None) -> list[str]:
    out: list[str] = []
    for raw in [*(evidence_ids or []), *EVIDENCE_ID.findall(str(rationale or ""))]:
        eid = str(raw or "").strip().lower()
        if eid and eid not in out:
            out.append(eid)
    return out


# ---------------------------------------------------------------------------
# Auditing a recorded entry
# ---------------------------------------------------------------------------

GROUNDED = "grounded"
UNVERIFIABLE = "unverifiable"


def classify_entry(row: dict[str, Any]) -> list[str]:
    """Why a recorded entry is not grounded in its operator's thesis; ``[]`` if it is.

    ``row`` is one ``operator_memory.relied_on`` record (``loop.record.relied_on``):
    what the entry's memory path rested on, in words, copied at the time. Judged
    by the same rules the live gate applies, so an audit of history and a
    veto on a new entry cannot disagree about what "grounded" means.
    """
    issues: list[str] = []
    node = row.get("scope_node") or {}
    name = str(node.get("name") or "")
    if node.get("placeholder") or is_placeholder_name(name):
        issues.append("placeholder_entity")
    path = [p for p in row.get("path") or [] if isinstance(p, dict)]
    entity_texts = [name, *(str(p.get("text") or "") for p in path)]
    entity_texts += [str(r.get("text") or "") for r in row.get("rules") or [] if isinstance(r, dict)]
    if not market_mentions(row.get("market_text"), entity_texts):
        issues.append("market_not_about_entity")
    sign = row.get("path_sign")
    sign = sign if isinstance(sign, int) else path_sign([int(p.get("sign") or 0) for p in path])
    if sign != 0:
        implied = implied_side(sign, row.get("yes_means_for_node"))
        if not implied:
            issues.append("direction_unstated")
        elif implied != str(row.get("side") or "").upper():
            issues.append("wrong_side")
    evidence = [e for e in row.get("evidence") or [] if isinstance(e, dict)]
    if any(not e.get("exists") for e in evidence):
        issues.append("evidence_missing")
    if not path and (node.get("hop") or 0) >= 1:
        issues.append("path_not_recorded")
    return issues


def summarize_audit(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Counts over ``{"run_id", "issues": [...] | None}`` rows.

    ``issues is None`` means the run predates ``relied_on`` and could not be
    judged — counted apart, never as grounded.
    """
    judged = [r for r in rows if r.get("issues") is not None]
    by_issue: dict[str, int] = {}
    for r in judged:
        for issue in r["issues"]:
            by_issue[issue] = by_issue.get(issue, 0) + 1
    grounded = sum(1 for r in judged if not r["issues"])
    return {
        "entries": len(rows),
        "judged": len(judged),
        UNVERIFIABLE: len(rows) - len(judged),
        GROUNDED: grounded,
        "ungrounded": len(judged) - grounded,
        "by_issue": dict(sorted(by_issue.items(), key=lambda kv: (-kv[1], kv[0]))),
    }
