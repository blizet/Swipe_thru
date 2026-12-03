"""Build high-level execution intents from an already-vetted wake decision.

One shape for both modes. The control plane books every operation: a live
intent is queued for the venue, a paper intent is booked on arrival. Nothing
here prices a fill, sizes shares, charges a cost or computes P&L.
"""
from __future__ import annotations

from dataclasses import dataclass

import hashlib
import logging
import uuid
from typing import TYPE_CHECKING, Any

# Re-exported: the one reader sizing (loop.decision) and booking (below) share.
from contracts.markets import executable_yes_price, held_side_price, optional_float
from contracts.runtime.orders import OrderIntentV1

if TYPE_CHECKING:
    from orchestrator.loop.state import WakeState

logger = logging.getLogger(__name__)


def _operation_id(event_id: str, kind: str, reference: str) -> str:
    digest = hashlib.sha256(f"{event_id}:{kind}:{reference}".encode()).hexdigest()[:20]
    return f"{kind}-{digest}"


def _booked_memory_path(entry: Any) -> dict[str, Any]:
    """The memory path booked with the position.

    An entry a medium or high memory temperature let through outside memory is
    booked as such, not with whatever path it named: a book wake then knows it
    was opened outside memory on purpose and does not treat it as broken.
    """
    grounding = getattr(entry, "memory_grounding", None) or {}
    if grounding and not grounding.get("in_memory", True):
        return {
            "outside_memory": True,
            "outside_reason": str(grounding.get("outside_reason") or ""),
            "temperature": str(grounding.get("temperature") or ""),
        }
    return dict(getattr(entry, "memory_path", None) or {})


def _entry_operation(event_id: str, entry: Any) -> dict[str, Any] | None:
    condition_id = str(getattr(entry, "condition_id", "") or "").strip()
    stake = getattr(entry, "stake_usd", None)
    try:
        stake_usd = float(stake)
    except (TypeError, ValueError):
        return None
    if not condition_id or stake_usd <= 0:
        return None
    return {
        "operation_id": _operation_id(event_id, "enter", condition_id),
        "kind": "enter",
        "condition_id": condition_id,
        "side": "NO" if str(getattr(entry, "side", "YES")).upper() == "NO" else "YES",
        "stake_usd": stake_usd,
        "max_entry_price": getattr(entry, "max_entry_price", None),
        "exit_conditions": list(getattr(entry, "exit_conditions", None) or []),
        "rationale": str(getattr(entry, "rationale", "") or ""),
        "confidence": getattr(entry, "confidence", None),
        "estimated_probability": getattr(entry, "estimated_probability", None),
        "evidence_ids": list(getattr(entry, "evidence_ids", None) or []),
        "question": str(getattr(entry, "question", "") or ""),
        "slug": str(getattr(entry, "slug", "") or ""),
        # The memory entity and path this entry was scoped by, booked with the
        # position so each book wake can re-check it against current memory.
        "memory_path": _booked_memory_path(entry),
    }


def _with_venue_terms(state: WakeState, entry: Any, operation: dict[str, Any]) -> bool:
    """Attach the market's own minimum order size and fee to an entry operation.

    The control plane re-checks the stake against these before it queues or books
    anything. There is no fallback: a market that did not state them could not
    have passed the veto, so False here means a veto is missing.
    """
    from orchestrator.loop.record import _resolve_market
    from orchestrator.trading.decision_sizing import venue_terms

    terms = venue_terms(_resolve_market(state, entry.condition_id, entry.slug))
    if terms is None:
        return False
    operation.update(terms)
    return True


def _paper_entry_fields(state: WakeState, entry: Any, operation: dict[str, Any]) -> bool:
    """Add what a paper booking needs to an entry op. False when unfillable.

    The paper fill is the chosen side's ask at commit, in YES terms — where a
    real order would fill, and the price the entry was sized against. The
    agent's exit levels are bounded against it here; the control plane books
    both as given. A position_id is minted so the run's decision record can
    name the position the control plane will open.

    Two refusals mirror what a live order could not do. No ask on the side
    means nothing to buy, and the mid is never booked in its place. An ask
    above the entry's own ``max_entry_price`` (held-side terms, the field's
    contract) is past the limit the order would carry.
    """
    from orchestrator.loop.record import _resolve_market
    from orchestrator.loop.vetoes import bound_exit_conditions

    market = _resolve_market(state, entry.condition_id, entry.slug)
    side = "no" if operation["side"] == "NO" else "yes"
    entry_price = executable_yes_price(market, side) if market else None
    if entry_price is None:
        return False
    limit = optional_float(getattr(entry, "max_entry_price", None))
    if limit is not None and round(held_side_price(entry_price, side), 6) > limit:
        return False
    if not _with_venue_terms(state, entry, operation):
        return False
    raw_tags = market.get("tagsList")
    operation.update(
        {
            "position_id": f"sim-{uuid.uuid4().hex[:12]}",
            "entry_price": entry_price,
            # Empty is a real answer: no early exit, ride to resolution.
            "exit_conditions": bound_exit_conditions(
                entry.exit_conditions, entry_price=entry_price, side=side
            ),
            "rationale": operation["rationale"]
            or str(getattr(getattr(state.decision, "working_state", None), "thesis", "") or ""),
            "question": str(market.get("question") or market.get("title") or operation["question"]),
            "slug": str(market.get("slug") or operation["slug"]),
            "market_url": str(market.get("market_url") or market.get("url") or ""),
            "platform": str(market.get("platform") or ""),
            "tags": [str(t).strip() for t in raw_tags if str(t or "").strip()]
            if isinstance(raw_tags, list)
            else [],
            "entry_event_headline": str((state.wake_facts or {}).get("headline") or ""),
            "source_goal": str(state.goal or ""),
        }
    )
    return True


def _exit_operation(event_id: str, exit_decision: Any) -> dict[str, Any] | None:
    position_id = str(getattr(exit_decision, "position_id", "") or "").strip()
    condition_id = str(getattr(exit_decision, "condition_id", "") or "").strip()
    reference = position_id or condition_id
    if not reference:
        return None
    exit_price = getattr(exit_decision, "exit_price", None)
    return {
        "operation_id": _operation_id(event_id, "exit", reference),
        "kind": "exit",
        "position_id": position_id,
        "condition_id": condition_id,
        "reason": str(getattr(exit_decision, "reason", "") or ""),
        # YES mark the exit was decided at: paper books it, live bounds its sell.
        "exit_price": float(exit_price) if exit_price is not None else None,
        "rationale": str(getattr(exit_decision, "rationale", "") or ""),
        "confidence": getattr(exit_decision, "confidence", None),
        "estimated_probability": getattr(exit_decision, "estimated_probability", None),
    }


def _signal_exit_operation(event_id: str, signal: Any) -> dict[str, Any] | None:
    """An exit the book check found (a resolution, a live stop), not the agent."""
    position_id = str(getattr(signal, "position_id", "") or "").strip()
    condition_id = str(getattr(signal, "condition_id", "") or "").strip()
    reference = position_id or condition_id
    if not reference:
        return None
    reason = str(getattr(signal, "reason", "") or "market_closed")
    return {
        "operation_id": _operation_id(event_id, "exit", reference),
        "kind": "exit",
        "position_id": position_id,
        "condition_id": condition_id,
        "reason": reason,
        "exit_price": float(signal.exit_price),
        "exit_criteria": list(getattr(signal, "criteria", None) or []),
        "rationale": "Closed by the book check: " + reason.replace("_", " "),
    }


def _adjustment_operation(event_id: str, adjustment: Any) -> dict[str, Any] | None:
    position_id = str(getattr(adjustment, "position_id", "") or "").strip()
    condition_id = str(getattr(adjustment, "condition_id", "") or "").strip()
    reference = position_id or condition_id
    if not reference:
        return None
    return {
        "operation_id": _operation_id(event_id, "adjust", reference),
        "kind": "adjust",
        "position_id": position_id,
        "condition_id": condition_id,
        "exit_conditions": getattr(adjustment, "exit_conditions", None),
        "rationale": str(getattr(adjustment, "rationale", "") or ""),
        "thesis": str(getattr(adjustment, "thesis", "") or ""),
        "confidence": getattr(adjustment, "confidence", None),
    }


def _refs(item: Any) -> set[str]:
    return {
        r
        for r in (
            str(getattr(item, "position_id", "") or "").strip(),
            str(getattr(item, "condition_id", "") or "").strip().lower(),
        )
        if r
    }


def _event_id(state: WakeState) -> str:
    event = state.event
    # event_id is an optional legacy caller extension, not a WakeState field.
    return str(
        getattr(event, "event_id", "")
        or getattr(state, "event_id", "")
        or state.run_id
    ).strip()


def build_execution_intent(
    state: WakeState,
    *,
    decisions: list[Any] | None = None,
    signals: list[Any] | None = None,
    include_decision: bool = True,
    label: str = "",
) -> dict[str, Any] | None:
    """Return a validated intent after decision and factual vetoes, or None.

    Order: the book check's exits (a resolved market, a live stop), then the
    agent's own exits, adjustments and entries. A live intent always leads with
    a reconciliation the control plane expands against authoritative rows.

    ``signals`` defaults to this wake's book check; ``include_decision=False``
    sends signal exits alone (the book worker's resolution flush). Anything
    already sent on a mid-wake paper intent is left out. An agent exit or
    adjustment on a position a signal already covers is dropped — the signal
    wins, and one position must never carry two operations of one kind.
    ``decisions`` are this run's records: an entry's minted position_id and
    each operation's decision_id are stamped across so the two stay linked.
    """
    from contracts.agent.config import normalize_trading_mode
    from orchestrator.loop.state import ACT_ENTER

    config = state.config
    mode = normalize_trading_mode(getattr(config, "trading_mode", "paper"))
    live = mode == "live"
    decision = state.decision
    event_id = _event_id(state)
    if not event_id:
        return None
    if not live and not state.monitor_results:
        return None  # a paper wake that does not act on its results books nothing
    flushed = state.is_early_flushed

    def _pending(item: Any) -> bool:
        return not (
            callable(flushed)
            and flushed(getattr(item, "position_id", ""), getattr(item, "condition_id", ""))
        )

    records = list(decisions or [])
    operations: list[dict[str, Any]] = []
    if live:
        operations.append(
            {
                "operation_id": _operation_id(event_id, "reconcile", str(getattr(config, "agent_id", ""))),
                "kind": "reconcile",
            }
        )
    if signals is None:
        book = state.book.signals
        signals = list(getattr(book, "resolved", None) or []) + list(
            getattr(book, "stopped", None) or []
        )
    covered: set[str] = set()
    for signal in signals:
        if not _pending(signal):
            continue
        operation = _signal_exit_operation(event_id, signal)
        if operation is not None:
            operations.append(operation)
            covered |= _refs(signal)

    if include_decision and decision is not None:
        for exit_decision in getattr(decision, "kept_exits", []) or []:
            if _refs(exit_decision) & covered or not _pending(exit_decision):
                continue
            operation = _exit_operation(event_id, exit_decision)
            if operation is None:
                continue
            if not live and operation["exit_price"] is None:
                continue  # paper books at the mark; the veto layer found none
            record = next(
                (
                    r
                    for r in records
                    if r.action == "exit_position"
                    and r.position_id
                    and r.position_id == operation["position_id"]
                ),
                None,
            )
            if record is not None:
                operation["decision_id"] = record.decision_id
            operations.append(operation)
            covered |= _refs(exit_decision)
        for adjustment in getattr(decision, "kept_adjustments", []) or []:
            if _refs(adjustment) & covered or not _pending(adjustment):
                continue
            operation = _adjustment_operation(event_id, adjustment)
            if operation is not None:
                operations.append(operation)
        # A paper wake opens only on an "enter" decision; a skip that happens to
        # carry kept entries opened nothing before either.
        entries = getattr(decision, "kept_entries", []) or []
        if not live and getattr(decision, "act", "") != ACT_ENTER:
            entries = []
        for entry in entries:
            operation = _entry_operation(event_id, entry)
            if operation is None:
                continue
            if not live:
                if not _paper_entry_fields(state, entry, operation):
                    # The vetoes refuse every entry paper cannot fill (no
                    # offer, ask above the limit), so a kept entry reaching
                    # here unfillable means a veto is missing: the run would
                    # say "entered" with no position behind it.
                    logger.error(
                        "kept paper entry has no fillable price; no veto named it "
                        "agent_id=%s market=%s",
                        getattr(config, "agent_id", ""),
                        getattr(entry, "market_ref", ""),
                    )
                    continue
                market_ref = str(getattr(entry, "market_ref", "") or "").lower()
                record = next(
                    (
                        r
                        for r in records
                        if r.action == "enter_position"
                        and market_ref
                        and str(r.market_ref or "").lower() == market_ref
                    ),
                    None,
                )
                if record is not None:
                    record.position_id = operation["position_id"]
                    operation["decision_id"] = record.decision_id
            elif not _with_venue_terms(state, entry, operation):
                # Same as the paper case: the venue-minimum veto refuses every
                # entry whose market did not state its terms, so reaching here
                # means a veto is missing. The queue never sees an entry whose
                # minimum could not be checked.
                logger.error(
                    "kept live entry has no venue minimum terms; no veto named it "
                    "agent_id=%s market=%s",
                    getattr(config, "agent_id", ""),
                    getattr(entry, "market_ref", ""),
                )
                continue
            operations.append(operation)

    if live:
        if len(operations) == 1 and not bool(state.book.positions):
            return None
    elif not operations:
        return None

    digest = hashlib.sha256(event_id.encode()).hexdigest()[:24]
    intent = OrderIntentV1(
        intent_id=f"execution-{label}-{digest}" if label else f"execution-{digest}",
        user_id=str(getattr(config, "user_id", "") or ""),
        agent_id=str(getattr(config, "agent_id", "") or ""),
        trading_mode=mode,
        context={
            "event_id": event_id,
            "run_id": str(state.run_id or ""),
            "final_action": str(state.final_action or ""),
            "as_of": str(getattr(state.time_cap, "iso", "") or ""),
        },
        operations=operations,
    )
    intent.validate()
    return intent.to_dict()


def size_and_veto(state: WakeState) -> None:
    """The commit's pass over entries: facts, then sizing, then every veto.

    Sizing spends one shared pot in the model's order, so an entry sized and
    THEN vetoed (an unknown market, an off-scope one) used to keep its draw:
    the entries after it were funded from what was left and capped as
    ``capital`` — under-sized, and blamed on the wrong thing. Here the vetoes
    that do not depend on the stake run first, only the survivors are sized,
    and then every veto runs as before (the stake-dependent ones need the
    sized stake). Re-runnable: verdicts are recomputed from scratch, and
    ``clamp_stake`` always starts from the model's own proposal.
    """
    from orchestrator.loop.vetoes import apply_factual_vetoes

    decision = state.decision
    if (
        decision is None
        or not decision.entries
        or state.wake_role == "book"
        or state.book.bankroll is None
    ):
        apply_factual_vetoes(state)
        return
    from orchestrator.loop.decision import size_entries

    for entry in decision.entries:
        entry.veto_reason = ""
        entry.veto_detail = ""
    apply_factual_vetoes(state, stake_checks=False)
    size_entries(decision.kept_entries, state.config, bankroll=state.book.bankroll)
    apply_factual_vetoes(state)

@dataclass
class CommitResult:
    """Prepared records and intent; record assembly makes no money decisions."""

    loop_audit: dict[str, Any]
    decisions: list[Any]
    execution_intent: dict[str, Any] | None


def prepare_records(state: WakeState) -> CommitResult:
    """Prepare the final intent at the existing commit point, after vetoes."""
    from orchestrator.loop.record import _decision_records, build_loop_audit

    audit = build_loop_audit(state)
    decisions = _decision_records(state)
    intent = build_execution_intent(state, decisions=decisions)
    return CommitResult(audit, decisions, intent)


def build_run_payload(state: WakeState, *, event_details: dict[str, Any] | None = None):
    """Prepare commit output, then hand it to the record-only assembler.

    This is also re-exported from record.py for existing callers. It adds no
    await or lock boundary: the pipeline invokes it under its existing lock.
    """
    from orchestrator.loop.record import _assemble_run_payload

    return _assemble_run_payload(state, committed=prepare_records(state), event_details=event_details)
