"""Attach asynchronous execution refusals to their original research run."""

from __future__ import annotations
import asyncio
from typing import Any
from contracts.runtime.orders import OrderIntentV1
from contracts.runtime.run import now_iso


async def record_outcome(
    intent: OrderIntentV1, rejected: list[dict[str, str]], *, error: str = "", status: str = ""
) -> dict[str, Any]:
    """Merge one intent's result onto its run. ``status`` overrides the derived one."""
    actionable = [
        op for op in (intent.operations or []) if op.get("kind") != "reconcile"
    ]
    refused_ids = {row["operation_id"] for row in rejected}
    all_refused = bool(actionable) and all(
        op.get("operation_id") in refused_ids for op in actionable
    )
    status = status or (
        "rejected"
        if error or all_refused
        else "partially_rejected"
        if rejected
        else "processed"
    )
    message = error or "; ".join(
        f"{r['kind']} {r['operation_id']}: {r['error']}" for r in rejected
    )
    outcome = {
        "intent_id": intent.intent_id,
        "status": status,
        "error": message,
        "rejections": rejected,
        "updated_at": now_iso(),
    }
    run_id = str((intent.context or {}).get("run_id") or "")
    if not run_id:
        return outcome  # Legacy intents did not carry run context.
    from persistence import get_ledger
    from agents.agent_stream import publish
    from notifications.telegram_delivery import schedule_execution_rejection

    # Persist before the outbox becomes terminal; failures retry idempotently.
    merged = await asyncio.to_thread(
        get_ledger().update_run_execution,
        intent.user_id,
        intent.agent_id,
        run_id,
        outcome,
    )
    await publish(
        intent.agent_id,
        {
            "type": "execution_outcome",
            "run_id": run_id,
            "execution_outcome": merged or outcome,
        },
    )
    if message:
        schedule_execution_rejection(intent, run_id=run_id, outcome=outcome)
    return outcome
