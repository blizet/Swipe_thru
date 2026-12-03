"""Durable at-most-once venue submission, independent of outbox leases.

There is no atomic transaction spanning Postgres and the exchange. A crash or
lost response after the claim is therefore uncertain, never permission to send
again. An operator must reconcile that row using venue orders/trades.
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any
from uuid import uuid4

from trading.domain.models import OrderRecord, OrderRequest
from trading.domain.order_state import OrderStatus


logger = logging.getLogger(__name__)


class SubmissionUncertain(RuntimeError):
    """The request may already exist at the venue; automatic resend is unsafe."""


def submission_request(request: OrderRequest) -> dict[str, Any]:
    # Transport deadlines and tracing IDs can change on replay; economics cannot.
    raw = request.model_dump(mode="json", exclude={"expires_at", "correlation_id"})
    for key in ("price", "size"):
        value = getattr(request, key)
        raw[key] = format(value.normalize(), "f") if value is not None else None
    return raw


async def replay_submission(
    store: Any, *, user_id: str, agent_id: str, request: OrderRequest
) -> OrderRecord | None:
    row = await asyncio.to_thread(store.get_order_submission, request.idempotency_key)
    if row is None:
        return None
    if (row["user_id"], row["agent_id"], row["request"]) != (
        user_id, agent_id, submission_request(request)
    ):
        raise ValueError("order idempotency key reused with a different owner or request")
    if row["status"] == "submitted" and isinstance(row.get("record"), dict):
        return OrderRecord.model_validate(row["record"])
    raise SubmissionUncertain(
        f"order {request.idempotency_key} is {row['status']}; reconcile with the venue before resubmitting"
    )


def _refused_record(request: OrderRequest, reason: str) -> OrderRecord:
    return OrderRecord(
        id=str(uuid4()), token_id=request.token_id, condition_id=request.condition_id,
        market_id=request.market_id, side=request.side, price=request.price, size=request.size,
        order_type=request.order_type, status=OrderStatus.FAILED,
        correlation_id=request.correlation_id, raw={"message": reason[:300]},
    )


async def submit_once(
    store: Any, *, user_id: str, agent_id: str, request: OrderRequest,
    submit: Callable[[], Awaitable[OrderRecord]],
) -> OrderRecord:
    if store is None:
        return await submit()
    if not request.idempotency_key:
        raise ValueError("durable live orders require an idempotency key")
    won = await asyncio.to_thread(
        store.begin_order_submission, request.idempotency_key,
        user_id=user_id, agent_id=agent_id, request=submission_request(request),
    )
    if not won:
        record = await replay_submission(store, user_id=user_id, agent_id=agent_id, request=request)
        if record is None:
            raise SubmissionUncertain("submission claim exists but could not be read")
        return record
    # Once claimed, even cancellation or a failed journal write must not cause
    # another send. A row left 'submitting' is also an uncertain outcome.
    try:
        record = await submit()
    except Exception as exc:
        # One exception to that: a signing failure happens before the POST, so
        # the order provably never left. Keeping its claim made every retry
        # "uncertain" and stranded the entry even after Privy recovered. If the
        # release itself fails the claim stays, which is the safe direction.
        from trading.clients.polymarket_adapter import failed_before_send, venue_refusal

        release = getattr(store, "release_order_submission", None)
        if release is not None and failed_before_send(exc):
            try:
                await asyncio.to_thread(release, request.idempotency_key)
            except Exception:  # noqa: BLE001
                logger.exception("could not release the claim of an unsent order key=%s", request.idempotency_key)
            raise
        # A refused order is a known answer, not an uncertain one: journal it so
        # the caller sees why, and may send a new one where that makes sense.
        reason = venue_refusal(exc)
        if reason is None:
            raise
        logger.warning("order refused key=%s: %s", request.idempotency_key, reason)
        record = _refused_record(request, reason)
    await asyncio.to_thread(
        store.record_order_submission, request.idempotency_key, record.model_dump(mode="json")
    )
    return record
