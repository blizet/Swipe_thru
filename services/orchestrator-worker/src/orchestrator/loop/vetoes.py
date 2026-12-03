"""Factual vetoes — the only thing that can override the agent's decision.

These check facts, not judgement. Each one answers a question with a verifiable
answer: did any tool return this market? is it closed? does it have a price?
is anything offered on the side being bought? do we already hold it? does the
agent's own sizing formula, applied to the agent's own numbers, produce a
workable dollar amount? An entry that fails one of them could not be acted on
even in principle.

Deliberately absent: anything that second-guesses the agent's analysis. No edge
floor, no confidence floor, no conviction floor, no "your probability is too
close to the market's", no grounded-evidence ratio. Those gates are what turned
the previous orchestrator into a machine that abstained on all 462 historical
events. If the agent's judgement is wrong, that is a prompt problem or a model
problem — not something to paper over with a threshold.

``no_sizeable_edge`` is not a reintroduction of an edge floor: it does not judge
whether the agent's edge is "big enough" to be worth trading — that stays the
agent's call. It only catches the mechanical case where the agent's own Kelly
sizing, given the agent's own probabilities and confidence, computes a stake
that rounds to nothing — a $0 position is not a position, and silently
substituting a flat placeholder for it (as the paper-position builder does when
handed a missing stake) would misrepresent what was decided.

The ``exit_*`` vetoes apply the same doctrine to a close: is it a position this
agent holds, is it still open, was it named twice, is there a price to close at.
Also deliberately absent there: no minimum holding period, no P&L floor, no "the
thesis has not changed enough". The asymmetry is worth naming — a bad entry costs
the whole stake, a bad exit costs only the edge that was left — so the case for
gating exits is weaker still than for entries, and there are no entry gates.

``insufficient_capital`` is the same kind of fact from the other direction: the
agent has the conviction but not the cash, because its capital is already in
other positions. Free cash is a number, not an opinion. It is checked *before*
``no_sizeable_edge`` deliberately — otherwise a broke agent would be told its
edge was too thin, which is a false statement about its analysis and exactly the
sort of thing this module exists to avoid saying.

The memory-scope vetoes (``memory_scope_veto``) are the one place a check here
follows the operator rather than the market: for an agent with memory bound to
it, an entry must be about an entity inside the scope walked forward from the
event's seeds, by a path of facts that exist. That is a fact about the entry —
which memory entity, which edges — not a grade of the analysis: within scope,
whether, which side and how much stay the agent's.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from typing import Any

from orchestrator.loop import checks
from orchestrator.loop.grounding import EVIDENCE_ID, MEMORY_ID
from orchestrator.loop.state import WakeState, target_from_estimate

logger = logging.getLogger(__name__)

VETO_UNKNOWN_MARKET = "unknown_market"
VETO_NO_MARKET_DATA = "no_market_data"
VETO_OPEN_POSITION = "open_position_exists"
VETO_MARKET_CLOSED = "market_closed"
VETO_NO_SIZEABLE_EDGE = "no_sizeable_edge"
# The market moved away from the price the agent reasoned against. On the
# paper path that number is persisted verbatim as ``entry_price``, so a
# stale one is not a rounding error — it is the wrong trade at the wrong
# level, recorded as if it had been the right one.
VETO_STALE_PRICE = "stale_price"
VETO_INSUFFICIENT_CAPITAL = "insufficient_capital"
# Concentration: the same doctrine as insufficient_capital, checked against
# one trigger's own cumulative stake rather than the whole bankroll. A fact,
# not a judgement — see ScoringPolicy.max_cluster_exposure_fraction, which
# defaults to 1.0 (never fires) until a trader tightens it.
VETO_CLUSTER_EXPOSURE = "cluster_exposure_exceeded"
# The whole book is already committed up to ScoringPolicy.max_total_exposure_fraction
# of equity. A fact about the portfolio, like insufficient_capital: the model must
# not be told its analysis was thin when the room simply is not there.
VETO_TOTAL_EXPOSURE = "total_exposure_cap_reached"

# Exits get the same treatment: facts only, on the other side of the trade.
VETO_EXIT_NOT_HELD = "exit_position_not_held"
VETO_EXIT_ID_MISMATCH = "exit_id_mismatch"
VETO_EXIT_ALREADY_CLOSED = "exit_already_closed"
VETO_EXIT_DUPLICATE = "exit_duplicate"
VETO_EXIT_NO_PRICE = "exit_no_price"

# A revision to a held position's exit_conditions: same held/open/duplicate
# facts as an exit, plus one revision-specific fact — does the proposed
# threshold survive the same wrong-side sanity check an entry-time proposal
# would have to (see bound_exit_conditions)?
VETO_ADJUST_NOT_HELD = "adjust_position_not_held"
VETO_ADJUST_ID_MISMATCH = "adjust_id_mismatch"
VETO_ADJUST_ALREADY_CLOSED = "adjust_already_closed"
VETO_ADJUST_DUPLICATE = "adjust_duplicate"
VETO_ADJUST_OUT_OF_BOUNDS = "adjust_out_of_bounds"

# The sandbox's dual-queue split (see docs/ORCHESTRATOR.md, "Reserved book
# reanalysis slot") gives entries and book-review to two different workers on
# the same event. These are the backstop, not the schema: on providers where
# response_format is only a best-effort nudge (e.g. Anthropic), a model can
# still emit the field its role's schema omitted, and these are what catch it.
VETO_ENTRY_WRONG_ROLE = "entry_wrong_wake_role"
VETO_EXIT_WRONG_ROLE = "exit_wrong_wake_role"
VETO_ADJUST_WRONG_ROLE = "adjust_wrong_wake_role"

# Every entry carries its own take_profit and stop_loss. Live places the
# take-profit as a resting SELL and enforces the stop on the book worker, so an
# entry without both has no exit at all but the agent's own later judgement.
VETO_MISSING_EXIT_LEVELS = "missing_exit_levels"
# The take-profit is the entry's estimate on the cent grid. An edge under a cent
# can leave it at or below the price paid, where it would take no profit.
VETO_NO_TARGET_ROOM = "no_target_room"

# A card marked ``tradeable=False`` is vetoed with the card's own
# ``not_tradeable_reason``.
VETO_NO_QUOTE = "no_quote"  # neither side has an ask
VETO_NO_BOOK = "no_book"  # the book itself is empty
VETO_BUYS_DISABLED = "buys_disabled"  # the market is not accepting buys
# The card says not tradeable and gives a reason this list does not know,
# or none at all.
VETO_MARKET_NOT_TRADABLE = "market_not_tradable"
# Nothing is offered on the side being bought: no ask, so no price a real
# order could fill at. Sizing and paper booking both use the ask, and the mid
# is never put in its place.
VETO_NO_OFFER = "no_offer"

# Memory scope (``loop.memory_scope``), for an agent with memory bound to it.
# Facts about the entry, not about its analysis: is the market about an entity
# inside the scope walked from this event's seeds; do the cited fact ids walk
# from a seed to it; was there a scope at all. The audit that prompted these
# found 10 of 10 entries outside an agent's memory, each passed by a gate the
# model answered for itself.
VETO_OUT_OF_MEMORY_SCOPE = "out_of_memory_scope"
VETO_MEMORY_PATH_INVALID = "memory_path_invalid"
VETO_MEMORY_UNAVAILABLE = "memory_unavailable"

# Grounding in the operator's thesis (``loop.grounding``), each behind its own
# rollout switch (``loop.checks``): shadow records, on refuses.
# The ev- ids the rationale cites do not exist, or the call never saw them.
VETO_MEMORY_EVIDENCE_INVALID = "memory_evidence_invalid"
# The scope entity is a placeholder the extractor named by role ("named exchange").
VETO_MEMORY_ENTITY_PLACEHOLDER = "memory_entity_placeholder"
# The market's own wording shares nothing specific with the scope entity.
VETO_MARKET_NOT_ABOUT_ENTITY = "market_not_about_entity"
# Memory says the entity moves one way; the entry bets the other.
VETO_AGAINST_MEMORY_DIRECTION = "against_memory_direction"
# Memory gives a direction, and the entry did not say what its market's YES means.
VETO_MEMORY_DIRECTION_UNSTATED = "memory_direction_unstated"
# The rationale cites no teaching or fact the entry's path actually rests on.
VETO_MEMORY_CITATION_MISSING = "memory_citation_missing"
# The market settles after the horizon memory gives the link.
VETO_BEYOND_MEMORY_HORIZON = "beyond_memory_horizon"
# A claim the entry makes cites no memory or evidence this wake held, or the
# entry states no claims at all (``MarketEntry.claims``).
VETO_CLAIM_UNSUPPORTED = "claim_unsupported"
# A number a claim states appears in none of the evidence it cites.
VETO_CLAIM_NUMBER_UNSUPPORTED = "claim_number_unsupported"
# Fewer of an entry's claims cite memory than its agent's memory temperature
# requires (80% at low, 40% at medium, none at high).
VETO_BELOW_MEMORY_FLOOR = "below_memory_floor"
# An adjustment that clears the exit levels or raises conviction on a held
# position whose memory path broke: the operator's belief it rested on is gone.
VETO_ADJUST_ON_BROKEN_PATH = "adjust_on_broken_path"
# Recorded (never a veto): a review that says "exit" with no matching exits row,
# so nothing would close. There is no automatic sell: it is asked again.
HELD_EXIT_WITHOUT_EXIT_ROW = "held_exit_without_exit_row"
# Recorded (never a veto): a broken-path position the book wake neither exited
# nor reviewed. It is asked again, in the prompt, on the next wake.
HELD_REVIEW_MISSING = "held_review_missing"

# The side's ask at commit is above the entry's own ``max_entry_price``
# (held-side terms): the limit the order would carry cannot fill. Paper used to
# drop such an entry inside the intent builder with no reason recorded, so the
# run said "entered" and no position existed.
VETO_ABOVE_MAX_ENTRY_PRICE = "above_max_entry_price"
# A live entry with no ``max_entry_price``. The control plane refuses to place
# an order without a limit, and used to reject the WHOLE intent for it —
# every other entry in the wake with it.
VETO_MISSING_MAX_ENTRY_PRICE = "missing_max_entry_price"

# The smallest order the venue accepts is the market's own stated minimum order
# size and fee (``entry.venue_minimum_stake_usd``), not a constant. A stake under
# it can never fill; a market that does not state it cannot be sized at all.
VETO_BELOW_VENUE_MINIMUM = "below_venue_minimum"
VETO_NO_VENUE_MINIMUM = "no_venue_minimum"

ALL_VETOES = (
    VETO_BELOW_VENUE_MINIMUM,
    VETO_NO_VENUE_MINIMUM,
    VETO_UNKNOWN_MARKET,
    VETO_NO_MARKET_DATA,
    VETO_OPEN_POSITION,
    VETO_MARKET_CLOSED,
    VETO_INSUFFICIENT_CAPITAL,
    VETO_NO_SIZEABLE_EDGE,
    VETO_CLUSTER_EXPOSURE,
    VETO_TOTAL_EXPOSURE,
    VETO_EXIT_NOT_HELD,
    VETO_EXIT_ID_MISMATCH,
    VETO_EXIT_ALREADY_CLOSED,
    VETO_EXIT_DUPLICATE,
    VETO_EXIT_NO_PRICE,
    VETO_ADJUST_NOT_HELD,
    VETO_ADJUST_ID_MISMATCH,
    VETO_ADJUST_ALREADY_CLOSED,
    VETO_ADJUST_DUPLICATE,
    VETO_ADJUST_OUT_OF_BOUNDS,
    VETO_ENTRY_WRONG_ROLE,
    VETO_EXIT_WRONG_ROLE,
    VETO_ADJUST_WRONG_ROLE,
    VETO_MISSING_EXIT_LEVELS,
    VETO_NO_TARGET_ROOM,
    VETO_STALE_PRICE,
    VETO_OUT_OF_MEMORY_SCOPE,
    VETO_MEMORY_PATH_INVALID,
    VETO_MEMORY_UNAVAILABLE,
    VETO_NO_QUOTE,
    VETO_NO_BOOK,
    VETO_BUYS_DISABLED,
    VETO_MARKET_NOT_TRADABLE,
    VETO_NO_OFFER,
    VETO_ABOVE_MAX_ENTRY_PRICE,
    VETO_MISSING_MAX_ENTRY_PRICE,
    VETO_MEMORY_EVIDENCE_INVALID,
    VETO_MEMORY_ENTITY_PLACEHOLDER,
    VETO_MARKET_NOT_ABOUT_ENTITY,
    VETO_AGAINST_MEMORY_DIRECTION,
    VETO_MEMORY_DIRECTION_UNSTATED,
    VETO_MEMORY_CITATION_MISSING,
    VETO_BEYOND_MEMORY_HORIZON,
    VETO_CLAIM_UNSUPPORTED,
    VETO_CLAIM_NUMBER_UNSUPPORTED,
    VETO_BELOW_MEMORY_FLOOR,
    VETO_ADJUST_ON_BROKEN_PATH,
)

# A card's ``not_tradeable_reason`` -> the veto that names it.
_NOT_TRADEABLE_VETOES = {
    "no_quote": VETO_NO_QUOTE,
    "no_offer": VETO_NO_OFFER,
    "no_book": VETO_NO_BOOK,
    "buys_disabled": VETO_BUYS_DISABLED,
    "market_closed": VETO_MARKET_CLOSED,
    "market_not_tradable": VETO_MARKET_NOT_TRADABLE,
}


def _market_text(market: Any, entry: Any) -> str:
    """The market's own words as written: the question, slugs and description."""
    return " ".join(
        str(part or "")
        for part in (
            getattr(entry, "question", ""),
            getattr(entry, "slug", ""),
            *(
                (market or {}).get(key)
                for key in ("question", "title", "slug", "market_slug", "event_slug", "description", "event_title")
            ),
        )
    )


def _market_names(market: Any, entry: Any) -> set[str]:
    from orchestrator.loop.memory_scope import tokens

    return set(tokens(_market_text(market, entry).replace("-", " ")))


def memory_scope_veto(state: WakeState, entry: Any, market: Any, refs: set[str]) -> str:
    """Why an entry is refused for falling outside the memory scope, or ``""``.

    Only a ``low`` temperature refuses. Above it, an entry outside the scope is
    allowed: ``memory_grounding`` flags it as outside memory, with the reason,
    and its claims must still meet the temperature's floor.

    Pure and repeatable: ``apply_factual_vetoes`` runs again under the commit
    lock and at early flush, and must land on the same answer each time.
    """
    from orchestrator.loop import memory_scope

    reason = scope_outside_reason(state, entry, market, refs)
    if reason and memory_scope.confined(state):
        return reason
    return ""


def scope_outside_reason(state: WakeState, entry: Any, market: Any, refs: set[str]) -> str:
    """Why an entry is not inside the wake's memory scope, or ``""`` when it is.

    ``""`` too for a wake not held to memory at all (no memory bound, a book
    wake): there is no scope for it to be outside of.
    """
    if not state.memory.memory_scope_enforced:
        return ""
    from orchestrator.loop import memory_scope

    memory = state.memory.operator_memory
    scope = state.memory.memory_scope
    if memory is None or not getattr(memory, "active", False) or scope is None or not scope.active:
        return VETO_MEMORY_UNAVAILABLE
    path = getattr(entry, "memory_path", None) or {}
    node = scope.by_short_id(path.get("scope_node"))
    if node is None:
        return VETO_OUT_OF_MEMORY_SCOPE
    # The market belongs to that entity: a search tagged for it surfaced the
    # market, or the market names it outright.
    surfaced = {state.markets.market_scope.get(ref) for ref in refs} - {None}
    wanted = set(memory_scope.tokens(node.name))
    if node.uuid not in surfaced and not (wanted and wanted <= _market_names(market, entry)):
        return VETO_OUT_OF_MEMORY_SCOPE
    if memory_scope.validate_path(memory, scope, node.uuid, path.get("fact_ids")):
        return VETO_MEMORY_PATH_INVALID
    if node.hop >= memory_scope.EVIDENCE_REQUIRED_FROM_HOP and not EVIDENCE_ID.search(
        str(getattr(entry, "rationale", "") or "")
    ):
        return VETO_MEMORY_PATH_INVALID
    return ""


_ISO_DATE = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")


def _iso_dates(text: Any) -> list[datetime]:
    out: list[datetime] = []
    for raw in _ISO_DATE.findall(str(text or "")):
        try:
            out.append(datetime.fromisoformat(raw).replace(tzinfo=timezone.utc))
        except ValueError:
            continue
    return out


def _iso_date(text: Any) -> datetime | None:
    """The first date in ``text``: where an ISO timestamp (a market's end) starts."""
    dates = _iso_dates(text)
    return dates[0] if dates else None


def _horizon_end(text: Any) -> datetime | None:
    """When a stated horizon runs out: the LATEST date in it.

    "from 2026-01-01 through 2026-06-30" and "since 2026-03-01, resolves by
    2026-12-31" each name a start and an end; reading the first date would
    take the start for the end and refuse every market inside the window.
    """
    dates = _iso_dates(text)
    return max(dates) if dates else None


def _seen_evidence(state: WakeState, entry: Any) -> set[str]:
    """Cited ev- ids that exist AND that the deciding call actually saw."""
    from orchestrator.loop.grounding import cited_evidence_ids

    cited = cited_evidence_ids(entry.rationale, entry.evidence_ids)
    exists = {e for e in cited if state.evidence.get(e) is not None}
    audits = state.audit.citation_audit or []
    latest = audits[-1] if audits else {}
    for row in latest.get("entries") or []:
        if str(row.get("market") or "").lower() == str(entry.market_ref or "").lower():
            exists -= {str(e).lower() for e in (row.get("unseen") or [])}
    return exists


_NUMBER = re.compile(r"\d+(?:\.\d+)?")


def _held_evidence(state: WakeState, entry: Any, ids: set[str]) -> set[str]:
    """Which of ``ids`` are ev- ids that exist this wake and that the deciding call saw."""
    held = {i for i in ids if EVIDENCE_ID.fullmatch(i) and state.evidence.get(i) is not None}
    audits = state.audit.citation_audit or []
    latest = audits[-1] if audits else {}
    for row in latest.get("entries") or []:
        if str(row.get("market") or "").lower() == str(entry.market_ref or "").lower():
            held -= {str(e).lower() for e in (row.get("unseen") or [])}
    return held


def _claim_problems(state: WakeState, entry: Any, memory_ids: set[str]) -> list[str]:
    """Why an entry's claims do not stand on what this wake held; ``[]`` if they do.

    A claim stands when at least one id it cites is a memory fact on the entry's
    path or entity, or evidence that exists and that the deciding call saw. The
    model labels a claim a fact or an inference; either way it names its support.
    """
    claims = list(getattr(entry, "claims", None) or [])
    if not claims:
        return ["the entry states no claims"]
    cited = {str(i).lower() for c in claims for i in c.get("ids") or []}
    evidence = _held_evidence(state, entry, cited)
    problems = []
    for claim in claims:
        ids = {str(i).lower() for i in claim.get("ids") or []}
        if not (ids & memory_ids) and not (ids & evidence):
            problems.append(f"{claim.get('type', 'fact')} {str(claim.get('text'))[:60]!r} cites nothing this wake held")
    return problems


def _unsupported_numbers(state: WakeState, entry: Any) -> list[str]:
    """Numbers a claim states that none of its cited evidence contains.

    A pattern match on the evidence text, which is why this check ships in
    shadow: it can miss a number written out ("six percent") and cannot read
    a unit. A claim that cites only memory is not judged.
    """
    out: list[str] = []
    for claim in getattr(entry, "claims", None) or []:
        texts = []
        for eid in claim.get("ids") or []:
            item = state.evidence.get(str(eid).lower()) if EVIDENCE_ID.fullmatch(str(eid)) else None
            if item is not None:
                texts.append(str(getattr(item, "full_text", "") or ""))
        if not texts:
            continue
        haystack = " ".join(texts).replace(",", "")
        for number in _NUMBER.findall(str(claim.get("text") or "").replace(",", "")):
            if len(number.replace(".", "")) >= 2 and number not in haystack:
                out.append(number)
    return sorted(set(out))


def _path_memory_ids(memory: Any, scope: Any, node: Any) -> set[str]:
    """The memory ids an entry on ``node`` may stand on: its path's facts, the
    rules attached to it, the facts touching the entity, and their teachings."""
    from orchestrator.loop import memory_scope

    index = memory_scope.scope_index(memory)
    path_facts = [index.by_fact_id[f] for f in node.path if f in index.by_fact_id]
    touching = [*index.out_edges.get(node.uuid, []), *index.in_edges.get(node.uuid, [])][:30]
    allowed = {f.id for f in path_facts} | set(scope.rules.get(node.uuid) or [])
    allowed |= {f.id for f in touching}
    allowed |= {t for f in [*path_facts, *touching] for t in f.teaching_ids}
    return {str(a).lower() for a in allowed}


def _relevant_memory_ids(state: WakeState, entry: Any, market: Any, *, inside: bool) -> set[str]:
    """The memory ids a claim of this entry may cite toward the memory floor.

    Only memory about the trade counts, never any id the snapshot holds: an
    entry inside the scope (``inside``: its market is about its entity, on a
    valid path) stands on that entity's path and facts. Any other entry,
    whatever entity it names, stands on the facts that share a specific word
    with its market (``grounding.market_mentions``), and the teachings behind
    them: naming a scope entity the market is not about earns nothing.
    """
    from orchestrator.loop import grounding

    memory = state.memory.operator_memory
    if memory is None or not getattr(memory, "active", False):
        return set()
    scope = state.memory.memory_scope
    node = scope.by_short_id((getattr(entry, "memory_path", None) or {}).get("scope_node")) if scope is not None else None
    if inside and node is not None:
        return _path_memory_ids(memory, scope, node)
    text = _market_text(market, entry)
    out: set[str] = set()
    for fact in getattr(memory, "facts", None) or []:
        if grounding.market_mentions(
            text, [fact.text, memory.node_name(fact.source), memory.node_name(fact.target)]
        ):
            out.add(str(fact.id).lower())
            out |= {str(t).lower() for t in fact.teaching_ids}
    return out


def _is_market_quote(state: WakeState, claim: dict[str, Any]) -> bool:
    """A claim that cites only market data (its question, prices, book) and no
    memory: it states a quote, not a belief, so the floor does not count it."""
    from orchestrator.loop import memory_scope

    ids = [str(i).lower() for i in claim.get("ids") or []]
    if not ids or not all(EVIDENCE_ID.fullmatch(i) for i in ids):
        return False
    evidence = state.evidence
    for eid in ids:
        item = evidence.get(eid) if evidence is not None else None
        if item is None or str(getattr(item, "tool", "") or "") not in memory_scope.MARKET_DATA_TOOLS:
            return False
    return True


def memory_grounding(state: WakeState, entry: Any, market: Any, refs: set[str]) -> dict[str, Any]:
    """How far an entry stands on its operator's memory: the flag every trade carries.

    ``in_memory``: the entry is about an in-scope entity on a valid path.
    ``share``: of its claims, the fraction that cite at least one memory id
    ([m-…] teaching or [f-…] fact) about this trade (``_relevant_memory_ids``).
    A claim citing only market data (a price, the question) is a quote, not a
    belief, and is left out of the count (``market_quotes``). An entry with no
    other claims has a share of 0. ``floor`` is what the agent's
    memory temperature requires; none on a wake whose event memory is not
    about, which only a medium or high temperature researches. ``{}`` for a
    wake not held to memory.
    """
    if not state.memory.memory_scope_enforced:
        return {}
    from orchestrator.loop import checks

    floor = checks.memory_floor(state)
    if state.memory.memory_outside:
        # No scope opened: say why, not that memory was unavailable. With
        # nothing in memory about the event, no share of memory can be asked.
        outside = "event_outside_memory"
        floor = 0.0
    else:
        outside = scope_outside_reason(state, entry, market, refs)
    known = _relevant_memory_ids(state, entry, market, inside=not outside)
    all_claims = list(getattr(entry, "claims", None) or [])
    claims = [c for c in all_claims if not _is_market_quote(state, c)]
    cite_memory = sum(
        1 for c in claims if {str(i).lower() for i in c.get("ids") or []} & known
    )
    share = round(cite_memory / len(claims), 4) if claims else 0.0
    return {
        "temperature": checks.memory_temperature(state),
        "in_memory": not outside,
        "outside_reason": outside,
        "claims": len(claims),
        "market_quotes": len(all_claims) - len(claims),
        "memory_claims": cite_memory,
        "share": share,
        "floor": floor,
        "meets_floor": share + 1e-9 >= floor,
    }


def memory_floor_veto(state: WakeState, entry: Any) -> bool:
    """Refuse the entry when its flagged memory share is below the floor. True if vetoed."""
    from orchestrator.loop import checks

    grounding_row = getattr(entry, "memory_grounding", None) or {}
    if not grounding_row or grounding_row["meets_floor"]:
        return False
    return checks.apply(
        state, entry, checks.MEMORY_SHARE, VETO_BELOW_MEMORY_FLOOR,
        f"{grounding_row['memory_claims']} of {grounding_row['claims']} claims cite memory "
        f"({grounding_row['share']:.0%}); {grounding_row['temperature']} needs {grounding_row['floor']:.0%}",
    )


def grounding_veto(state: WakeState, entry: Any, market: Any, *, sized: bool = True) -> bool:
    """Is the entry grounded in its operator's thesis, not just inside its scope?

    Runs after ``memory_scope_veto``. At low that means the entry names a real
    scope entity and a path that reaches it; above low an entry outside the
    scope reaches here too and is judged on nothing (its flag says why). Each check below goes through its own
    switch (``loop.checks``) — shadow records what it would refuse, on
    refuses, off skips. Pure and repeatable, like every veto here. True when
    the entry is now vetoed.
    """
    if not state.memory.memory_scope_enforced:
        return False
    from orchestrator.loop import checks, grounding, memory_scope

    memory = state.memory.operator_memory
    scope = state.memory.memory_scope
    if memory is None or scope is None:
        # Above low, a wake with no scope (an event outside memory) reaches
        # here: there is no thesis path to hold the entry to.
        return False
    node = scope.by_short_id((entry.memory_path or {}).get("scope_node"))
    if node is None:
        return False
    index = memory_scope.scope_index(memory)
    path_facts = [index.by_fact_id[f] for f in node.path if f in index.by_fact_id]

    # The evidence a deeper entry cites must exist, and its call must have seen it.
    if node.hop >= memory_scope.EVIDENCE_REQUIRED_FROM_HOP and not _seen_evidence(state, entry):
        if checks.apply(
            state, entry, checks.EVIDENCE_EXISTS, VETO_MEMORY_EVIDENCE_INVALID,
            "no cited ev- id exists in this wake and was seen by the deciding call",
        ):
            return True

    if grounding.is_placeholder_name(node.name):
        if checks.apply(state, entry, checks.PLACEHOLDER_ENTITY, VETO_MEMORY_ENTITY_PLACEHOLDER, node.name):
            return True

    touching = [*index.out_edges.get(node.uuid, []), *index.in_edges.get(node.uuid, [])][:30]
    if not grounding.market_mentions(
        _market_text(market, entry), [node.name, *(f.text for f in touching)]
    ):
        if checks.apply(
            state, entry, checks.MARKET_ABOUT_ENTITY, VETO_MARKET_NOT_ABOUT_ENTITY,
            f"market shares no specific word with {node.name!r} or its facts",
        ):
            return True

    if checks.check_mode(checks.INVALIDATES_AS_CONTEXT) == "shadow" and any(
        f.name.upper() == "INVALIDATES" for f in path_facts
    ):
        checks.record_shadow(
            state, checks.INVALIDATES_AS_CONTEXT, entry.market_ref, VETO_MEMORY_PATH_INVALID,
            "path runs through an INVALIDATES edge, walked as a cause",
        )

    sign = memory_scope.node_sign(memory, node)
    if sign != 0:
        implied = grounding.implied_side(sign, entry.yes_means_for_node)
        moves = "with" if sign > 0 else "against"
        if not implied:
            if checks.apply(
                state, entry, checks.MEMORY_DIRECTION, VETO_MEMORY_DIRECTION_UNSTATED,
                f"memory moves {node.name!r} {moves} the event; yes_means_for_node not stated",
            ):
                return True
        elif implied != entry.side:
            if checks.apply(
                state, entry, checks.MEMORY_DIRECTION, VETO_AGAINST_MEMORY_DIRECTION,
                f"memory implies {implied}, entry is {entry.side}",
            ):
                return True

    allowed = _path_memory_ids(memory, scope, node)
    cited = {c.lower() for c in MEMORY_ID.findall(entry.rationale or "")}
    if not cited & allowed:
        if checks.apply(
            state, entry, checks.MEMORY_CITATION, VETO_MEMORY_CITATION_MISSING,
            "rationale cites no [f-]/[m-] on the entry's path or entity",
        ):
            return True

    problems = _claim_problems(state, entry, allowed)
    if problems and checks.apply(
        state, entry, checks.CLAIM_EVIDENCE, VETO_CLAIM_UNSUPPORTED, "; ".join(problems[:3])
    ):
        return True
    numbers = _unsupported_numbers(state, entry)
    if numbers and checks.apply(
        state, entry, checks.CLAIM_SUPPORT, VETO_CLAIM_NUMBER_UNSUPPORTED,
        f"numbers in a claim that its cited evidence does not contain: {numbers[:5]}",
    ):
        return True

    cap = getattr(entry, "memory_size_cap", None)
    equity = float(getattr(state.book.bankroll, "equity_usd", 0.0) or 0.0)
    if (
        sized
        and cap is not None
        and checks.check_mode(checks.OPERATOR_RULE_CAP) == "shadow"
        and float(entry.stake_usd or 0.0) > equity * float(cap) + 0.005
    ):
        checks.record_shadow(
            state, checks.OPERATOR_RULE_CAP, entry.market_ref, "operator_size_cap",
            f"stake {entry.stake_usd} over the operator's cap {cap:.4f} x capital limit {equity:.2f}",
        )

    market_row = market or {}
    end = _iso_date(market_row.get("endDate") or market_row.get("end_date") or "")
    horizons = [_horizon_end(f.attributes.get("horizon")) for f in path_facts]
    horizon = min((h for h in horizons if h is not None), default=None)
    if end is not None and horizon is not None and end > horizon:
        if checks.apply(
            state, entry, checks.MEMORY_HORIZON, VETO_BEYOND_MEMORY_HORIZON,
            f"market ends {end.date()}, memory's horizon is {horizon.date()}",
        ):
            return True
    return False


def _lower(value: Any) -> str:
    return str(value or "").strip().lower()


def has_exit_levels(exit_conditions: Any) -> bool:
    """Whether an entry's exit_conditions name both a take_profit and a stop_loss."""
    kinds = {
        _lower(row.get("type"))
        for row in exit_conditions or []
        if isinstance(row, dict) and row.get("threshold") is not None
    }
    return {"take_profit", "stop_loss"} <= kinds


def _open_position_keys(state: WakeState) -> set[str]:
    """Markets already held — from the live snapshot and the agent watchlist."""
    keys: set[str] = set()
    for position in state.book.positions or []:
        if not isinstance(position, dict):
            continue
        if _lower(position.get("status") or "open") != "open":
            continue
        for field in ("condition_id", "conditionId", "slug", "market_slug"):
            key = _lower(position.get(field))
            if key:
                keys.add(key)
    # config.open_markets is the WATCHLIST — no stake, no side. Merging it here
    # made veto 3 tell the agent it already holds a market it merely watches, and
    # blocked it from ever opening one. _book_index's docstring argues exactly
    # this for exits; entries get the same treatment.
    return keys


def not_tradeable_veto(market: dict[str, Any]) -> str:
    """The veto for a card marked not tradeable, from its own reason.

    An unknown or missing reason falls back to ``market_not_tradable``: true,
    and it claims nothing the card did not say.
    """
    reason = _lower(market.get("not_tradeable_reason"))
    return _NOT_TRADEABLE_VETOES.get(reason, VETO_MARKET_NOT_TRADABLE)


def tradeable_veto(state: WakeState, entry: Any, market: dict[str, Any]) -> str:
    """The veto for a market its card marks not tradeable, or ``""``.

    Runs after the closed check, so a resolved or expired market is named
    ``market_closed`` here too, never a tradeability fault.
    """
    if market.get("tradeable") is False:
        return not_tradeable_veto(market)
    return ""


def _is_closed(market: dict[str, Any], now: datetime) -> bool:
    """Whether a NEW entry must be refused: resolved, or past its end date.

    Entries only. A market past its endDate can keep trading for weeks and
    resolve later, so a position already held there stays open (settlement
    reads ``is_market_resolved`` alone) and may still be closed by hand:
    ``resolve_exits`` needs a mark, not this check. Stacking a second position
    on a held market is refused separately.
    """
    from contracts.markets import is_market_expired, is_market_resolved

    if is_market_resolved(market):
        return True
    return is_market_expired(market, int(now.timestamp() * 1000))


def size_and_veto(state: WakeState) -> None:
    """Compatibility entry point for the commit coordinator."""
    from orchestrator.loop.commit import size_and_veto as commit_size_and_veto

    commit_size_and_veto(state)


def apply_factual_vetoes(state: WakeState, *, stake_checks: bool = True) -> None:
    """Stamp ``veto_reason`` on any entry that could not be acted on.

    Mutates the entries in place. Nothing is removed — a vetoed entry stays in
    the record so the reason is visible.

    ``stake_checks=False`` runs only the vetoes that need no stake (exit
    levels through an already-held market) and resolves no exits: the first
    half of ``size_and_veto``.

    A full pass (``stake_checks=True``) recomputes every entry's shadow rows
    from scratch, so one an earlier pass wrote that this pass would not write
    cannot survive it (``checks.clear_entry_shadow``).
    """
    decision = state.decision
    if decision is None:
        return
    if stake_checks:
        checks.clear_entry_shadow(state)

    # The reserved book-reanalysis worker does not open positions — a paired
    # research wake on the same event does that. Veto every entry outright
    # rather than trust the schema/prompt alone to have kept the model from
    # proposing one (see the module docstring on VETO_ENTRY_WRONG_ROLE).
    if state.wake_role == "book" and decision.entries:
        for entry in decision.entries:
            entry.veto_reason = VETO_ENTRY_WRONG_ROLE
        logger.warning(
            "book-role wake proposed %s entr(y/ies) — vetoed, agent_id=%s",
            len(decision.entries),
            getattr(state.config, "agent_id", ""),
        )

    if not decision.entries or state.wake_role == "book":
        # No entries to check, but a close-only (or revision-only) wake still
        # has exits/adjustments to resolve. Returning here is how those
        # silently became no-ops.
        resolve_exits(state)
        resolve_adjustments(state)
        audit_held_reviews(state)
        return

    from orchestrator.loop.record import _trigger_id
    from contracts.agent.config import normalize_trading_mode
    from contracts.markets import executable_yes_price, held_side_price, optional_float, primary_price

    live = normalize_trading_mode(getattr(state.config, "trading_mode", "paper")) == "live"

    now = datetime.now(timezone.utc)
    held = _open_position_keys(state)
    known_ids = (state.trails.id_registry.get("condition_id") or set()) | (
        state.trails.id_registry.get("slug") or set()
    )

    sid = _trigger_id(state)
    from core.config import orchestrator_stale_price_bps

    stale_price_bps = float(orchestrator_stale_price_bps())
    policy = getattr(state.config, "scoring_policy", None)
    # ``or 1.0`` turned a deliberate 0.0 ("no clustered exposure at all") into the
    # default, i.e. unlimited. An operator's zero must mean zero; only an ABSENT
    # value falls back.
    _raw_cluster = getattr(policy, "max_cluster_exposure_fraction", None)
    max_cluster_fraction = 1.0 if _raw_cluster is None else float(_raw_cluster)
    cluster_cap = float(getattr(state.book.bankroll, "equity_usd", 0.0) or 0.0) * max_cluster_fraction

    def _cluster_stake_before(idx: int) -> float:
        """Stake already riding on this trigger: stored open positions it
        opened, plus any entry already kept earlier in this same decision —
        not yet persisted, but drawing on the same cause and the same pool."""
        total = 0.0
        for row in state.book.positions or []:
            if not isinstance(row, dict):
                continue
            if str(row.get("status") or "open").strip().lower() != "open":
                continue
            if str(row.get("trigger_id") or "").strip() != sid:
                continue
            try:
                total += max(0.0, float(row.get("stake_usd") or 0.0))
            except (TypeError, ValueError):
                continue
        for prior in decision.entries[:idx]:
            if prior.kept and prior.stake_usd:
                total += max(0.0, float(prior.stake_usd))
        return total

    for idx, entry in enumerate(decision.entries):
        cid = _lower(entry.condition_id)
        slug = _lower(entry.slug)
        refs = {r for r in (cid, slug) if r}

        # Every entry is flagged inside or outside memory before any veto can
        # end it, so the audit shows where each proposal stood.
        entry.memory_grounding = memory_grounding(
            state,
            entry,
            next((state.markets.rows[r] for r in (cid, slug) if r and r in state.markets.rows), None),
            refs,
        )

        # 0. Both exit levels, before anything else is spent on the entry.
        if not has_exit_levels(entry.exit_conditions):
            entry.veto_reason = VETO_MISSING_EXIT_LEVELS
            continue

        # 1. The market has to be one a tool actually returned this wake.
        if not refs & known_ids:
            entry.veto_reason = VETO_UNKNOWN_MARKET
            continue

        market = next(
            (state.markets.rows[r] for r in (cid, slug) if r and r in state.markets.rows),
            None,
        )

        # 1a. With memory bound, the market must sit on the memory scope (at a
        # low temperature), stand on its operator's thesis, and have enough of
        # its claims cite memory.
        outside = memory_scope_veto(state, entry, market, refs)
        if outside:
            entry.veto_reason = outside
            continue
        if grounding_veto(state, entry, market, sized=stake_checks):
            continue
        if memory_floor_veto(state, entry):
            continue

        # 1b. A closed market cannot be entered. First of the market facts, so
        # a resolved or expired market is named for what it is — not
        # no_market_data because its book emptied, and not a venue fault
        # because the venue then marked it untradeable.
        if market and _is_closed(market, now):
            entry.veto_reason = VETO_MARKET_CLOSED
            continue

        # 2. Without a price there is no market probability to trade against.
        if not market or primary_price(market) is None:
            entry.veto_reason = VETO_NO_MARKET_DATA
            continue

        # 2a. A card that says it is not tradeable.
        blocked = tradeable_veto(state, entry, market)
        if blocked:
            entry.veto_reason = blocked
            continue

        # 2b. Something has to be offered on the side being bought. The entry
        # was sized against that side's ask and paper books at it; with no
        # ask there is no fill, and the mid is not one.
        if executable_yes_price(market, entry.side) is None:
            entry.veto_reason = VETO_NO_OFFER
            continue

        # 2c. The price it reasoned against is not the price it would pay.
        # Decision may re-price what it is about to bet on; when it does, and
        # the market has moved past the threshold, the thesis was formed at a
        # level that no longer exists. Dropping is the conservative answer —
        # the agent can re-enter next wake at the new price if it still likes
        # the trade.
        first_seen = state.markets.first_seen_price.get(cid) or state.markets.first_seen_price.get(slug)
        now_yes = primary_price(market)
        if first_seen is not None and now_yes is not None:
            drift_bps = abs(float(now_yes) - float(first_seen)) * 10_000.0
            if drift_bps > stale_price_bps:
                entry.priced_at_probability = (
                    first_seen if entry.side == "YES" else 1.0 - first_seen
                )
                entry.veto_reason = VETO_STALE_PRICE
                logger.info(
                    "entry dropped on price drift agent_id=%s market=%s %.4f -> %.4f (%.0f bps)",
                    getattr(state.config, "agent_id", ""),
                    cid or slug,
                    first_seen,
                    now_yes,
                    drift_bps,
                )
                continue

        # 2d. The order's own limit. Live cannot place an order without one;
        # paper or live, an ask above it cannot fill.
        limit = optional_float(entry.max_entry_price)
        if limit is None and live:
            entry.veto_reason = VETO_MISSING_MAX_ENTRY_PRICE
            continue
        ask = executable_yes_price(market, entry.side)
        side = "no" if entry.side == "NO" else "yes"
        if limit is not None and ask is not None and round(held_side_price(ask, side), 6) > limit:
            entry.veto_reason = VETO_ABOVE_MAX_ENTRY_PRICE
            continue

        # 2d'. Room for the take-profit. An estimate at or below the price has
        # no edge at all, and sizing names that one (no_sizeable_edge).
        estimate, target = entry.estimated_probability, target_from_estimate(entry.estimated_probability)
        price = round(held_side_price(ask, side), 6)
        if target is not None and target <= price < estimate:
            entry.veto_reason = VETO_NO_TARGET_ROOM
            entry.veto_detail = (
                f"no_target_room: the take-profit is the estimate to the cent "
                f"({target:.2f}), which is not above the price {price:.4f}"
            )
            continue

        # 2e. The venue's own minimum for this order. It is the market's stated
        # minimum order size and fee at this side's price (or the entry's cap),
        # never a constant: the same check paper and live both pass, before an
        # order exists to be refused. A market that does not state its terms
        # cannot be sized, so the entry is dropped rather than guessed at.
        from orchestrator.trading.decision_sizing import entry_minimum_stake

        entry.venue_minimum_stake_usd, side_price = entry_minimum_stake(
            market, entry.side, limit, live=live
        )
        if entry.venue_minimum_stake_usd is None:
            entry.veto_reason = VETO_NO_VENUE_MINIMUM
            entry.veto_detail = (
                "no_venue_minimum: this market's minimum order size and fee were not "
                "reported, so the smallest order the venue accepts is unknown"
            )
            continue

        # 3. Do not stack a second position on a market already held.
        if refs & held:
            entry.veto_reason = VETO_OPEN_POSITION
            continue

        if not stake_checks:
            continue

        # 4. The money is not there. Checked before the edge test below so a
        # broke agent is never told its analysis was thin — those are very
        # different statements, and only one of them is true.
        floor = entry.venue_minimum_stake_usd
        if entry.stake_clamp_reason == "exposure_cap" and (
            entry.stake_usd is None or entry.stake_usd < floor
        ):
            entry.veto_reason = VETO_TOTAL_EXPOSURE
            continue
        if entry.stake_clamp_reason == "capital" and (
            entry.stake_usd is None or entry.stake_usd < floor
        ):
            entry.veto_reason = VETO_INSUFFICIENT_CAPITAL
            continue

        # 5. The agent's own sizing formula, on the agent's own numbers,
        # produced nothing workable — a $0 position is not a position.
        if entry.stake_usd is None or entry.stake_usd <= 0:
            entry.veto_reason = VETO_NO_SIZEABLE_EDGE
            continue

        # 5b. A real but undersized stake. Sizing already raised it to the floor
        # wherever the Kelly, cash and exposure ceilings allowed; what is left is
        # a stake those ceilings do not let reach the venue's minimum.
        if entry.stake_usd < floor:
            entry.veto_reason = VETO_BELOW_VENUE_MINIMUM
            entry.veto_detail = (
                f"below_venue_minimum: stake ${entry.stake_usd:.2f} needs at least "
                f"${floor:.2f} to buy the market's minimum order at ${side_price:.4f}; "
                "the risk or available-capital ceiling does not permit the minimum"
            )
            continue

        # 6. Concentration: this wake's own trigger may already have staked a
        # lot on itself, across past wakes plus entries already accepted this
        # decision. Skipped for non-trigger-driven wakes — clustering unrelated
        # opens together under an empty id would be a false grouping, not a
        # fact. Default policy (1.0) never fires: the existing bankroll
        # invariant already keeps committed + new stake within one equity.
        if sid:
            committed = _cluster_stake_before(idx)
            if committed + float(entry.stake_usd) > cluster_cap:
                entry.veto_reason = VETO_CLUSTER_EXPOSURE
                continue

    if not stake_checks:
        return

    vetoed = decision.vetoed_entries
    if vetoed:
        logger.info(
            "loop vetoed %s/%s entries agent_id=%s reasons=%s",
            len(vetoed),
            len(decision.entries),
            getattr(state.config, "agent_id", ""),
            sorted({e.veto_reason for e in vetoed}),
        )

    resolve_exits(state)
    resolve_adjustments(state)
    audit_held_reviews(state)


def _book_index(state: WakeState) -> tuple[dict[str, dict], dict[str, dict]]:
    """The agent's real positions, by position_id and by condition_id.

    Deliberately NOT ``_open_position_keys``: that merges in
    ``config.open_markets``, which is the *watchlist*. A watchlist row has no
    stake and no side — the agent must not be able to "close" something it is
    only watching.
    """
    by_id: dict[str, dict] = {}
    by_condition: dict[str, dict] = {}
    for row in state.book.positions or []:
        if not isinstance(row, dict):
            continue
        pid = str(row.get("position_id") or "").strip()
        cid = _lower(row.get("condition_id"))
        if pid:
            by_id[pid] = row
        if cid:
            by_condition.setdefault(cid, row)
    return by_id, by_condition


def resolve_exits(state: WakeState) -> None:
    """Check each requested close against the book, and price the survivors.

    Idempotent: safe to run again after the open-position snapshot is refreshed
    under the commit lock. A second run can only *add* a veto, never clear one,
    so capital freed by an exit can only ever shrink.

    Deliberately absent, same doctrine as entries: no minimum holding period, no
    "you only just opened this", no P&L floor, no "the thesis has not changed
    enough", no cap on how many positions one wake may close. All judgement.
    Note the asymmetry that makes this easier than for entries — a bad entry
    costs the whole stake, a bad exit costs only the remaining edge.
    """
    decision = state.decision
    if decision is None or not decision.exits:
        return

    # The research worker does not review the book — a paired book wake on the
    # same event does that. See VETO_ENTRY_WRONG_ROLE's docstring.
    if state.wake_role == "research":
        for item in decision.exits:
            item.veto_reason = VETO_EXIT_WRONG_ROLE
        logger.warning(
            "research-role wake proposed %s exit(s) — vetoed, agent_id=%s",
            len(decision.exits),
            getattr(state.config, "agent_id", ""),
        )
        return

    from contracts.markets import primary_price, simulate_pnl

    by_id, by_condition = _book_index(state)
    seen: set[str] = set()

    for item in decision.exits:
        pid = str(item.position_id or "").strip()
        cid = _lower(item.condition_id)
        if state.is_early_flushed(pid, cid):
            # Already pushed mid-wake. A second resolve would see the local
            # book without the row and stamp VETO_EXIT_NOT_HELD on a close
            # that already landed.
            continue
        item.veto_reason = ""

        # 1. It has to be a position this agent actually holds. The book is the
        # post-settlement snapshot the agent was shown, so anything that closed
        # mechanically earlier this wake is already gone from it.
        position = by_id.get(pid) if pid else by_condition.get(cid)
        if position is None and pid and cid:
            position = by_condition.get(cid)
        if position is None:
            item.veto_reason = VETO_EXIT_NOT_HELD
            continue

        # 2. Both ids given and they name different positions — the model copied
        # one field off the wrong line of the book. Do not guess which is right.
        if pid and cid and _lower(position.get("condition_id")) != cid:
            item.veto_reason = VETO_EXIT_ID_MISMATCH
            continue

        if _lower(position.get("status") or "open") != "open":
            item.veto_reason = VETO_EXIT_ALREADY_CLOSED
            continue

        real_id = str(position.get("position_id") or "").strip() or _lower(
            position.get("condition_id")
        )
        # 3. The same position named twice in one decision. First wins; closing
        # it twice would count its realized P&L twice.
        if real_id and real_id in seen:
            item.veto_reason = VETO_EXIT_DUPLICATE
            continue

        # 4. Closing needs a price to close AT. With no mark there is no realized
        # P&L, and a $0 exit would be recorded as a total loss that never
        # happened. This is a separate reason from an entry's no_market_data: a
        # resolved market legitimately has no live quote, and settlement — not
        # the agent — is what handles that case.
        pos_cid = _lower(position.get("condition_id"))
        mark = state.book.marks.get(pos_cid)
        if mark is None:
            market = state.markets.rows.get(pos_cid)
            mark = primary_price(market) if market else None
        if mark is None:
            item.veto_reason = VETO_EXIT_NO_PRICE
            continue

        seen.add(real_id)
        item.position_id = real_id
        item.condition_id = pos_cid
        item.slug = str(position.get("slug") or "").strip()
        item.question = str(position.get("title") or position.get("question") or "").strip()
        item.side = str(position.get("side") or "yes").lower()
        item.exit_price = float(mark)
        try:
            item.entry_price = float(position["entry_price"])
            item.stake_usd = float(position["stake_usd"])
        except (KeyError, TypeError, ValueError):
            item.entry_price = None
            item.stake_usd = None
        if item.entry_price is not None and item.stake_usd is not None:
            item.realized_pnl_usd, item.realized_pnl_pct = simulate_pnl(
                side=item.side,
                entry_price=item.entry_price,
                exit_price=item.exit_price,
                stake_usd=item.stake_usd,
            )

    vetoed_exits = decision.vetoed_exits
    if vetoed_exits:
        logger.info(
            "loop vetoed %s/%s exits agent_id=%s reasons=%s",
            len(vetoed_exits),
            len(decision.exits),
            getattr(state.config, "agent_id", ""),
            sorted({x.veto_reason for x in vetoed_exits}),
        )


def bound_exit_conditions(
    exit_conditions: list[dict[str, Any]],
    *,
    entry_price: float,
    side: str,
) -> list[dict[str, Any]]:
    """Drop an exit-condition threshold that is incoherent relative to entry.

    ``state._parse_exit_conditions`` already checked shape (known type,
    threshold in [0, 1]). This is the later, entry-price-aware check: a
    take_profit at or below entry protects nothing, a stop_loss at or above
    entry names a level already behind the position. Both are dropped
    outright rather than repaired — there is no sane number to substitute.

    No distance clamp. These thresholds are advisory (see ``evaluate_exit``)
    — the agent's own stated levels, shown back to it on its book — not a
    mechanically enforced order, so there is nothing left to bound a distance
    against. Silently rewriting a number the agent stated would just be a
    value the book displays that the agent never actually wrote.
    """
    side_norm = "no" if str(side or "").strip().lower() == "no" else "yes"
    entry_side_price = 1.0 - entry_price if side_norm == "no" else entry_price

    out: list[dict[str, Any]] = []
    for rule in exit_conditions:
        if not isinstance(rule, dict):
            continue
        kind = str(rule.get("type") or "").strip().lower()
        try:
            threshold = float(rule.get("threshold"))
        except (TypeError, ValueError):
            continue
        if kind == "take_profit" and threshold <= entry_side_price:
            continue  # a target at or below entry protects nothing
        if kind == "stop_loss" and threshold >= entry_side_price:
            continue  # a stop at or above entry names a level already behind
        out.append({**rule, "threshold": round(threshold, 4)})
    return out


def _exit_conditions_bounds_changed(
    original: list[dict[str, Any]], bounded: list[dict[str, Any]]
) -> bool:
    """Whether bound_exit_conditions altered the proposal at all.

    Float-tolerant rather than a plain ``!=``: a threshold that survives
    unchanged can still differ by JSON round-trip noise (0.299999999 vs 0.3),
    and that must not read as "out of bounds."
    """
    if len(original) != len(bounded):
        return True
    for o, b in zip(original, bounded):
        if str(o.get("type") or "") != str(b.get("type") or ""):
            return True
        try:
            if abs(float(o.get("threshold")) - float(b.get("threshold"))) > 1e-6:
                return True
        except (TypeError, ValueError):
            return True
    return False


def _held_path_broken(state: WakeState, real_id: str, position: dict[str, Any]) -> bool:
    from orchestrator.loop.memory_scope import HELD_PATH_BROKEN

    held = state.memory.held_scope or {}
    for key in (real_id, str(position.get("position_id") or ""), _lower(position.get("condition_id"))):
        if key and held.get(key, {}).get("status") == HELD_PATH_BROKEN:
            return True
    return False


def _adds_risk(item: Any, position: dict[str, Any]) -> bool:
    """Clears the stop_loss, or states more conviction than the position has."""
    if item.exit_conditions is not None and not any(
        _lower(r.get("type")) == "stop_loss" for r in item.exit_conditions
    ):
        return True
    current = position.get("current_conviction")
    try:
        return (
            item.confidence is not None
            and current is not None
            and float(item.confidence) > float(current)
        )
    except (TypeError, ValueError):
        return False


def audit_held_reviews(state: WakeState) -> None:
    """Record each broken-path position this wake neither exited nor reviewed.

    An audit row, never a veto: an exit and a hold are both legitimate, and a
    missing answer costs nothing but being asked again — the held block is
    rebuilt from memory on every book wake. Keyed by position so the veto
    pass can re-run it.
    """
    from orchestrator.loop.memory_scope import HELD_PATH_BROKEN

    decision = state.decision
    held = state.memory.held_scope or {}
    if (
        decision is None
        or state.wake_role == "research"
        or not held
        or checks.check_mode(checks.BROKEN_PATH_REVIEW) == "off"
    ):
        return
    exited = {_lower(x.position_id) for x in decision.exits} | {_lower(x.condition_id) for x in decision.exits}
    held_ok = {
        _lower(r.get("position_id")) for r in decision.held_reviews if r.get("decision") == "hold"
    }
    said_exit = {
        _lower(r.get("position_id")) for r in decision.held_reviews if r.get("decision") == "exit"
    }
    for key, row in held.items():
        handle = _lower(key)
        if row.get("status") != HELD_PATH_BROKEN or handle in held_ok or handle in exited:
            continue
        title = row.get("title") or key
        if handle in said_exit:
            checks.record_shadow(
                state, checks.BROKEN_PATH_REVIEW, key, HELD_EXIT_WITHOUT_EXIT_ROW,
                f"{title}: reviewed as exit but no exits row closes it",
            )
        else:
            checks.record_shadow(
                state, checks.BROKEN_PATH_REVIEW, key, HELD_REVIEW_MISSING,
                f"{title}: memory path broke; no hold or exit was given",
            )


def resolve_adjustments(state: WakeState) -> None:
    """Check each requested exit-plan revision against the book, and bound it.

    A revision moves or clears the stop_loss only. The position's stored
    take_profit replaces whatever the revision said about it.

    Mirrors resolve_exits: same held / unambiguous / still-open / not-a-
    duplicate facts, on a revision instead of a close. The one fact unique to
    a revision — does the proposed threshold survive the same distance bounds
    an entry-time proposal would have to (``bound_exit_conditions``,
    measured against this position's own entry price)? A proposal that fails
    is rejected outright, not silently clamped: the agent already holds this
    position and named a specific number, so substituting a different one
    without saying so would misrepresent what was decided.

    Idempotent, same as resolve_exits: a second run can only add a veto.
    """
    decision = state.decision
    if decision is None or not decision.adjustments:
        return

    # Same restriction as resolve_exits — a research wake does not touch the
    # book. See VETO_ENTRY_WRONG_ROLE's docstring.
    if state.wake_role == "research":
        for item in decision.adjustments:
            item.veto_reason = VETO_ADJUST_WRONG_ROLE
        logger.warning(
            "research-role wake proposed %s adjustment(s) — vetoed, agent_id=%s",
            len(decision.adjustments),
            getattr(state.config, "agent_id", ""),
        )
        return

    by_id, by_condition = _book_index(state)
    seen: set[str] = set()

    for item in decision.adjustments:
        pid = str(item.position_id or "").strip()
        cid = _lower(item.condition_id)
        if state.is_early_flushed(pid, cid):
            continue
        item.veto_reason = ""

        # 1. Same as an exit: has to be a position this agent actually holds.
        position = by_id.get(pid) if pid else by_condition.get(cid)
        if position is None and pid and cid:
            position = by_condition.get(cid)
        if position is None:
            item.veto_reason = VETO_ADJUST_NOT_HELD
            continue

        # 2. Both ids given and they disagree — do not guess which is right.
        if pid and cid and _lower(position.get("condition_id")) != cid:
            item.veto_reason = VETO_ADJUST_ID_MISMATCH
            continue

        if _lower(position.get("status") or "open") != "open":
            item.veto_reason = VETO_ADJUST_ALREADY_CLOSED
            continue

        real_id = str(position.get("position_id") or "").strip() or _lower(
            position.get("condition_id")
        )
        # 3. The same position revised twice in one decision. First wins.
        if real_id and real_id in seen:
            item.veto_reason = VETO_ADJUST_DUPLICATE
            continue

        # 3b. Nothing is added to a position whose operator belief is gone.
        if (
            _held_path_broken(state, real_id, position)
            and _adds_risk(item, position)
            and checks.apply(
                state, item, checks.BROKEN_PATH_REVIEW, VETO_ADJUST_ON_BROKEN_PATH,
                "adjustment clears the stop_loss or raises conviction on a broken-path position",
            )
        ):
            continue

        # 4. The revision has to survive the same wrong-side sanity check an
        # entry-time proposal would (see bound_exit_conditions — no
        # distance clamp, since these are advisory, not mechanically fired).
        # Also catches the degenerate case of a position with no readable
        # entry_price — nothing to measure against.
        try:
            entry_price = float(position["entry_price"])
        except (KeyError, TypeError, ValueError):
            item.veto_reason = VETO_ADJUST_OUT_OF_BOUNDS
            continue
        side = str(position.get("side") or "yes").lower()
        # Only levels the model actually supplied get bounds-checked. A
        # conviction-only revision leaves ``exit_conditions`` absent and has
        # no levels to be out of bounds — vetoing it here would make the
        # thesis unrevisable on any position whose stored plan is empty.
        if item.exit_conditions is not None:
            stops = [r for r in item.exit_conditions if _lower(r.get("type")) != "take_profit"]
            bounded = bound_exit_conditions(stops, entry_price=entry_price, side=side)
            if _exit_conditions_bounds_changed(stops, bounded):
                item.veto_reason = VETO_ADJUST_OUT_OF_BOUNDS
                continue
            item.exit_conditions = stops + [
                dict(r)
                for r in position.get("exit_plan") or []
                if isinstance(r, dict) and _lower(r.get("type")) == "take_profit"
            ]

        seen.add(real_id)
        item.position_id = real_id
        item.condition_id = _lower(position.get("condition_id"))
        item.slug = str(position.get("slug") or "").strip()
        item.question = str(
            position.get("title") or position.get("question") or ""
        ).strip()
        item.side = side
        item.entry_price = entry_price

    vetoed_adjustments = decision.vetoed_adjustments
    if vetoed_adjustments:
        logger.info(
            "loop vetoed %s/%s adjustments agent_id=%s reasons=%s",
            len(vetoed_adjustments),
            len(decision.adjustments),
            getattr(state.config, "agent_id", ""),
            sorted({a.veto_reason for a in vetoed_adjustments}),
        )
