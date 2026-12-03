"""Step 3 of the loop — Decision.

Reads this pass's reasoning and commits to one of three things:

- ``enter`` — one or more markets, each with a side, probabilities, confidence
  and a stake;
- ``skip``  — nothing worth trading, with a concrete reason;
- ``gather`` — go back to Load Context with a stated gap.

When the wake budget is exhausted ``gather`` and ``reason`` are removed from
the schema and the prompt says so, so the loop always ends on a real decision
rather than on a ceiling.

The only thing this step overrides is stake: whatever size the model proposes is
re-derived against a fractional-Kelly ceiling. Everything else is the agent's.
"""
from __future__ import annotations

import logging
from typing import Any

from core.llm import output_contract_block
from formatting.untrusted import neutralize_markup
from orchestrator.loop import prompts, shortlist
from orchestrator.loop.prompts import MAX_ENTRIES_PER_WAKE
from orchestrator.loop.context import (
    _merge_recall_ids,
    build_window,
    memory_tail_blocks,
    render_reasoning_history,
    run_readonly,
)
from orchestrator.loop.llm import complete_json
from orchestrator.loop.state import (
    MAX_MODEL_TEXT_CHARS,
    _compact,
    ACT_ENTER,
    ContextRequest,
    ACT_GATHER,
    ACT_REASON,
    ACT_SKIP,
    Decision,
    MarketEntry,
    PositionAdjustment,
    PositionExit,
    WakeState,
    WorkingState,
    normalize_question,
    parse_held_reviews,
)
from contracts.agent.scoring_policy import (
    DEFAULT_MAX_TOTAL_EXPOSURE_FRACTION,
    KELLY_FRACTION,
    MAX_FRACTION,
)
from orchestrator.agent.scoring import compute_edge_ev, kelly_stake
from orchestrator.loop.grounding import CITED_ID, EVIDENCE_ID

logger = logging.getLogger(__name__)



def audit_citations(state: WakeState, decision: Decision) -> dict[str, Any] | None:
    """Which ev-N ids each entry cites, against what its Decision call saw.

    The producing call is the latest Decision-stage call (a repair counts),
    whose ``context_ref`` ``complete()`` stamped on ``state.last_context_ref``
    when it made the call. It must belong to THIS round. Its ref names the
    window it read, and
    ``state.context_index`` holds that window's ids: rendered in full
    (``inline_ids``, which already includes any recalled item that survived
    the budget) or only as an index line. A recall that was requested but
    evicted is therefore ``indexed_only``, never ``inline``. A cited id the
    call never saw is ``unseen`` (gathered this wake, not in that window) or
    ``unknown`` (no such evidence at all). When no producing row exists for
    this round, the audit says so and sorts nothing rather than borrowing an
    earlier round's window. Audit only: nothing is vetoed here.
    """
    if not decision.entries:
        return None
    ref: dict[str, Any] | None = None
    stamped = (state.audit.last_context_ref or {}).get("decision")
    if isinstance(stamped, dict) and stamped.get("round") == state.round_no:
        ref = dict(stamped.get("ref") or {})

    rows: list[dict[str, Any]] = []
    for entry in decision.entries:
        cited: list[str] = []
        for raw in [*entry.evidence_ids, *EVIDENCE_ID.findall(entry.rationale or "")]:
            evidence_id = str(raw or "").strip().lower()
            if evidence_id and evidence_id not in cited:
                cited.append(evidence_id)
        rows.append({"market": entry.market_ref, "cited": cited})

    if ref is None:
        return {"round": state.round_no, "producing_call": "missing", "entries": rows}

    window_hash = str(ref.get("window_hash") or "")
    windows = (state.audit.context_index or {}).get("windows") or {}
    window = windows.get(window_hash) or {}
    full = {str(i).lower() for i in window.get("inline_ids") or []}
    indexed = {str(i).lower() for i in window.get("indexed_ids") or []}
    for row in rows:
        buckets: dict[str, list[str]] = {"inline": [], "indexed_only": [], "unseen": [], "unknown": []}
        for evidence_id in row["cited"]:
            if evidence_id in full:
                buckets["inline"].append(evidence_id)
            elif evidence_id in indexed:
                buckets["indexed_only"].append(evidence_id)
            elif state.evidence.get(evidence_id) is not None:
                buckets["unseen"].append(evidence_id)
            else:
                buckets["unknown"].append(evidence_id)
        row.update(buckets)
    audit = {
        "round": state.round_no,
        "producing_call": "found",
        "window_hash": window_hash,
        "entries": rows,
    }
    if any(row["unseen"] or row["unknown"] for row in rows):
        logger.info(
            "loop decision cites evidence its call did not see round=%s entries=%s",
            state.round_no,
            [
                {"market": row["market"], "unseen": row["unseen"], "unknown": row["unknown"]}
                for row in rows
                if row["unseen"] or row["unknown"]
            ],
        )
    return audit


def _known_ids(state: WakeState) -> tuple[set[str], set[str]]:
    """``(evidence ids, memory ids)`` that exist in this wake, lowercased."""
    evidence = {item.evidence_id.lower() for item in state.evidence.items}
    memory = state.memory.operator_memory
    known_memory: set[str] = set()
    if memory is not None and getattr(memory, "active", False):
        known_memory = {i.lower() for i in memory.ids} | {
            str(n).lower() for n in (getattr(memory, "node_ids", None) or {}).values()
        }
    return evidence, known_memory


def validate_emitted_ids(state: WakeState, decision: Decision) -> dict[str, Any] | None:
    """Strip the ids a decision invented from its structured fields; record the rest.

    The model emits ids in two kinds of place. Structured lists
    (``entry.evidence_ids``, a ledger row's ``evidence_ids``) are read by code
    downstream, so an id that names nothing in this wake is removed there.
    Prose citations (``[ev-…]``, ``[m-…]``, ``[f-…]``, ``[n-…]`` in a rationale or
    the thesis) stay as written — rewriting the model's words would hide what it
    claimed — and an unknown one is recorded. ``memory_path.fact_ids`` is left
    alone: the memory-scope veto refuses an entry whose path names an unknown
    fact, and stripping it first would change that verdict.

    Returns the round's record, or None when nothing was invented.
    """
    evidence, memory_ids = _known_ids(state)

    def unknown_in(text: str) -> list[str]:
        out: list[str] = []
        for raw in CITED_ID.findall(text or ""):
            cid = raw.lower()
            known = cid in evidence if cid.startswith("ev-") else cid in memory_ids
            if not known and cid not in out:
                out.append(cid)
        return out

    rows: list[dict[str, Any]] = []
    for entry in decision.entries:
        kept = [e for e in entry.evidence_ids if e.lower() in evidence]
        stripped = [e for e in entry.evidence_ids if e.lower() not in evidence]
        entry.evidence_ids = kept
        cited = unknown_in(entry.rationale or "")
        if stripped or cited:
            rows.append(
                {"market": entry.market_ref, "stripped_evidence_ids": stripped, "unknown_citations": cited}
            )
    ledger_stripped: list[str] = []
    for row in decision.working_state.evidence_ledger:
        ids = list(row.get("evidence_ids") or [])
        keep = [i for i in ids if str(i).lower() in evidence]
        ledger_stripped += [i for i in ids if str(i).lower() not in evidence]
        row["evidence_ids"] = keep
    thesis_unknown = unknown_in(decision.working_state.thesis or "")
    if not (rows or ledger_stripped or thesis_unknown):
        return None
    record = {
        "round": state.round_no,
        "entries": rows,
        "ledger_stripped": ledger_stripped,
        "thesis_unknown_citations": thesis_unknown,
    }
    logger.info("loop decision emitted ids this wake never had round=%s %s", state.round_no, record)
    return record


def normalize_gap(gap: str) -> str:
    """Whitespace- and case-insensitive key for a stated gap.

    Deliberately the same normalization the reasoning ledger uses for its
    question key: a reworded gap is a different question, a re-spaced one is not.
    """
    return normalize_question(gap)


def request_already_exhausted(state: WakeState, request: Any = None) -> bool:
    """True when this question has been issued twice already.

    Once is a legitimate follow-up. Twice means the loop asked, gathered, and
    asked again — so nothing it can reach answers it, and a third lap will not
    either. Commit on what is known instead.

    Counts BOTH edges out of the loop. Decision's ``gather`` and Reasoning's
    ``request_context`` share one ledger, because two counters would let a
    question bounce between them forever while each one believed it had asked
    only once.
    """
    if request is not None:
        return state.request_history.count(request.key()) >= 2
    active = state.request
    if active is not None:
        return state.request_history.count(active.key()) >= 2
    if not state.gap:
        return False
    return state.request_history.count(normalize_gap(state.gap)) >= 2


# The loop still calls it by the old name.
gap_already_exhausted = request_already_exhausted


_DECISION_MAX_TOKENS = 2600
# Bounded because each one is a real search, and because a decider that wants
# five more facts before committing has not finished reasoning.
_MAX_VERIFY_QUESTIONS = 2
_MAX_VERIFY_MEMORY = 2
# Same reason as Reasoning's: at effort high a decision used up to 5.6k of 8,192.
_DECISION_THINK_TOKENS = 16000

_ACT_SYNONYMS = {
    "gather": ACT_GATHER,
    "continue": ACT_GATHER,
    "continue_research": ACT_GATHER,
    "more_research": ACT_GATHER,
    "loop": ACT_GATHER,
    # Think again without fetching. Without these synonym rows a model writing
    # "think" falls through to unrecognised -> ACT_SKIP and silently ends the wake.
    "reason": ACT_REASON,
    "think": ACT_REASON,
    "reconsider": ACT_REASON,
    "re_reason": ACT_REASON,
    "rethink": ACT_REASON,
    "enter": ACT_ENTER,
    "enter_position": ACT_ENTER,
    "buy": ACT_ENTER,
    "trade": ACT_ENTER,
    "skip": ACT_SKIP,
    "ignore": ACT_SKIP,
    "ignore_event": ACT_SKIP,
    "abstain": ACT_SKIP,
    "pass": ACT_SKIP,
    # Closing is not an act — it is the "exits" list, read on every act. A model
    # reaching for one of these verbs wants out of something, so route it to
    # skip: close the positions it named and open nothing. Left unmapped, these
    # fell through to "enter" and opened whatever happened to be in "entries".
    "exit": ACT_SKIP,
    "exit_position": ACT_SKIP,
    "close": ACT_SKIP,
    "close_position": ACT_SKIP,
    "sell": ACT_SKIP,
    "reduce": ACT_SKIP,
    "reduce_position": ACT_SKIP,
    "liquidate": ACT_SKIP,
    "unwind": ACT_SKIP,
    "flatten": ACT_SKIP,
    "hold": ACT_SKIP,
    "hold_position": ACT_SKIP,
}


def _reason_available(state: WakeState, *, force_commit: bool) -> bool:
    """Whether "reason" should be offered on this pass.

    Never on a forced pass, and never straight after a reused reasoning block —
    offering it there advertises a guaranteed no-op, since nothing has changed
    for the reasoner to work with.
    """
    if force_commit:
        return False
    return not state.current_record.reasoning_reused


def _blocks(state: WakeState, *, force_commit: bool, budget_cause: str = "") -> list[dict[str, Any]]:
    reason_available = _reason_available(state, force_commit=force_commit)
    static = [
        {
            "text": prompts.decider_system(
                force_commit=force_commit,
                wake_role=state.wake_role,
                reason_available=reason_available,
                budget_cause=budget_cause,
            ),
            "role": "decider_doctrine",
        },
        output_contract_block(
            prompts.decision_response_format(
                force_commit=force_commit,
                wake_role=state.wake_role,
                reason_available=reason_available,
                memory_confined=_memory_confined(state),
            ),
            role="decision_contract",
        ),
    ]
    # The rare final-pass contract is a one-off per wake — do not pay a cache
    # write that is unlikely to be read again. Without a breakpoint the contract
    # block is dropped and the schema travels as response_format, as before.
    blocks = prompts.with_group_breakpoints(
        [prompts.shared_prefix_blocks(state), static], enabled=not force_commit
    )
    # Same as Reasoning: per-wake memory and the window after every breakpoint.
    blocks += memory_tail_blocks(state)
    blocks.append(
        {
            "text": prompts.wrap_block(
                "gathered_evidence",
                f"The evidence it was reasoning over:\n{state.window_text or '(none)'}",
            ),
            "role": "evidence_window",
            "cache": False,
        }
    )
    return blocks


def _user_turn(state: WakeState, *, force_commit: bool, reasoning: str) -> str:
    utc = getattr(state.time_cap, "iso", "")
    parts = [
        f"Current UTC: {utc}",
        "",
        prompts.wake_block(state.wake_facts, nonce=state.untrusted_nonce),
        "",
        prompts.open_book_block(
            state.book.positions,
            marks=state.book.marks,
            bankroll=state.book.bankroll,
            now_ms=state.timing.now_ms,
            compact=state.wake_role == "research",
        ),
        "",
        (
            (
                " Commit now — no further gathering and no more reasoning laps. "
                + (
                    "This reserved worker's act is \"skip\", which carries the "
                    "exits and adjustments you write."
                    if state.wake_role == "book"
                    else "Commit to \"enter\" or \"skip\"."
                )
            )
            if force_commit
            else " You may still gather or send the loop back for reasoning."
        ),
        "",
        prompts.wrap_block(
            "working_state", "Working state you carried in:\n" + state.working.render()
        ),
    ]
    decision_ids = state.markets.decision_board or list(state.markets.shortlist)
    board = prompts.shortlist_block(
        state.markets.rows,
        decision_ids,
        priced=state.markets.priced_ids,
        rejected_summary=shortlist.summarize(state.markets.rejected_markets),
        title=(
            f"Decision board — the {len(decision_ids)} market(s) Reasoning "
            "forwarded for you to choose between:"
        ),
    )
    if board:
        parts += ["", board]
    degraded = prompts.degradations_block(state)
    if degraded:
        parts += ["", degraded]
    capabilities = prompts.stage_capability_block(state)
    if capabilities:
        parts += ["", capabilities]
    history = render_reasoning_history(state)
    # Model-written prose that quotes third-party text: neutralised like any
    # other text rendered into a tagged block.
    parts += [
        "",
        prompts.wrap_block(
            "pass_reasoning", "This pass's reasoning:\n" + neutralize_markup(reasoning)
        ),
    ]
    if history and len(state.reasoning_blocks) > 1:
        parts += ["", "Structured carryover from earlier passes:", history]
    parts += ["", "Now decide. Rewrite working_state, then commit."]
    appendix = prompts.runtime_prompt_appendix(
        state.config,
        active_rules=state.active_rules,
        bankroll=state.book.bankroll,
    )
    if appendix:
        parts += ["", appendix]
    return "\n".join(parts)


def clamp_stake(
    entry: MarketEntry,
    config: Any,
    *,
    equity_usd: float,
    available_usd: float,
    committed_usd: float | None = None,
) -> None:
    """Cap the agent's proposed stake at what it can afford, three times.

    Three independent ceilings, the smallest of which wins:

    - **Kelly against equity.** Fractional Kelly on the agent's own numbers,
      capped at ``max_stake_fraction`` of equity (starting capital less net
      realized losses; profit never raises it). This is the "how much *should* I risk" ceiling.
    - **Free cash.** Capital already committed to open positions cannot be
      spent again. This is the "how much *can* I risk" ceiling.
    - **Total exposure.** ``max_total_exposure_fraction`` of equity is the most
      that may be committed across ALL open positions. Applied only when
      ``committed_usd`` is passed; the room left is what a new stake can draw on.

    ``equity_usd`` and ``available_usd`` are required keyword arguments with no
    defaults on purpose: a default bankroll here is exactly how an agent ends
    up silently sizing against a constant nobody noticed was stale.

    ``stake_clamp_reason`` records which ceiling bit, so the audit can say why
    a stake shrank — and so the veto layer can tell "no real edge" apart from
    "no money left", which are very different statements about the agent.
    """
    policy = getattr(config, "scoring_policy", None)
    # Fall back to the same constants a freshly created agent defaults to. A
    # literal here silently gives a policy-less agent a different cap from every
    # configured one the moment the default moves.
    # Absent falls back to the default; a configured 0.0 means 0.0. ``or`` turned
    # "do not trade" into the default cap — the one direction a risk knob must
    # never fail.
    _kf = getattr(policy, "kelly_fraction", None)
    _mf = getattr(policy, "max_stake_fraction", None)
    kelly_fraction = KELLY_FRACTION if _kf is None else float(_kf)
    max_fraction = MAX_FRACTION if _mf is None else float(_mf)
    _tf = getattr(policy, "max_total_exposure_fraction", None)
    exposure_fraction = (
        DEFAULT_MAX_TOTAL_EXPOSURE_FRACTION if _tf is None else float(_tf)
    )
    # A caller may hand in negative equity.
    # Floor it: a negative bankroll would otherwise flow through Kelly into a
    # negative stake, which downstream reads as "no stake given" and
    # substitutes a flat default — a phantom position out of a bankrupt agent.
    equity = max(0.0, float(equity_usd))
    cash = max(0.0, float(available_usd))
    hard_cap = equity * max_fraction

    ceiling: float | None = None
    if entry.estimated_probability is not None and entry.market_probability is not None:
        # Both probabilities describe the side actually being bet — see
        # _fill_metrics, which converts the server's YES price into that same
        # side before either of these fields is used for anything.
        ceiling = kelly_stake(
            estimated_prob=entry.estimated_probability,
            market_implied_prob=entry.market_probability,
            confidence=entry.confidence if entry.confidence is not None else 0.6,
            bankroll=equity,
            kelly_fraction=kelly_fraction,
            max_fraction=max_fraction,
        )
    if ceiling is None:
        # No usable probability pair, so Kelly was never consulted. Falling back
        # to ``hard_cap`` here handed the entry the FULL max_stake_fraction of
        # equity — the largest position the agent can take — precisely when it
        # had said nothing about how likely the outcome was. That is the one
        # case where the arithmetic cannot answer, so the answer is zero: an
        # unsized entry is dropped as no_sizeable_edge rather than maximised.
        # Not a judgement about the edge; there is no edge to judge.
        ceiling = 0.0
    ceiling = max(0.0, min(float(ceiling), hard_cap))

    reason = "kelly"
    # The operator's own size cap on this trade's memory path ("size 1% max"),
    # stamped by ``_attach_memory_hops``. It can only lower the Kelly ceiling.
    cap = getattr(entry, "memory_size_cap", None)
    if cap is not None and _operator_cap_on():
        cap_usd = equity * float(cap)
        if cap_usd < ceiling:
            ceiling = cap_usd
            reason = "operator_cap"
    if cash < ceiling:
        ceiling = cash
        reason = "capital"
    elif equity <= 0.0 or cash <= 0.0:
        # Nothing left to bet with. That is a fact about the balance, not a
        # judgement about the edge, and the veto layer must not confuse them.
        reason = "capital"
    if committed_usd is not None:
        # The whole book, not one entry: what is already committed (past wakes
        # plus entries funded earlier in this one) counts against the ceiling.
        room = max(0.0, equity * exposure_fraction - max(0.0, float(committed_usd)))
        if room < ceiling:
            ceiling = room
            reason = "exposure_cap"

    # Always clamp from the model's ORIGINAL proposal, never from a previous
    # clamp's output, or the second sizing pass under the commit lock becomes a
    # one-way ratchet: a stake cut to $5 against a stale bankroll can never be
    # restored to the $50 the refreshed bankroll and Kelly both allow.
    proposed = entry.proposed_stake_usd
    if proposed is None:
        proposed = entry.stake_usd
    entry.stake_clamped_from = None
    entry.stake_clamp_reason = ""
    floor = entry.venue_minimum_stake_usd
    # Raise only a positive proposal whose risk, cash and exposure ceilings
    # already permit a viable order. Never increase the risk ceiling itself. An
    # unknown floor raises nothing: that entry is vetoed, not sized on a guess.
    if (
        floor is not None
        and proposed is not None
        and 0 < proposed < floor
        and ceiling >= floor
    ):
        entry.stake_clamped_from = float(proposed)
        entry.stake_usd = floor
        entry.stake_clamp_reason = "venue_minimum"
        return
    if proposed is None or proposed <= 0:
        entry.stake_usd = round(ceiling, 2)
        entry.stake_clamp_reason = reason
        return
    if proposed > ceiling:
        entry.stake_clamped_from = round(float(proposed), 2)
        entry.stake_usd = round(ceiling, 2)
        entry.stake_clamp_reason = reason
    else:
        entry.stake_usd = round(float(proposed), 2)


def _operator_cap_on() -> bool:
    from orchestrator.loop import checks

    return checks.check_mode(checks.OPERATOR_RULE_CAP) == "on"


def memory_size_cap(memory: Any, scope: Any, node: Any) -> float | None:
    """The tightest ``size_cap_fraction`` among the operator's rules on the
    entity and on every entity its path passes through, or None."""
    from orchestrator.loop.memory_scope import scope_index

    if memory is None or scope is None or node is None:
        return None
    index = scope_index(memory)
    on_path = {node.uuid}
    for fact_id in node.path:
        fact = index.by_fact_id.get(fact_id)
        if fact is not None:
            on_path |= {fact.source, fact.target}
    caps: list[float] = []
    for uuid in on_path:
        for rule_id in (getattr(scope, "rules", None) or {}).get(uuid) or []:
            fact = index.by_fact_id.get(rule_id)
            raw = fact.attributes.get("size_cap_fraction") if fact is not None else None
            try:
                value = float(raw) if raw is not None else None
            except (TypeError, ValueError):
                value = None
            if value is not None and 0.0 < value <= 1.0:
                caps.append(value)
    return min(caps) if caps else None


def size_entries(entries: list[MarketEntry], config: Any, *, bankroll: Any) -> None:
    """Size every entry, spending down one shared pot as we go.

    Entries are funded in the order the model listed them. That order is the
    agent's own stated preference — it was told to put its best idea first —
    and it is explainable in the audit, which orderings by confidence or edge
    are not. Each award reduces what the next entry can draw on, so N entries
    in one wake cannot collectively overspend a bankroll that would have
    covered any one of them.
    """
    remaining = bankroll
    for entry in entries:
        clamp_stake(
            entry,
            config,
            equity_usd=remaining.equity_usd,
            available_usd=remaining.available_usd,
            committed_usd=remaining.committed_usd,
        )
        _scale_for_memory_hop(entry)
        floor = entry.venue_minimum_stake_usd
        if entry.stake_usd and floor is not None and entry.stake_usd >= floor:
            remaining = remaining.spend(entry.stake_usd)


def _scale_for_memory_hop(entry: MarketEntry) -> None:
    """A market further out on the memory scope is more inference: size it down.

    Applied after the Kelly and capital ceilings, from the proposal, so the
    second sizing pass under the commit lock lands on the same number.
    """
    from orchestrator.loop.memory_scope import HOP_STAKE_MULTIPLIER

    # An entry outside memory has no hop to scale by: it is sized as proposed.
    if not entry.stake_usd or entry.outside_memory or entry.memory_hop is None:
        return
    factor, reason = HOP_STAKE_MULTIPLIER.get(int(entry.memory_hop), 1.0), "memory_hop"
    if factor >= 1.0:
        return
    scaled = round(float(entry.stake_usd) * factor, 2)
    # The scale is a discount on conviction, not a reason to drop a viable
    # order: a stake the venue would accept is never cut below its minimum, or
    # on a small bankroll a deep-hop entry halves to under the venue minimum and
    # is vetoed. A stake already under the minimum, or an entry whose minimum
    # is unknown, is left to the veto layer as before.
    floor = entry.venue_minimum_stake_usd
    if floor is not None and float(entry.stake_usd) >= floor:
        scaled = max(scaled, floor)
    if scaled < entry.stake_usd:
        if entry.stake_clamped_from is None:
            entry.stake_clamped_from = round(float(entry.stake_usd), 2)
        entry.stake_usd = scaled
        entry.stake_clamp_reason = entry.stake_clamp_reason or reason


def _memory_confined(state: WakeState) -> bool:
    """Whether the decision schema demands a memory path: unless the wake is held
    to memory at a medium or high temperature, where an entry may stand outside it."""
    from orchestrator.loop import memory_scope

    return not (state.memory.memory_scope_enforced and not memory_scope.confined(state))


def _attach_memory_hops(state: WakeState, entries: list[MarketEntry]) -> None:
    """Stamp each entry with the hop of the scope entity it cites, for sizing.

    The path also records the node's and facts' uuids: short ids can lengthen
    when a later teaching adds a colliding entity, and a held position's path
    is re-checked on every book wake against the memory as it is then.
    """
    scope = state.memory.memory_scope
    memory = state.memory.operator_memory
    by_id = {fact.id: fact.uuid for fact in getattr(memory, "facts", None) or []}
    from orchestrator.loop import memory_scope
    from orchestrator.loop.vetoes import scope_outside_reason

    # Only above low can an entry outside memory survive to be sized; a low
    # one is refused, so marking it would only change a stake nobody books.
    loose = bool(state.memory.memory_scope_enforced) and not memory_scope.confined(state)
    for entry in entries:
        path = entry.memory_path or {}
        node = scope.by_short_id(path.get("scope_node")) if scope is not None else None
        if loose:
            refs = {r for r in (str(entry.condition_id or "").lower(), str(entry.slug or "").lower()) if r}
            market = next((state.markets.rows[r] for r in refs if r in state.markets.rows), None)
            entry.outside_memory = bool(
                state.memory.memory_outside
                or scope_outside_reason(state, entry, market, refs)
            )
        entry.memory_hop = node.hop if node is not None else None
        entry.memory_size_cap = memory_size_cap(memory, scope, node)
        if node is not None:
            entry.memory_path = {
                **path,
                "node_uuid": node.uuid,
                "fact_uuids": [by_id[f] for f in path.get("fact_ids") or [] if f in by_id],
                "hop": node.hop,
                **_belief_limits(memory, node),
            }


def _belief_limits(memory: Any, node: Any) -> dict[str, Any]:
    """The operator's own break conditions and time window on this entry's path.

    ``invalidation`` ("invalidated if …") and ``horizon`` are copied onto the
    booked memory path as words, so the position carries them: a book wake
    reads what would make its operator drop the view, not only whether the
    path still exists. Bounded, and only what the operator stated.
    """
    from orchestrator.loop.memory_scope import scope_index

    index = scope_index(memory)
    invalidation: list[str] = []
    horizon: list[str] = []
    for fact_id in getattr(node, "path", ()) or ():
        fact = index.by_fact_id.get(fact_id)
        if fact is None:
            continue
        for key, bucket in (("invalidation", invalidation), ("horizon", horizon)):
            text = " ".join(str(fact.attributes.get(key) or "").split())[:200]
            if text and text not in bucket:
                bucket.append(text)
    out: dict[str, Any] = {}
    if invalidation:
        out["invalidation"] = invalidation[:4]
    if horizon:
        out["horizon"] = horizon[:4]
    return out


def _fill_metrics(entry: MarketEntry, state: WakeState) -> None:
    """Attach edge/EV, and ground the market price in what tools returned.

    ``estimated_probability`` and ``market_probability`` both describe the
    probability of the side actually being bet (``entry.side``), never
    unconditionally YES — see the "estimated_probability" doctrine in
    prompts.py. Once both numbers describe the same outcome, edge is just
    p − m — no sign-flipping needed anywhere else.

    ``market_probability`` is the chosen side's ASK — what the order would
    pay (``yes_ask`` for YES, ``no_ask`` for NO), the same price paper books
    the fill at. Never the mid: a mid of 0.29 over an ask of 0.53 shows an
    edge a buyer cannot get, and Kelly sized it as if it could. A side with no
    ask gets no market probability at all — it sizes to nothing here and the
    veto layer refuses it as ``no_offer``.

    A price the server gave us always beats a price the model wrote down.
    """
    from contracts.markets import executable_yes_price

    # Try both keys, the way the veto layer does. Resolving only the first
    # non-empty one meant an entry with a wrong condition_id but a valid slug
    # found nothing here — and then passed every veto, because vetoes.py DOES
    # try both — so it committed carrying the model's own market_probability.
    # That is precisely the case the docstring above promises cannot happen.
    market = next(
        (
            state.markets.rows[key]
            for key in (
                str(entry.condition_id or "").strip().lower(),
                str(entry.slug or "").strip().lower(),
            )
            if key and key in state.markets.rows
        ),
        None,
    )
    if market:
        yes_price = executable_yes_price(market, entry.side)
        from contracts.agent.config import normalize_trading_mode
        from orchestrator.trading.decision_sizing import entry_minimum_stake

        entry.venue_minimum_stake_usd, _ = entry_minimum_stake(
            market,
            entry.side,
            entry.max_entry_price,
            live=normalize_trading_mode(getattr(state.config, "trading_mode", "paper")) == "live",
        )
        if yes_price is None:
            entry.market_probability = None
        else:
            entry.market_probability = (
                yes_price if entry.side == "YES" else round(1.0 - yes_price, 6)
            )
        if not entry.question:
            entry.question = str(market.get("question") or market.get("title") or "").strip()
        # OVERWRITE, not fill-when-blank. The row was resolved by matching one of
        # the model's own refs, so it is authoritative for both. A model that
        # abbreviates a 66-char condition_id but names the slug correctly used to
        # keep the truncated id and carry it all the way to commit, where a
        # lookup on it found nothing and the position was silently never opened.
        resolved_cid = str(
            market.get("conditionId") or market.get("condition_id") or ""
        ).strip()
        if resolved_cid:
            entry.condition_id = resolved_cid
        resolved_slug = str(market.get("slug") or market.get("market_slug") or "").strip()
        if resolved_slug:
            entry.slug = resolved_slug

    edge, ev_per_share, ev_per_dollar = compute_edge_ev(
        entry.estimated_probability, entry.market_probability
    )
    entry.edge = edge
    entry.ev_per_share = ev_per_share
    entry.ev_per_dollar = ev_per_dollar


def _parse(raw: dict[str, Any], *, force_commit: bool, wake_role: str = "unified") -> Decision:
    act_raw = str(raw.get("act") or raw.get("action") or "").strip().lower()
    act = _ACT_SYNONYMS.get(act_raw, "")
    unrecognised = ""
    if act in (ACT_GATHER, ACT_REASON) and force_commit:
        # A recognised verb, overridden deliberately: the model ignored the
        # final-pass instruction, but proposing markets is still an enter.
        act = ACT_ENTER if raw.get("entries") else ACT_SKIP
    elif not act:
        # An act we do not recognise must NEVER be read as an entry. Opening a
        # position is the one irreversible thing here, and inferring it from a
        # verb we failed to understand is how "exit" used to open trades.
        unrecognised = act_raw or "(missing)"
        act = ACT_SKIP

    entries: list[MarketEntry] = []
    entries_dropped: list[str] = []
    entries_duplicate: list[str] = []
    if act == ACT_ENTER:
        seen_refs: set[str] = set()
        for row in raw.get("entries") or []:
            entry = MarketEntry.parse(row)
            if entry is None:
                continue
            # One entry per market: a second one is the same intent twice, and
            # would mint a duplicate operation id that fails the whole commit.
            ref = entry.market_ref.strip().lower()
            if ref in seen_refs:
                entries_duplicate.append(entry.market_ref)
                continue
            seen_refs.add(ref)
            entries.append(entry)
        if not entries:
            act = ACT_SKIP
        elif len(entries) > MAX_ENTRIES_PER_WAKE:
            # The schema says maxItems and the doctrine argues for fewer, but
            # ``decision_response_format`` emits a NON-STRICT json_schema, so
            # the provider treats array bounds as a hint. This is the layer that
            # actually holds. Keep the model's own ordering — it was told to put
            # its best idea first, and that is the only ranking the audit can
            # explain.
            for extra in entries[MAX_ENTRIES_PER_WAKE:]:
                entries_dropped.append(extra.market_ref)
            entries = entries[:MAX_ENTRIES_PER_WAKE]

    # Exits are parsed independently of ``act`` and of the demotion above: a
    # skip may still close, and an "enter" whose entries were all unparseable
    # must not drop the closes it also asked for. Gather/reason drop them for
    # research and unified (those acts commit nothing). The reserved book
    # worker may flush a close or revision on gather so in-flight research
    # can continue after the book update.
    exits: list[PositionExit] = []
    exits_dropped = 0
    if act in (ACT_GATHER, ACT_REASON) and wake_role != "book":
        exits_dropped = len(raw.get("exits") or [])
    else:
        for row in raw.get("exits") or []:
            parsed_exit = PositionExit.parse(row)
            if parsed_exit is not None:
                exits.append(parsed_exit)

    # Same independence as exits: a revision to a held position is not an
    # ``act`` either, so it is read on every pass except gather — unless this
    # is the book worker, which may flush a revision and keep gathering.
    adjustments: list[PositionAdjustment] = []
    adjustments_dropped = 0
    if act in (ACT_GATHER, ACT_REASON) and wake_role != "book":
        adjustments_dropped = len(raw.get("adjustments") or [])
    else:
        for row in raw.get("adjustments") or []:
            parsed_adjustment = PositionAdjustment.parse(row)
            if parsed_adjustment is not None:
                adjustments.append(parsed_adjustment)

    skip_reason = str(raw.get("skip_reason") or "").strip()
    if entries_dropped:
        logger.warning(
            "loop dropped %s entr(y/ies) over the per-wake cap of %s: %s",
            len(entries_dropped),
            MAX_ENTRIES_PER_WAKE,
            ", ".join(entries_dropped),
        )
    if entries_duplicate:
        logger.warning(
            "loop dropped %s duplicate entr(y/ies): %s",
            len(entries_duplicate),
            ", ".join(entries_duplicate),
        )
        entries_dropped.extend(entries_duplicate)
    if unrecognised:
        note = f"unrecognised act {unrecognised!r} — read as skip"
        skip_reason = f"{skip_reason} ({note})" if skip_reason else note
        logger.warning("loop decision unrecognised act=%r", unrecognised)
    if exits_dropped:
        logger.info("loop dropped %s exit(s) on a gather pass", exits_dropped)
    if adjustments_dropped:
        logger.info(
            "loop dropped %s adjustment(s) on a gather pass", adjustments_dropped
        )

    return Decision(
        act=act,
        gap=_compact(raw.get("gap"), limit=MAX_MODEL_TEXT_CHARS),
        entries=entries,
        exits=exits,
        adjustments=adjustments,
        held_reviews=parse_held_reviews(raw.get("held_reviews")),
        skip_reason=_compact(skip_reason, limit=MAX_MODEL_TEXT_CHARS),
        summary=_compact(raw.get("summary"), limit=MAX_MODEL_TEXT_CHARS),
        working_state=WorkingState.parse(raw.get("working_state")),
        raw=dict(raw),
        entries_dropped=entries_dropped,
    )


def _verification_calls(state: WakeState, parsed: dict[str, Any]) -> list[dict[str, Any]]:
    """Turn Decision's named verification set into calls, refusing the rest.

    ``verify_markets`` is restricted to markets already under consideration.
    Grounding alone is a weaker claim: ``get_market_snapshot`` will accept any
    id some tool returned this wake, which after a wide discovery sweep is
    forty of them. This is a freshness check on what it is about to bet on, not
    a second search, and a refused id is recorded so the refusal is visible.
    """
    calls: list[dict[str, Any]] = []
    record = state.current_record

    considered = {
        str(c or "").strip().lower()
        for c in (state.markets.decision_board or list(state.markets.shortlist))
    }
    for row in state.working.candidate_markets or []:
        if isinstance(row, dict):
            for key in ("condition_id", "slug"):
                value = str(row.get(key) or "").strip().lower()
                if value:
                    considered.add(value)
    for entry in parsed.get("entries") or []:
        if isinstance(entry, dict):
            for key in ("condition_id", "slug"):
                value = str(entry.get(key) or "").strip().lower()
                if value:
                    considered.add(value)

    for raw_id in parsed.get("verify_markets") or []:
        cid = str(raw_id or "").strip()
        if not cid:
            continue
        if cid.lower() not in considered:
            record.skipped_calls.append(
                {
                    "tool": "get_market_snapshot",
                    "arguments": {"condition_id": cid},
                    "reason": "not_a_candidate",
                }
            )
            continue
        calls.append({"tool": "get_market_snapshot", "arguments": {"condition_id": cid}})

    questions = [
        str(q or "").strip() for q in (parsed.get("verify_questions") or []) if str(q or "").strip()
    ][:_MAX_VERIFY_QUESTIONS]
    if questions and "websearch" in state.allowed_tools:
        # Blocking, not backgrounded. run_readonly awaits it; a task the second
        # look never waits for is a search that may as well not have run.
        calls.append({"tool": "websearch", "arguments": {"queries": questions}})

    memory_queries = [
        str(q or "").strip() for q in (parsed.get("verify_memory") or []) if str(q or "").strip()
    ][:_MAX_VERIFY_MEMORY]
    if memory_queries and state.memory.memory_enabled and not state.memory.memory_graph_empty:
        for query in memory_queries:
            calls.append({"tool": "search_memory_graph", "arguments": {"query": query}})

    return calls


async def _reprice_entry_markets(state: WakeState, decision: Decision) -> None:
    """Refresh the price of every market about to be opened. No model call.

    Deliberately NOT part of the verification round above. That round exists to
    give the decider another look at something it asked about, and it costs a
    second structured call. This costs one cheap snapshot per entry and buys a
    different thing: the guarantee that the number persisted as ``entry_price``
    is current, whether or not the model thought to check.

    The refreshed row lands in ``state.markets``, so ``_fill_metrics`` below
    reads it and ``VETO_STALE_PRICE`` can compare it against the price the
    thesis was formed at.
    """
    if not decision.entries or "get_market_snapshot" not in state.allowed_tools:
        return
    calls: list[dict[str, Any]] = []
    seen: set[str] = set()
    for entry in decision.entries:
        cid = str(entry.condition_id or entry.slug or "").strip()
        key = cid.lower()
        if not cid or key in seen:
            continue
        seen.add(key)
        calls.append({"tool": "get_market_snapshot", "arguments": {"condition_id": cid}})
    if calls:
        await run_readonly(state, state.current_record, calls, stage="decision_reprice")


async def decide(
    state: WakeState, *, force_commit: bool, budget_cause: str = ""
) -> Decision:
    """Run one Decision step."""
    reasoning = state.reasoning_blocks[-1] if state.reasoning_blocks else ""
    blocks = _blocks(state, force_commit=force_commit, budget_cause=budget_cause)
    turn = [
        {
            "role": "user",
            "content": _user_turn(state, force_commit=force_commit, reasoning=reasoning),
        }
    ]
    response_format = prompts.decision_response_format(
        force_commit=force_commit,
        wake_role=state.wake_role,
        reason_available=_reason_available(state, force_commit=force_commit),
        memory_confined=_memory_confined(state),
    )
    parsed, raw_text, ok = await complete_json(
        state,
        system_blocks=blocks,
        messages=turn,
        max_tokens=_DECISION_MAX_TOKENS,
        reasoning_max_tokens=_DECISION_THINK_TOKENS,
        response_format=response_format,
        required_key="act",
        label="decision",
        window_in_prompt=True,
    )

    # One verification round, then commit.
    #
    # It does three things that used to be one: re-open evidence that reached
    # the decider as an index line, re-price the markets it is actually about
    # to bet on, and check the operator's memory and the open web for anything
    # that contradicts the thesis. All of it is a single extra look, bounded
    # exactly like the JSON repair retry and for the same reason — an unbounded
    # re-read loop is a way to spend a wake without deciding anything.
    #
    # The tools run through the shared executor in read-only mode, so a
    # freshness check can correct a stale price but cannot make a market
    # enterable that discovery never found.
    wanted = [str(r) for r in (parsed.get("recall") or []) if str(r or "").strip()]
    verify_calls = _verification_calls(state, parsed)
    if (
        (wanted or verify_calls)
        and not state.current_record.decision_verified
        # The checks and the re-ask both run only while the commit reserve
        # stays whole. Unchecked, a verification on a forced pass spent the
        # reserve and the wake ended at the hard limit as a skip.
        and state.budget.can_afford(llm=2, tools=len(verify_calls))
    ):
        record_pass = state.current_record
        record_pass.decision_verified = True
        evidence_before = len(state.evidence.items)
        if verify_calls:
            await run_readonly(state, record_pass, verify_calls, stage="decision_verify")
            logger.info(
                "loop decision verified %s call(s) round=%s",
                len(verify_calls),
                state.round_no,
            )
        record_pass.decision_recalled_ids = wanted
        merged = _merge_recall_ids(record_pass.recalled_ids, wanted)
        state.window_text, record_pass.window = build_window(
            state, recalled_ids=merged
        )
        record_pass.recalled_ids = merged
        if wanted:
            logger.info(
                "loop decision recalled %s id(s) round=%s", len(wanted), state.round_no
            )
        # Re-ask only when the look changed what Decision would read: new
        # evidence landed, or it re-opened ids. A check that found nothing new
        # does not earn a second full Decision call.
        changed = bool(wanted) or len(state.evidence.items) > evidence_before
    else:
        changed = False
    if changed:
        parsed, raw_text, ok = await complete_json(
            state,
            system_blocks=_blocks(
                state, force_commit=force_commit, budget_cause=budget_cause
            ),
            messages=[
                {
                    "role": "user",
                    "content": _user_turn(
                        state, force_commit=force_commit, reasoning=reasoning
                    ),
                }
            ],
            max_tokens=_DECISION_MAX_TOKENS,
            reasoning_max_tokens=_DECISION_THINK_TOKENS,
            response_format=prompts.decision_response_format(
                force_commit=force_commit,
                wake_role=state.wake_role,
                reason_available=_reason_available(state, force_commit=force_commit),
                memory_confined=_memory_confined(state),
            ),
            required_key="act",
            label="decision",
            window_in_prompt=True,
        )

    if not ok and not parsed:
        # Nothing usable even after the repair retry. Skipping is the only
        # honest outcome — an entry must never be invented from a parse failure.
        logger.warning(
            "loop decision unparseable agent_id=%s round=%s preview=%s",
            getattr(state.config, "agent_id", ""),
            state.round_no,
            (raw_text or "")[:200],
        )
        decision = Decision(
            act=ACT_SKIP,
            skip_reason="decision_unparseable",
            summary="The decision step did not return a usable decision.",
            working_state=state.working,
            parse_failed=True,
        )
    else:
        decision = _parse(
            parsed, force_commit=force_commit, wake_role=state.wake_role
        )

    # The working state the agent just wrote replaces the one it carried in —
    # unless it wrote nothing, in which case keep what we had rather than
    # forgetting the wake. A missing reasoning ledger means the model omitted
    # that optional key, not that earlier conclusions became invalid, so retain
    # it. An explicit [] is still honored as a deliberate reset.
    if not decision.working_state.is_empty():
        raw_working = parsed.get("working_state") if isinstance(parsed, dict) else None
        if (
            isinstance(raw_working, dict)
            and "reasoning_ledger" not in raw_working
            and state.working.reasoning_ledger
        ):
            decision.working_state.reasoning_ledger = [
                {
                    "question": row["question"],
                    "conclusion": row["conclusion"],
                    "evidence_ids": list(row.get("evidence_ids") or []),
                }
                for row in state.working.reasoning_ledger
            ]
        state.working = decision.working_state
    else:
        decision.working_state = state.working

    # Bind each ledger row to the prose that produced it, so rs-N can be
    # re-opened later the way ev-N is.
    for row in state.working.reasoning_ledger:
        row_id = str(row.get("id") or "")
        if row_id and reasoning:
            state.reasoning_by_id.setdefault(row_id, reasoning)

    await _reprice_entry_markets(state, decision)
    for entry in decision.entries:
        _fill_metrics(entry, state)
    _attach_memory_hops(state, decision.entries)
    size_entries(decision.entries, state.config, bankroll=state.book.bankroll)

    if decision.act == ACT_GATHER and not decision.gap:
        decision.gap = "unspecified — the decision step asked for more context without saying what"

    citations = audit_citations(state, decision)
    if citations is not None:
        state.audit.citation_audit.append(citations)
    dropped = validate_emitted_ids(state, decision)
    if dropped is not None:
        state.audit.dropped_ids.append(dropped)

    state.decision = decision
    if decision.act == ACT_GATHER:
        # Decision's gather is a ContextRequest like any other. It may send one
        # explicitly; a bare gap string is promoted to the minimum viable
        # request so both edges land in the same channel and the same ledger.
        request = ContextRequest.parse(
            decision.raw.get("context_request"), origin="decision"
        ) or ContextRequest.parse(
            {"description": decision.gap, "purpose": "resolve_fact"}, origin="decision"
        )
        state.request = request
        state.gap = request.description if request else decision.gap
        if request is not None:
            state.request_history.append(request.key())
    else:
        state.request = None
        state.gap = ""
    record = state.current_record
    record.decision = decision.to_dict()
    record.forced_commit = force_commit
    return decision
