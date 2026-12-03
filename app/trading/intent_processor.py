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
        from api.routers.internal_trading import _commit_live_entry

        context = operation.get("context") if isinstance(operation.get("context"), dict) else {}
        await _commit_live_entry(
            registry=registry, config=config, record=record, requested=request.size,
            position_raw=_entry_position(config, operation, request, maximum).to_dict(),
            trigger_id=str(context.get("trigger_id") or ""), run_id=str(context.get("run_id") or ""),
            conviction=operation.get("confidence"),
        )
        return

    _assert_entry_not_stale(intent_age_s)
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
            # that sat behind a slow gate until its price was long gone.
            expires_at=int(time.time() + order_intent_ttl_s()),
        )
    except ValueError as exc:  # pydantic's ValidationError is one
        raise ExecutionIntentRejected(f"entry builds an invalid order: {exc}") from exc
    position = _entry_position(config, operation, request, maximum, market=market)
    record = await executor.execute_order(config, request, stake_usd=stake_usd)
    from api.routers.internal_trading import _commit_live_entry

    context = operation.get("context") if isinstance(operation.get("context"), dict) else {}
    await _commit_live_entry(
        registry=registry, config=config, record=record, requested=shares,
        position_raw=position.to_dict(), trigger_id=str(context.get("trigger_id") or ""),
        run_id=str(context.get("run_id") or ""), conviction=operation.get("confidence"),
    )


def _assert_entry_not_stale(age_s: float | None) -> None:
    """Refuse an entry whose intent waited in the outbox past the age limit.

    Runs after the prior-submission replay in ``_enter``: an order that already
    went out must still be recovered and booked, however old, and only a NEW
    order is a fresh bet on a stale price. ``None`` (the row's age could not be
    read) does not expire an entry; ``_age_seconds`` logs when that happens.
    """
    from trading.config import execution_intent_entry_max_age_s

    if age_s is None:
        return
    limit = execution_intent_entry_max_age_s()
    if float(age_s) > limit:
        raise ExecutionIntentRejected(
            f"entry waited {int(float(age_s))}s in the queue, past the {int(limit)}s limit; "
            "the price it was decided at is stale"
        )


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
        return str(record.exchange_order_id or "")
    executor = LocalExecutor(registry)
    failure = await cancel_resting_sell(executor, config, position)
    if failure:
        raise RuntimeError(failure)
    position.exit_plan = list(exit_plan or [])
    return await _maybe_place_target_sell(SimpleNamespace(config=config), executor, position,
                                          submission_key=submission_key)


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
    if operation.get("exit_conditions") is not None:
        patch["exit_plan"] = list(operation.get("exit_conditions") or [])
        # The take-profit rests on the exchange, so a revised level has to move
        # the order too — otherwise the book says one price and the venue fills
        # at the old one. A revised stop needs no order: the book worker checks it.
        if take_profit_price(patch["exit_plan"]) != take_profit_price(position.exit_plan):
            revision = operation.get("operation_id") or hashlib.sha256(
                repr(patch["exit_plan"]).encode()
            ).hexdigest()
            patch["target_sell_order_id"] = await _replace_take_profit(
                registry, config, position, patch["exit_plan"],
                submission_key=f"{position.position_id}:target:{revision}",
            )
    if str(operation.get("thesis") or "").strip():
        patch["current_thesis"] = str(operation["thesis"])
    if operation.get("confidence") is not None:
        patch["current_conviction"] = operation["confidence"]
    registry.apply_position_patch(patch)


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
        raise RuntimeError(deferred)


async def _cancel(registry: Any, config: Any, operation: dict[str, Any]) -> None:
    from trading.executor import LocalExecutor

    position = _find_position(registry, config, operation)
    order_id = str(getattr(position, "target_sell_order_id", "") or "")
    if not order_id:
        return
    result = await LocalExecutor(registry).cancel_order(config, order_id)
    if not result.success:
        raise RuntimeError(result.message or "cancel refused")
    position.target_sell_order_id = ""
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

    ``age_s`` is how long the intent has waited in the outbox. It reaches each
    operation so an entry can be refused as stale; exits, cancels and
    reconciliation ignore it, because a close that waited is still worth
    sending.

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

    registry = AgentRegistry(intent.user_id)
    config = registry.get(intent.agent_id)
    if config is None:
        raise ExecutionIntentRejected("agent no longer exists")
    if str(getattr(config, "trading_mode", "paper")).lower() != "live":
        raise ExecutionIntentRejected("agent is not in live mode")

    mutated = False
    rejected: list[dict[str, str]] = []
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
                await _enter(
                    registry, config, operation, intent_id=intent.intent_id, intent_age_s=age_s
                )
                mutated = True
            elif kind == "adjust":
                await _adjust(registry, config, operation)
                mutated = True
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
    if mutated:
        push_current_open_positions(
            registry, user_id=config.user_id, agent_id=config.agent_id
        )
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
            attempts = int(row.get("attempt_count") or 0) + 1
            await asyncio.to_thread(
                store.mark_execution_intent_attempt,
                intent_id,
                attempt_count=attempts,
                error=str(exc)[:500],
            )
