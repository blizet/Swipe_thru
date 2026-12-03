"""Control-plane execution of high-level worker intents.

The worker supplies only a post-veto decision.  This module owns the durable
outbox, current venue resolution, signing, position mutation, and dispatcher
publication.  It intentionally has no dependency on worker source.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import math
import time
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from contracts.base import ContractsValidationError
from contracts.runtime.orders import OrderIntentV1

logger = logging.getLogger(__name__)
_drain_task: asyncio.Task[None] | None = None


class ExecutionIntentRejected(ValueError):
    """An immutable intent cannot safely be retried."""


def enqueue_execution_intent(intent_raw: dict[str, Any]) -> OrderIntentV1:
    """Validate and durably enqueue an intent before any venue interaction."""
    from fleet.route_store import get_route_store

    intent = OrderIntentV1.from_dict(intent_raw)
    store = get_route_store(require=True)
    store.enqueue_execution_intent(
        intent_id=intent.intent_id,
        user_id=intent.user_id,
        agent_id=intent.agent_id,
        intent=intent.to_dict(),
    )
    return intent


def schedule_execution_intent_drain() -> None:
    """Best-effort latency optimization; the durable rows remain the authority."""
    global _drain_task
    if _drain_task is None or _drain_task.done():
        _drain_task = asyncio.create_task(process_pending_execution_intents())


def _find_position(registry: Any, config: Any, operation: dict[str, Any]) -> Any:
    condition_id = str(operation.get("condition_id") or "").strip().lower()
    position_id = str(operation.get("position_id") or "").strip()
    positions = registry.list_simulated_positions(agent_id=config.agent_id, status="open")
    for position in positions:
        if position_id and str(getattr(position, "position_id", "")) == position_id:
            return position
        if condition_id and str(getattr(position, "condition_id", "")).lower() == condition_id:
            return position
    raise ExecutionIntentRejected("authoritative open position no longer exists")


async def _enter(
    registry: Any,
    config: Any,
    operation: dict[str, Any],
    *,
    intent_id: str,
    intent_age_s: float | None = None,
) -> None:
    from trading.config import order_intent_ttl_s
    from trading.domain.models import OrderRequest
    from trading.executor import LocalExecutor
    from trading.pricing import outcome_price, round_to_tick, yes_price_from_outcome

    condition_id = str(operation.get("condition_id") or "").strip()
    side = "NO" if str(operation.get("side") or "YES").upper() == "NO" else "YES"
    try:
        stake_usd = float(operation.get("stake_usd") or 0.0)
        maximum = float(operation.get("max_entry_price"))
    except (TypeError, ValueError) as exc:
        raise ExecutionIntentRejected("entry requires positive stake_usd and max_entry_price") from exc
    # ``math.isfinite``: NaN compares false to everything, so ``stake_usd <= 0``
    # let a NaN or infinite stake through to a Decimal that raises
    # ``InvalidOperation`` (not a ``ValueError``), which then retried forever.
    if not condition_id or not math.isfinite(stake_usd) or stake_usd <= 0 or not 0 < maximum < 1:
        raise ExecutionIntentRejected("entry has invalid market, stake, or maximum price")

    operation_id = str(operation.get("operation_id") or condition_id).strip()
    child_key = "intent-" + hashlib.sha256(
        f"{intent_id}:{operation_id}".encode("utf-8")
    ).hexdigest()[:32]
    from fleet.route_store import get_route_store
    from trading.submissions import replay_submission

    store = get_route_store()
    prior = await asyncio.to_thread(store.get_order_submission, child_key) if store is not None else None
    if prior is not None:
        # Market metadata may have changed or the market may now be closed.
        # Recovery must use the admitted request, never resize a new order.
        request = OrderRequest.model_validate(prior["request"])
        record = await replay_submission(store, user_id=config.user_id, agent_id=config.agent_id,
                                         request=request)
        _assert_order_not_refused(record)
        from api.routers.internal_trading import _commit_live_entry

        context = operation.get("context") if isinstance(operation.get("context"), dict) else {}
        await _commit_live_entry(
            registry=registry, config=config, record=record, requested=request.size,
            position_raw=_entry_position(config, operation, request, maximum).to_dict(),
            trigger_id=str(context.get("trigger_id") or ""), run_id=str(context.get("run_id") or ""),
            conviction=operation.get("confidence"),
        )
        return

    deadline = _assert_entry_not_stale(intent_age_s)
    executor = LocalExecutor(registry)
    market = await executor.resolve_market(config, condition_id=condition_id, side=side)
    market.assert_tradable()
    # The venue's own minimum, never a default: a market that does not report it
    # cannot be checked, so the entry is refused instead of sent on a guess.
    if market.min_order_size is None or market.min_order_size <= 0:
        raise ExecutionIntentRejected(
            "the venue did not report a minimum order size for this market"
        )
    # ``max_entry_price`` is already on the side being bought (the worker's
    # schema: "0-1, on THIS side"). Reading it as a YES price flipped a NO
    # entry's limit to 1 - max: a 0.30 cap became a 0.70 bid.
    cap_price = round_to_tick(
        outcome_price(yes_price_from_outcome(maximum, side), side),
        market.tick_size,
        side="BUY",
    )
    cap_price = _cap_below_take_profit(
        cap_price, operation.get("exit_conditions"), market.tick_size
    )
    limit_price, shares = await _price_and_size_entry(
        executor, market, condition_id=condition_id, cap_price=cap_price, stake_usd=stake_usd,
        min_order_size=market.min_order_size,
    )
    try:
        request = OrderRequest(
            token_id=market.token_id, condition_id=condition_id, market_id=market.market_id,
            side="BUY", price=limit_price, size=shares, order_type="GTC", idempotency_key=child_key,
            # The control plane's own deadline for this order. The sandbox hop
            # stamps the same field; without it nothing ever refused an order
            # that sat behind a slow gate until its price was long gone. Never
            # past the decision's own age limit.
            expires_at=int(min(time.time() + order_intent_ttl_s(), deadline)),
        )
    except ValueError as exc:  # pydantic's ValidationError is one
        raise ExecutionIntentRejected(f"entry builds an invalid order: {exc}") from exc
    position = _entry_position(config, operation, request, maximum, market=market)
    record = await executor.execute_order(config, request, stake_usd=stake_usd)
    _assert_order_not_refused(record)
    from api.routers.internal_trading import _commit_live_entry

    context = operation.get("context") if isinstance(operation.get("context"), dict) else {}
    await _commit_live_entry(
        registry=registry, config=config, record=record, requested=shares,
        position_raw=position.to_dict(), trigger_id=str(context.get("trigger_id") or ""),
        run_id=str(context.get("run_id") or ""), conviction=operation.get("confidence"),
    )


def _cap_below_take_profit(cap_price: Any, exit_plan: Any, tick_size: Any) -> Any:
    """The entry's cap, held at least one tick under its own take-profit.

    A buy filled at or above the target rests a sell that crosses the book at
    once, which books the spread and fees as a loss. The decision only checked
    the target against the ask it saw, and the book can move after that.
    """
    from trading.pricing import DEFAULT_TICK, round_to_tick
    from trading.sizing import take_profit_price

    target = take_profit_price(exit_plan)
    if target is None or cap_price < Decimal(str(target)):
        return cap_price
    below = Decimal(str(target)) - Decimal(str(tick_size or DEFAULT_TICK))
    if below <= 0:
        raise ExecutionIntentRejected(f"no price is left under the take-profit {target}")
    return round_to_tick(below, tick_size, side="BUY")


def _assert_entry_not_stale(age_s: float | None) -> float:
    """Refuse an entry whose intent is past the age limit; else return its deadline.

    Runs after the prior-submission replay in ``_enter``: an order that already
    went out must still be recovered and booked, however old, and only a NEW
    order is a fresh bet on a stale price. The deadline is epoch seconds. ``None``
    (the row's age could not be read) does not expire an entry, so its deadline
    is infinite; ``_age_seconds`` logs when that happens.
    """
    from trading.config import execution_intent_entry_max_age_s

    if age_s is None:
        return math.inf
    limit = execution_intent_entry_max_age_s()
    if float(age_s) > limit:
        raise ExecutionIntentRejected(
            f"entry waited {int(float(age_s))}s in the queue, past the {int(limit)}s limit; "
            "the price it was decided at is stale"
        )
    return time.time() + limit - float(age_s)


def _assert_order_not_refused(record: Any) -> None:
    """An order the venue ended with nothing filled is a refused entry, not a processed one."""
    if record.ended_unfilled:
        raise ExecutionIntentRejected(record.refusal_message)


def _assert_take_profit_rests(record: Any) -> None:
    """A refused replacement leaves the position with no resting sell: say so."""
    if record.ended_unfilled:
        raise ExecutionIntentRejected(f"no take-profit sell is resting: {record.refusal_message}")


async def record_entry_refusal(
    config: Any, record: Any, *, key: str, condition_id: str, run_id: str, trigger_id: str
) -> None:
    """Report on its run an entry refused on the sandbox ``entry`` order route.

    That route has no intent envelope, so one is built around the order key.
    Raises while the run is not stored yet, so the caller can retry.
    """
    from trading.execution_outcome import record_outcome

    intent = OrderIntentV1(
        intent_id=key, user_id=config.user_id, agent_id=config.agent_id, trading_mode="live",
        context={"run_id": run_id, "trigger_id": trigger_id},
        operations=[{"operation_id": key, "kind": "enter", "condition_id": condition_id}],
    )
    logger.warning("entry refused key=%s: %s", key, record.refusal_message)
    await record_outcome(
        intent, [{"operation_id": key, "kind": "enter", "error": record.refusal_message[:200]}]
    )


async def record_target_refusal(
    config: Any, record: Any, *, position_id: str, run_id: str, trigger_id: str
) -> bool:
    """Report on its run a take-profit refused as the entry that holds it was booked.

    The buy stands, so the outcome is partial. Never raises: the position is
    already saved, and failing here would not place the sell. Returns whether
    the report was stored.
    """
    from trading.execution_outcome import record_outcome

    if isinstance(record, _operation_rejections()):
        # Refused, so the owner has no order to look for on the exchange.
        text = str(record)
        error = (
            text if text.startswith("no take-profit sell is resting")
            else f"no take-profit sell is resting: {text}"
        )[:200]
    elif isinstance(record, Exception):
        error = f"take-profit sell could not be confirmed: {record}"[:200]
    else:
        error = f"no take-profit sell is resting: {record.refusal_message}"[:200]
    refused = {"operation_id": f"{position_id}:target", "kind": "take_profit", "error": error}
    intent = OrderIntentV1(
        intent_id=refused["operation_id"], user_id=config.user_id, agent_id=config.agent_id,
        trading_mode="live", context={"run_id": run_id, "trigger_id": trigger_id},
        operations=[
            {"operation_id": position_id, "kind": "enter"},
            {"operation_id": refused["operation_id"], "kind": "take_profit"},
        ],
    )
    try:
        await record_outcome(intent, [refused])
    except Exception:  # noqa: BLE001
        logger.exception("take-profit refusal was not recorded position_id=%s", position_id)
        return False
    return True


async def _price_and_size_entry(
    executor: Any,
    market: Any,
    *,
    condition_id: str,
    cap_price: Any,
    stake_usd: float,
    min_order_size: Any,
) -> tuple[Any, Any]:
    """The limit price and share count an entry is signed at. Sizing lives only here.

    ``cap_price`` is the worst the agent would pay, decided some time ago. On
    Polymarket the order is priced off the book as it is now: refused when the
    best ask is already past the cap (the market moved after the decision),
    otherwise bid just above the ask, inside the slippage policy and never past
    the cap. Shares come from the stake at the price actually bid, so the
    order's worst-case notional stays at or under the stake. An unreadable book,
    or one that parses to no asks, keeps the cap as the price (a bounded GTC, as
    before); a thin book fills what it holds and the rest rests at the bid.

    Whatever the price, the share count is floored onto the CLOB's size grid
    and must clear the market's own minimum order size. The minimum and the fee
    are the venue's terms for this market; a market that did not report them is
    refused, never sized on an assumed value. Each is a refusal about THIS
    entry, never a failure to retry.
    """
    from trading.config import max_slippage_bps
    from trading.pricing import round_to_tick
    from trading.sizing import polymarket_shares_within_budget

    # A fee schedule is a rate and an exponent; a market with fees off reports a
    # zero rate. Anything else is a market that did not state its fee.
    fee_rate, fee_exponent = market.fee_rate, market.fee_exponent
    if fee_rate is None or (fee_rate > 0 and not fee_exponent):
        raise ExecutionIntentRejected("the venue did not report this market's fee terms")
    price, ask = cap_price, None
    # Only the best price is read, so the size asked for is nominal.
    quote = await executor.book_quote(token_id=market.token_id, side="BUY", size=min_order_size)
    ask = None if quote is None else quote.best_price
    if ask is None:
        logger.warning(
            "no readable offer; entry keeps its cap as the price condition_id=%s", condition_id
        )
    elif ask > cap_price:
        raise ExecutionIntentRejected(
            f"best ask {ask} is above the entry's cap {cap_price}; the market moved after the decision"
        )
    else:
        allowance = Decimal(10000 + max_slippage_bps()) / Decimal(10000)
        price = min(cap_price, round_to_tick(ask * allowance, market.tick_size, side="BUY"))
    try:
        # The stake is a budget for the whole order, taker fee included, on
        # the size grid the SDK signs: what is booked is what is sent.
        shares = polymarket_shares_within_budget(
            stake_usd=stake_usd, price=price, ask=ask,
            fee_rate=fee_rate,
            # With no fee the exponent changes nothing, so its absence is not a gap.
            fee_exponent=fee_exponent or Decimal(1),
        )
    except ValueError as exc:
        raise ExecutionIntentRejected(str(exc)) from exc
    if shares < min_order_size:
        raise ExecutionIntentRejected(
            f"stake ${stake_usd} at {price} is below min order size {min_order_size}"
        )
    return price, shares


def _entry_position(
    config: Any, operation: dict[str, Any], request: Any, maximum: float, market: Any = None
) -> Any:
    from contracts.runtime.position import SimulatedPosition, memory_path_condition
    from trading.pricing import yes_price_from_outcome

    scoped = memory_path_condition(operation.get("memory_path"))
    side = str(operation.get("side") or "yes").lower()
    return SimulatedPosition(
        position_id="sim-" + str(request.idempotency_key),
        user_id=config.user_id,
        agent_id=config.agent_id,
        condition_id=request.condition_id,
        title=str(operation.get("question") or getattr(market, "question", None) or ""),
        slug=str(operation.get("slug") or getattr(market, "slug", None) or ""),
        side=side,
        stake_usd=float(operation["stake_usd"]),
        # Positions book YES probabilities; ``maximum`` is on the held side.
        entry_price=float(yes_price_from_outcome(maximum, side)),
        entry_thesis=str(operation.get("rationale") or ""),
        entry_conditions=[scoped] if scoped else [],
        exit_plan=list(operation.get("exit_conditions") or []),
        current_thesis=str(operation.get("rationale") or ""),
        current_conviction=operation.get("confidence"),
        entry_estimated_probability=operation.get("estimated_probability"),
        entry_confidence=operation.get("confidence"),
        token_id=request.token_id,
        shares=0,
        idempotency_key=request.idempotency_key,
        live_order_status="submitting",
    )


async def _replace_take_profit(
    registry: Any, config: Any, position: Any, exit_plan: list[dict[str, Any]], *, submission_key: str
) -> str:
    """Cancel the resting take-profit SELL and rest a new one at the revised level.

    Returns the new order id, or "" when no new sell rests (no take-profit in
    the plan, or no confirmed inventory yet — the entry fill will place it).
    Raises ``ExecutionIntentRejected`` when the venue refuses the new sell. The
    refusal is final for this ``submission_key``; a later adjustment retries
    under its own.
    """
    from types import SimpleNamespace

    from trading.executor import LocalExecutor
    from trading.live import _maybe_place_target_sell
    from trading.settlement import cancel_resting_sell
    from fleet.route_store import get_route_store
    from trading.domain.models import OrderRequest
    from trading.submissions import replay_submission

    store = get_route_store()
    prior = await asyncio.to_thread(store.get_order_submission, submission_key) if store is not None else None
    if prior is not None:
        record = await replay_submission(store, user_id=config.user_id, agent_id=config.agent_id,
                                         request=OrderRequest.model_validate(prior["request"]))
        _assert_take_profit_rests(record)
        return str(record.exchange_order_id or "")
    executor = LocalExecutor(registry)
    failure = await cancel_resting_sell(executor, config, position)
    if failure:
        raise RuntimeError(failure)
    position.exit_plan = list(exit_plan or [])

    def raise_target_error(exc: Exception) -> None:
        raise exc

    return await _maybe_place_target_sell(SimpleNamespace(config=config), executor, position,
                                          submission_key=submission_key,
                                          on_refused=_assert_take_profit_rests,
                                          on_error=raise_target_error)


#: What ``_missing_target`` returns once the restore budget is spent: not "a sell
#: may exist" (``None``), and not a number to place the next one under.
_SPENT = -1
#: Refused or unanswered sells in a row that one missing take-profit gets before
#: it is left to the owner. A sell that rested, or one pulled on purpose by a
#: revision, ends the run: ordinary revisions never use the budget up.
_TARGET_MAX_ATTEMPTS = 5
#: How long a sell's answer is awaited, and the wait between automatic retries.
_TARGET_QUIET_S = 120.0
_DEAD_STATUSES = frozenset({"FAILED", "CANCELLED"})


async def _journal_venue_cancelled(store: Any, row: dict[str, Any], venue: Any) -> None:
    """Record that the exchange itself ended a sell that was journalled as resting.

    Unlike a sell we pulled on purpose, it counts toward the restore budget: an
    exchange that cancels every restored sell (market closed, price bound,
    expiry) must not be sold into without end. Best effort; the row is updated
    here either way, so this pass counts it.
    """
    record = dict(row.get("record") or {})
    record.update(
        status=venue.status.value,
        raw={**(record.get("raw") or {}), "message": "cancelled by the exchange"},
    )
    row["record"] = record
    try:
        await asyncio.to_thread(store.record_order_cancelled, row["idempotency_key"], record)
    except Exception as exc:  # noqa: BLE001 - the venue's own answer is read again next pass
        logger.warning("could not journal exchange-cancelled sell key=%s: %s", row.get("idempotency_key"), exc)


def _target_attempt_failed(row: dict[str, Any]) -> bool:
    """Whether a journalled sell never rested: refused, or found dead unanswered."""
    from trading.domain.models import OrderRecord

    if row.get("status") != "submitted":
        return False
    try:
        record = OrderRecord.model_validate(row.get("record"))
    except Exception:  # noqa: BLE001
        return False
    return record.ended_unfilled and not record.raw.get("cancelled_by_us")


async def _missing_target(
    position: Any, exit_plan: Any, config: Any, executor: Any, *, quiet_s: float = 0.0
) -> int | None:
    """The next restore's number when a held target has no sell resting, else ``None``.

    ``None`` also when a sell may still exist or when the last one is younger
    than ``quiet_s``; ``_SPENT`` when the attempts are spent. An unanswered sell older than
    ``_TARGET_QUIET_S`` is settled by asking the venue: with no sell open on the
    token it is marked dead. Should it have filled instead, the venue refuses
    the replacement, which would sell shares the wallet no longer holds.

    A journalled sell the venue still has (resting or filled) whose id the row
    lost — the venue took it but saving the id failed — is put back on
    ``position.target_sell_order_id``; the caller saves it, and the fill check
    then books its fill. A sell whose fill the row already booked is done.
    """
    from fleet.route_store import get_route_store
    from trading.domain.models import OrderRecord
    from trading.domain.order_state import OrderStatus
    from trading.live import STATUS_MATCHED, STATUS_PARTIAL
    from trading.sizing import take_profit_price

    target = take_profit_price(exit_plan)
    if (
        target is None
        or str(position.target_sell_order_id or "").strip()
        or position.live_order_status not in {STATUS_MATCHED, STATUS_PARTIAL}
        or not position.shares
    ):
        return None
    store = get_route_store()
    if store is None:
        return None
    rows = await asyncio.to_thread(store.list_target_submissions, position.position_id,
                                   user_id=config.user_id, agent_id=config.agent_id)
    booked = {
        str(e.get("order_id") or "") for e in getattr(position, "lifecycle_events", None) or []
        if e.get("type") == "partial_exit"
    } - {""}
    recent = False
    for row in rows:
        stamp = row.get("updated_at") or row.get("created_at")
        age = _age_seconds(stamp) if stamp else None
        recent = recent or (age is not None and age < quiet_s)
        try:
            if row.get("status") != "submitted":
                if age is None or age < _TARGET_QUIET_S:
                    return None
                if await executor.has_open_sell(config, position.token_id) is not False:
                    return None
                dead = OrderRecord(
                    id=str(row["idempotency_key"]), token_id=position.token_id, side="SELL",
                    size=Decimal(str(position.shares)), status=OrderStatus.CANCELLED,
                    correlation_id=str(row["idempotency_key"]),
                    raw={"message": "unanswered; no sell is open on the exchange"},
                )
                await asyncio.to_thread(store.record_order_submission, row["idempotency_key"],
                                        dead.model_dump(mode="json"))
                row["status"], row["record"] = "submitted", dead.model_dump(mode="json")
                continue
            record = OrderRecord.model_validate(row.get("record"))
            if record.status.value in _DEAD_STATUSES:
                continue
            # Journalled as resting when sent; it may have been cancelled since.
            if not record.exchange_order_id:
                return None
            if record.exchange_order_id in booked:
                continue
            venue = await executor.get_order(config, record.exchange_order_id)
            if venue is None:
                return None
            if venue.status.value not in _DEAD_STATUSES:
                position.target_sell_order_id = record.exchange_order_id
                return None
            await _journal_venue_cancelled(store, row, venue)
        except Exception as exc:  # noqa: BLE001 - unknown is never permission to send
            logger.warning("take-profit state unknown position_id=%s: %s", position.position_id, exc)
            return None
    streak = 0
    for row in sorted(rows, key=lambda r: str(r.get("created_at") or "")):
        streak = streak + 1 if _target_attempt_failed(row) else 0
    if recent:
        return None
    if streak >= _TARGET_MAX_ATTEMPTS:
        return _SPENT
    # Numbers the next restore's own key: restore rows only, so it is never taken.
    return sum(1 for row in rows if ":target:restore:" in str(row.get("idempotency_key") or ""))


#: ``position_id -> (restore number, error type)`` of the last failure reported,
#: so a failure that repeats on every poll is told to the owner once.
_target_reported: dict[str, tuple[int, str]] = {}


async def restore_take_profit(registry: Any, config: Any, position: Any) -> None:
    """Place the take-profit sell a confirmed live position is missing."""
    from trading.config import ConfigError
    from trading.domain.models import KillSwitchActiveError
    from trading.execution_errors import TradingBlocked, WalletUnavailableError
    from trading.executor import LocalExecutor
    from trading.submissions import SubmissionUncertain

    known = str(position.target_sell_order_id or "")
    attempts = await _missing_target(
        position, position.exit_plan, config, LocalExecutor(registry), quiet_s=_TARGET_QUIET_S
    )
    if attempts is None or attempts == _SPENT:
        relinked = str(position.target_sell_order_id or "")
        if relinked and relinked != known and await _still_restorable(registry, position):
            # The venue holds a sell the row lost track of. Without its id on
            # the row, its fill would never be booked.
            logger.warning("take-profit relinked position_id=%s order_id=%s",
                           position.position_id, relinked)
            _save_target(registry, config, position, relinked)
        return
    if not await _still_restorable(registry, position):
        return
    try:
        order_id = await _replace_take_profit(
            registry, config, position, position.exit_plan,
            submission_key=f"{position.position_id}:target:restore:{attempts}",
        )
    except (TradingBlocked, WalletUnavailableError, ConfigError, KillSwitchActiveError) as exc:
        # The account may not trade (paused, kill switch, disarmed, no wallet).
        # Refused before anything was sent, so there is no sell to report on,
        # and a report on every pass would never end.
        logger.info("take-profit not restored position_id=%s: %s", position.position_id, exc)
        return
    except SubmissionUncertain as exc:
        # Another reconcile claimed this same sell first: it is in flight, not
        # refused. Its own pass reports what comes of it.
        logger.info("take-profit restore in flight position_id=%s: %s", position.position_id, exc)
        return
    except Exception as exc:  # noqa: BLE001
        failure = (attempts, type(exc).__name__)
        if _target_reported.get(position.position_id) == failure:
            return
        stored = await record_target_refusal(
            config, exc, position_id=position.position_id,
            run_id=str(position.entry_run_id or ""),
            trigger_id=str(getattr(position, "trigger_id", "") or ""),
        )
        if stored:
            if len(_target_reported) > 4096:
                _target_reported.clear()
            _target_reported[position.position_id] = failure
        return
    if order_id:
        position.target_sell_order_id = order_id
        _save_target(registry, config, position, order_id)


async def _still_restorable(registry: Any, position: Any) -> bool:
    """Whether the stored row is still the one a sell was about to rest on.

    ``position`` was read before several venue and wallet calls. Meanwhile a
    stop may have claimed the row, or another path closed, resized or already
    covered it. A resting sell would lock the shares that exit needs.
    """
    from trading.live import STATUS_MATCHED, STATUS_PARTIAL
    from trading.sizing import take_profit_price

    fresh = await asyncio.to_thread(
        registry.find_simulated_position,
        agent_id=position.agent_id, condition_id=position.condition_id,
    )
    return (
        fresh is not None
        and fresh.position_id == position.position_id
        and fresh.status == "open"
        and fresh.live_order_status in {STATUS_MATCHED, STATUS_PARTIAL}
        and fresh.shares == position.shares
        and not str(fresh.target_sell_order_id or "").strip()
        and take_profit_price(fresh.exit_plan) == take_profit_price(position.exit_plan)
    )


def _save_target(registry: Any, config: Any, position: Any, order_id: str) -> None:
    registry.apply_position_patch({
        "_kind": "adjust", "user_id": config.user_id, "agent_id": config.agent_id,
        "position_id": position.position_id, "condition_id": position.condition_id,
        "target_sell_order_id": order_id,
    })


#: Starts the stored error of an uncertain attempt, so the next one can tell it
#: continues a run of them (``attempt_count`` also counts ordinary failures).
UNCERTAIN_MARK = "[uncertain"
#: Retries an uncertain order gets before it is set aside for the owner.
UNCERTAIN_ORDER_ATTEMPTS = 3
#: How long the report to the owner is retried when it cannot be stored (the run
#: is not saved, the ledger is down), from the first uncertain attempt, not from
#: when the row was queued. Each retry replays the journal and never
#: sends the order again. Counted in time, not passes: a ledger outage of a few
#: minutes must not use the retries up and drop the warning.
UNCERTAIN_REPORT_WINDOW_S = 24 * 3600.0

def uncertain_since(last_error: Any) -> float | None:
    """When the current run of uncertain attempts began (epoch seconds).

    ``None`` when ``last_error`` does not continue one: the failure before this
    was something else, so this is its first. A mark with no readable time (one
    written before the time was kept) starts the run now.
    """
    text = str(last_error or "")
    if not text.startswith(UNCERTAIN_MARK):
        return None
    try:
        stamp = text[len(UNCERTAIN_MARK):].split("]", 1)[0].strip().lstrip("@")
        return datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return time.time()


def uncertain_error(since: float, error: Any) -> str:
    """``error`` marked as an uncertain attempt of the run that began at ``since``."""
    stamp = datetime.fromtimestamp(since, tz=timezone.utc).isoformat()
    return f"{UNCERTAIN_MARK} @{stamp}] {error}"[:500]


def uncertain_order_settled(attempts: int, reported: bool, age_s: float) -> bool:
    """Whether an uncertain order may be set aside: reported, or out of time.

    ``age_s`` is the time since its first uncertain attempt. Set aside
    unreported, nobody hears of it, so the report is retried first.
    """
    if reported:
        return True
    expired = age_s > UNCERTAIN_REPORT_WINDOW_S
    if expired:
        logger.critical(
            "uncertain order set aside without a report after %d attempts, %ds in",
            attempts, int(age_s),
        )
    return expired


async def report_uncertain_order(
    intent: OrderIntentV1, error: str, rejected: list[dict[str, str]] | None = None
) -> bool:
    """Tell the owner, on the run and by alert, that an order needs checking.

    Partial, not rejected: the order may well exist. Never raises; returns
    whether the report was stored, so the caller can retry one that was not.
    """
    from trading.execution_outcome import record_outcome

    row = {
        "operation_id": intent.intent_id,
        "kind": "uncertain",
        "error": f"outcome unknown, check the order on the exchange: {error}"[:300],
    }
    try:
        await record_outcome(intent, [*(rejected or []), row], status="partially_rejected")
    except Exception:  # noqa: BLE001
        logger.exception("uncertain order was not reported intent_id=%s", intent.intent_id)
        return False
    return True


async def _revision_base(registry: Any, position: Any, plan_before: list[Any]) -> Any | None:
    """The row as stored now, to build a reasoning version against; ``None`` for none.

    Not ``position``: it was read before the venue calls, and moving the sell
    has already put the NEW plan on it, so a revision of the plan alone would
    look like no change. Its events are also stale by then: a stop or an exit
    may have booked a sale since, which a version built from the old list would
    write back over, and recovery would count those shares as new inventory.
    The stored row has neither problem, and when it cannot be read that is no
    reason to write the old list: a read that fails raises, so the whole
    adjustment is retried (its sell is replayed from the journal, not re-sent),
    and a row that is gone or closed gets no version.
    """
    import copy

    find = getattr(registry, "find_simulated_position", None)
    if find is None:
        # A registry that cannot re-read (a test double): the position read first,
        # with the plan it had before the sell was moved.
        base = copy.copy(position)
        base.exit_plan = plan_before
        return base
    fresh = await asyncio.to_thread(
        find, agent_id=position.agent_id, condition_id=position.condition_id
    )
    if fresh is None or fresh.position_id != position.position_id or fresh.status != "open":
        logger.warning(
            "no reasoning version saved: position is no longer open position_id=%s",
            position.position_id,
        )
        return None
    return fresh


async def _sell_unanswered(submission_key: str) -> bool:
    """Whether this sell was claimed for sending and never got an answer."""
    from fleet.route_store import get_route_store

    store = get_route_store()
    if store is None:
        return False
    row = await asyncio.to_thread(store.get_order_submission, submission_key)
    return row is not None and row.get("status") != "submitted"


async def _adjust(registry: Any, config: Any, operation: dict[str, Any]) -> None:
    from trading.sizing import take_profit_price

    position = _find_position(registry, config, operation)
    patch: dict[str, Any] = {
        "_kind": "adjust",
        "user_id": config.user_id,
        "agent_id": config.agent_id,
        "position_id": position.position_id,
        "condition_id": position.condition_id,
    }
    refusal: ExecutionIntentRejected | None = None
    plan = position.exit_plan
    if operation.get("exit_conditions") is not None:
        plan = patch["exit_plan"] = list(operation.get("exit_conditions") or [])
    # The take-profit rests on the exchange, so a revised level has to move the
    # order too — otherwise the book says one price and the venue fills at the
    # old one. A revised stop needs no order: the book worker checks it. A
    # target with no sell behind it is placed again on any adjustment.
    moved = take_profit_price(plan) != take_profit_price(position.exit_plan)
    missing = spent = False
    before_plan = list(position.exit_plan or [])
    stored_target = str(position.target_sell_order_id or "")
    if not stored_target:
        from trading.executor import LocalExecutor

        found = await _missing_target(position, plan, config, LocalExecutor(registry))
        missing = found is not None and found != _SPENT
        # Restores gave up, but this revision names a target: it is a new
        # decision, so it gets its own sell, under its own key.
        spent = found == _SPENT
        if position.target_sell_order_id:
            # A journalled sell the row had lost: track it, and move it below.
            patch["target_sell_order_id"] = position.target_sell_order_id
        elif (moved and take_profit_price(plan) is not None and not missing and not spent
                and position.live_order_status in {"matched", "partial"} and position.shares):
            from trading.submissions import SubmissionUncertain

            raise SubmissionUncertain("previous target sell may exist; reconcile before replacing it")
    old_sell = bool(position.target_sell_order_id)  # one the replacement below cancels
    revision = operation.get("operation_id") or hashlib.sha256(repr(plan).encode()).hexdigest()
    submission_key = f"{position.position_id}:target:{revision}"
    # On a retry the plan is already saved, so nothing looks moved. An earlier
    # unanswered sell of this same revision must still be replayed, which keeps
    # raising until it is settled or the owner is told.
    unanswered = await _sell_unanswered(submission_key)
    place_anew = spent and moved and take_profit_price(plan) is not None
    if (moved and position.target_sell_order_id) or missing or unanswered or place_anew:
        try:
            patch["target_sell_order_id"] = await _replace_take_profit(
                registry, config, position, plan, submission_key=submission_key,
            )
        except ExecutionIntentRejected as exc:
            # No sell rests (any old one is cancelled): book that, then refuse.
            patch["target_sell_order_id"] = ""
            refusal = exc
        except Exception:
            # The new sell's outcome is unknown (its journal row is kept for
            # ``restore_take_profit`` to settle). If the old sell was already
            # cancelled, save that with the revision: a stored dead id would
            # block the restore and make every retry cancel it again.
            if not position.target_sell_order_id:
                patch["target_sell_order_id"] = ""
                patch["_clear_target_sell"] = old_sell
                registry.apply_position_patch(patch)
            elif position.target_sell_order_id != stored_target:
                _save_target(registry, config, position, position.target_sell_order_id)
            raise
    if str(operation.get("thesis") or "").strip():
        patch["current_thesis"] = str(operation["thesis"])
    if operation.get("confidence") is not None:
        patch["current_conviction"] = operation["confidence"]
    from core.utc_clock import format_utc_timestamp

    # The next linked reasoning version, when the revision changes the thesis,
    # conviction or exit plan (a re-placed take-profit alone is not one).
    base = await _revision_base(registry, position, before_plan)
    revised = None if base is None else base.revised_events(
        run_id=str((operation.get("context") or {}).get("run_id") or ""),
        at=format_utc_timestamp(),
        thesis=str(operation.get("thesis") or ""),
        conviction=operation.get("confidence"),
        exit_plan=patch.get("exit_plan"),
    )
    if revised is not None:
        patch["lifecycle_events"] = revised
    if old_sell and patch.get("target_sell_order_id") == "":
        # The old sell was cancelled and nothing rests. With no old sell there is
        # nothing to erase, and an id another path stored meanwhile must stay.
        patch["_clear_target_sell"] = True
    registry.apply_position_patch(patch)
    if refusal is not None:
        raise refusal


async def _exit(registry: Any, config: Any, operation: dict[str, Any]) -> None:
    """Close one live position: the agent's exit, or one settlement found.

    Idempotent: a position already closed — by a paused agent's page reload,
    the owner's close button, or an earlier attempt at this same operation — is
    a no-op, not an error. So is one the stop watcher has claimed (``stopping``):
    it is selling those shares now, and a second unwind would race it for them.
    ``exit_price`` (YES) comes with settlement's exits: the resolution price a
    redeem books, or the price that tripped a stop.
    """
    from trading.settlement import book_live_exit
    from trading.stop_index import STATUS_STOPPING

    try:
        position = _find_position(registry, config, operation)
    except ExecutionIntentRejected:
        return
    if str(position.live_order_status or "") == STATUS_STOPPING:
        return
    reason = str(operation.get("reason") or "agent_exit")
    position.exit_reason = reason
    if operation.get("exit_price") is not None:
        position.exit_price = float(operation["exit_price"])
    if reason == "market_closed" and not float(position.shares or 0.0):
        # The entry never filled and the market is over: nothing was won or
        # lost, so book it flat at the entry price rather than the resolution.
        position.exit_price = position.entry_price
    position.exit_criteria_met = [
        {
            "type": reason,
            "summary": str(operation.get("rationale") or reason),
            "exit_price": position.exit_price,
        }
    ]
    position.exit_run_id = str((operation.get("context") or {}).get("run_id") or "")
    deferred, _ = await book_live_exit(registry, config, position)
    registry.save_simulated_position(position)
    if deferred:
        from trading.settlement import NEEDS_RECONCILIATION
        from trading.submissions import SubmissionUncertain

        if deferred.startswith(NEEDS_RECONCILIATION):
            raise SubmissionUncertain(deferred)
        raise RuntimeError(deferred)


async def _cancel(registry: Any, config: Any, operation: dict[str, Any]) -> None:
    from trading.executor import LocalExecutor

    from trading.settlement import cancel_resting_sell

    position = _find_position(registry, config, operation)
    executor = LocalExecutor(registry)
    if not str(getattr(position, "target_sell_order_id", "") or ""):
        # A sell journalled as resting whose id the row lost is still on the
        # exchange: find it, so it is cancelled too and never relinked.
        await _missing_target(position, position.exit_plan, config, executor)
    if str(getattr(position, "target_sell_order_id", "") or ""):
        # Journalled as cancelled on purpose, like a revision's cancel.
        failure = await cancel_resting_sell(executor, config, position)
        if failure:
            raise RuntimeError(failure)
    # A take-profit still in the plan with no sell behind it reads as a missing
    # one, and restore would place it again within minutes. The cancel means no
    # take-profit: a later adjustment can set a new one.
    position.exit_plan = [
        rule for rule in position.exit_plan or []
        if not (isinstance(rule, dict) and str(rule.get("type") or "").strip().lower() == "take_profit")
    ]
    registry.save_simulated_position(position)


async def _redeem(registry: Any, config: Any, operation: dict[str, Any]) -> None:
    from trading.executor import LocalExecutor

    position = _find_position(registry, config, operation)
    if not await LocalExecutor(registry).redeem(config, condition_id=position.condition_id):
        raise RuntimeError("venue redemption unavailable")


def _operation_rejections() -> tuple[type[BaseException], ...]:
    """Errors that refuse ONE operation for good: retrying cannot help it.

    About that operation alone — its market, its price, its limit — so the
    intent's other operations still run.
    """
    from trading.domain.models import (
        MarketNotTradableError,
        OrderExpiredError,
        TokenUnresolvedError,
    )
    from trading.execution_errors import OperationBlocked
    from trading.pricing import PriceOutOfRangeError, SlippageExceededError

    return (
        ExecutionIntentRejected,
        OperationBlocked,
        ContractsValidationError,
        MarketNotTradableError,
        OrderExpiredError,
        TokenUnresolvedError,
        PriceOutOfRangeError,
        SlippageExceededError,
    )


def _intent_rejections() -> tuple[type[BaseException], ...]:
    """Errors that reject the WHOLE intent for good: every per-operation error,
    plus the refusals that are about the account, not one operation (trading
    paused, no usable wallet, the kill switch, a configuration problem). Stopping
    the intent there is right: the next operation would meet the same wall."""
    from trading.config import ConfigError
    from trading.domain.models import KillSwitchActiveError
    from trading.execution_errors import TradingBlocked, WalletUnavailableError

    return (
        *_operation_rejections(),
        TradingBlocked,
        WalletUnavailableError,
        ConfigError,
        KillSwitchActiveError,
    )


def _age_seconds(created_at: Any) -> float | None:
    """Seconds since an outbox row's ``created_at``, or ``None`` when unreadable.

    ``None`` means "do not expire": refusing every entry because a timestamp
    changed format would stop trading for a formatting reason. It is logged, so
    a column that stops parsing is seen rather than silently disabling expiry.
    """
    text = str(created_at or "").strip()
    if not text:
        logger.warning("execution intent has no created_at; its entries cannot expire")
        return None
    try:
        stamp = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        logger.warning("execution intent created_at %r is unreadable; its entries cannot expire", text)
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return max(0.0, time.time() - stamp.timestamp())


async def _process_intent(
    intent: OrderIntentV1, *, age_s: float | None = None
) -> list[dict[str, str]]:
    """Run each operation; return the ones refused on their own.

    ``age_s`` is how long the intent had waited in the outbox when claimed. Each
    entry gets that plus the time spent on the operations before it, so it can be
    refused as stale; exits, cancels and reconciliation ignore it, because a
    close that waited is still worth sending.

    An operation refused for a reason that is about IT (no price limit, an
    untradable market, slippage) is recorded and skipped; the others still
    run. One bad entry used to reject the whole intent, so the wake's other
    entries — and its exits — never executed. When every operation is refused
    the intent is rejected as a whole, as before. Account-wide refusals (kill
    switch, trading blocked, wallet) and retryable failures still stop the
    intent: those are not about one operation, and operations replay
    idempotently on retry.
    """
    from agents.lifecycle import push_current_open_positions
    from agents.store import AgentRegistry
    from agents.wallet_reconcile import reconcile_live_agent

    claimed_at = time.monotonic()
    registry = AgentRegistry(intent.user_id)
    config = registry.get(intent.agent_id)
    if config is None:
        raise ExecutionIntentRejected("agent no longer exists")
    if str(getattr(config, "trading_mode", "paper")).lower() != "live":
        raise ExecutionIntentRejected("agent is not in live mode")

    from trading.submissions import SubmissionUncertain

    mutated = False
    rejected: list[dict[str, str]] = []
    uncertain: SubmissionUncertain | None = None
    rejections = _operation_rejections()
    operations = intent.operations or [{
        "operation_id": intent.intent_id,
        "kind": "enter",
        "condition_id": intent.condition_id,
        "side": intent.side,
        "stake_usd": intent.stake_usd,
    }]
    for operation_raw in operations:
        # The worker records run context once on the envelope. Keep the
        # operation venue-free while forwarding the context into CP's audit
        # commit for every lifecycle action.
        operation = dict(operation_raw)
        operation_context = operation.get("context")
        operation["context"] = {
            **(intent.context if isinstance(intent.context, dict) else {}),
            **(operation_context if isinstance(operation_context, dict) else {}),
        }
        kind = str(operation.get("kind") or "").lower()
        try:
            if kind == "reconcile":
                summary = await reconcile_live_agent(registry, config)
                if summary.get("confirmed") or summary.get("closed"):
                    mutated = True
            elif kind == "enter":
                current_age_s = None if age_s is None else age_s + time.monotonic() - claimed_at
                await _enter(
                    registry, config, operation, intent_id=intent.intent_id,
                    intent_age_s=current_age_s,
                )
                mutated = True
            elif kind == "adjust":
                # Set first: a refused revision has still changed the position.
                mutated = True
                await _adjust(registry, config, operation)
            elif kind == "exit":
                await _exit(registry, config, operation)
                mutated = True
            elif kind == "cancel":
                await _cancel(registry, config, operation)
                mutated = True
            elif kind == "redeem":
                await _redeem(registry, config, operation)
                mutated = True
            else:  # guarded by contract validation; keeps this module safe alone.
                raise ExecutionIntentRejected(f"unsupported execution operation {kind!r}")
        except SubmissionUncertain as exc:
            # About this order alone: the operations behind it still run, and the
            # intent is retried (then set aside) for this one.
            uncertain = uncertain or exc
        except rejections as exc:
            operation_id = str(operation.get("operation_id") or "")
            logger.warning(
                "execution operation rejected intent_id=%s operation=%s kind=%s: %s",
                intent.intent_id,
                operation_id,
                kind,
                exc,
            )
            rejected.append({"operation_id": operation_id, "kind": kind, "error": str(exc)[:200]})
        except _intent_rejections() as exc:
            # An account-wide refusal stops the intent. After an uncertain order
            # it must not reject it: that order may exist, so it is still
            # retried and reported, with this refusal alongside.
            if uncertain is None:
                raise
            logger.warning(
                "execution intent stopped intent_id=%s kind=%s: %s", intent.intent_id, kind, exc
            )
            rejected.append({
                "operation_id": str(operation.get("operation_id") or ""), "kind": kind,
                "error": str(exc)[:200],
            })
            break
        except Exception as exc:  # noqa: BLE001
            # Same for an ordinary failure: raised on, it would replace the
            # uncertain order, so its retries would never reach the owner.
            if uncertain is None:
                raise
            logger.warning(
                "execution operation failed after an uncertain order intent_id=%s kind=%s: %s",
                intent.intent_id, kind, exc,
            )
            rejected.append({
                "operation_id": str(operation.get("operation_id") or ""), "kind": kind,
                "error": f"not completed: {exc}"[:200],
            })
            break
    if mutated:
        push_current_open_positions(
            registry, user_id=config.user_id, agent_id=config.agent_id
        )
    if uncertain is not None:
        uncertain.rejected = rejected
        raise uncertain
    if rejected and len(rejected) == len(operations):
        raise ExecutionIntentRejected(
            "; ".join(f"{r['kind']} {r['operation_id']}: {r['error']}" for r in rejected)
        )
    return rejected


_OUTCOME_NOT_RECORDED = "execution outcome was not recorded"


async def _record_outcome_or_give_up(
    intent: OrderIntentV1, rejected: list[dict[str, str]], *, error: str = ""
) -> dict[str, Any] | None:
    """Persist an intent's outcome, retrying in place; None once the cap is spent.

    Retries stay inside this drain pass. Re-queuing the outbox row would run the
    intent again and re-submit orders that already went through.
    """
    from trading.config import execution_outcome_max_attempts
    from trading.execution_outcome import record_outcome

    limit = execution_outcome_max_attempts()
    for attempt in range(1, limit + 1):
        try:
            return await record_outcome(intent, rejected, error=error)
        except Exception:  # noqa: BLE001
            logger.exception(
                "execution outcome persistence failed intent_id=%s attempt=%d/%d",
                intent.intent_id,
                attempt,
                limit,
            )
            if attempt < limit:
                await asyncio.sleep(min(2.0 * attempt, 10.0))
    return None


async def process_pending_execution_intents(*, limit: int = 100) -> None:
    """Drain durable intents. Only this control-plane process retries them."""
    from fleet.route_store import get_route_store

    store = get_route_store(require=False)
    if store is None:
        return
    rows = await asyncio.to_thread(store.list_pending_execution_intents, limit=limit)
    for candidate in rows:
        intent_id = str(candidate.get("intent_id") or "").strip()
        if not intent_id:
            continue
        row = await asyncio.to_thread(store.claim_execution_intent, intent_id)
        if row is None:
            continue
        try:
            raw = row.get("intent")
            if not isinstance(raw, dict):
                raise ExecutionIntentRejected("persisted execution intent is invalid")
            intent = OrderIntentV1.from_dict(raw)
            if intent.intent_id != intent_id:
                raise ExecutionIntentRejected("persisted intent id mismatch")
            rejected = await _process_intent(intent, age_s=_age_seconds(row.get("created_at")))
            partial = "; ".join(
                f"rejected {r['kind']} {r['operation_id']}: {r['error']}" for r in rejected
            )
            outcome = await _record_outcome_or_give_up(intent, rejected)
            if outcome is None:
                # Orders may already have gone through, so the intent is terminal, not retried.
                await asyncio.to_thread(
                    store.mark_execution_intent_complete,
                    intent_id,
                    error="; ".join(
                        part for part in (partial, _OUTCOME_NOT_RECORDED) if part
                    ),
                )
            elif outcome["status"] == "rejected":
                await asyncio.to_thread(store.mark_execution_intent_rejected, intent_id, error=partial)
            else:
                await asyncio.to_thread(store.mark_execution_intent_complete, intent_id, error=partial)
        except _intent_rejections() as exc:
            logger.warning("execution intent rejected intent_id=%s: %s", intent_id, exc)
            error = str(exc)
            if isinstance(row.get("intent"), dict):
                try:
                    parsed = OrderIntentV1.from_dict(row["intent"])
                except ContractsValidationError:
                    parsed = None
                if parsed is not None and parsed.intent_id == intent_id:
                    if await _record_outcome_or_give_up(parsed, [], error=error) is None:
                        error = f"{error}; {_OUTCOME_NOT_RECORDED}"
            await asyncio.to_thread(store.mark_execution_intent_rejected, intent_id, error=error)
        except Exception as exc:  # noqa: BLE001
            logger.exception("execution intent retryable failure intent_id=%s", intent_id)
            from trading.submissions import SubmissionUncertain

            uncertain_failure = isinstance(exc, SubmissionUncertain)
            attempts = int(row.get("attempt_count") or 0)
            since = uncertain_since(row.get("last_error")) if uncertain_failure else None
            if uncertain_failure and since is None:
                attempts, since = 0, time.time()  # the failures before this were something else
            attempts += 1
            if uncertain_failure and attempts >= UNCERTAIN_ORDER_ATTEMPTS:
                logger.critical("execution intent requires venue reconciliation intent_id=%s: %s", intent_id, exc)
                reported = await report_uncertain_order(
                    OrderIntentV1.from_dict(row["intent"]), str(exc), getattr(exc, "rejected", None)
                )
                if uncertain_order_settled(attempts, reported, time.time() - since):
                    await asyncio.to_thread(store.mark_execution_intent_uncertain, intent_id,
                                            attempt_count=attempts, error=str(exc))
                    continue
                # Not reported: stays pending so the report is tried again. A
                # retry replays the journal; it never sends the order again.
            await asyncio.to_thread(
                store.mark_execution_intent_attempt,
                intent_id,
                attempt_count=attempts,
                error=uncertain_error(since, exc) if uncertain_failure else str(exc)[:500],
            )
