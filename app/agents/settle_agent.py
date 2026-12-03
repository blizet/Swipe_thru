"""The owner's close button for a live position.

Closing is otherwise the agent's job: the reserved book worker decides exits,
and its settlement handles market resolution and live stops. This is the one
close a person commands directly, from the UI. It runs entirely in the control
plane, which is the only place wallet credentials exist.
"""
from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)


async def close_position_on_demand(
    *,
    registry: Any,
    config: Any,
    position_id: str,
) -> dict[str, Any]:
    """Close one open live position at market, on the owner's command.

    Runs entirely in the control plane and reuses the same venue unwind as every
    other live close (``trading.settlement.book_live_exit``): cancel the resting
    take-profit sell, then FAK-sell everything at whatever the venue offers — or
    redeem when the market already resolved. Nothing here ever touches a sandbox:
    closing is control-plane work end to end. The row it writes is what the
    next wake reads, because the dispatcher puts the current book in the wake
    envelope. Trigger ingestion and routes are never touched.

    The agent-level ``trading_paused`` flag does not block a close: it stops
    the agent from trading, while this is the owner's own risk-reducing
    command. The platform kill switch and live-arming are environment checks
    deep in the trading service and still refuse when the desk is halted.
    """
    import copy

    from agents.config import normalize_trading_mode
    from trading.live import (
        STATUS_CLOSING,
        STATUS_PENDING,
        STATUS_SUBMITTING,
    )
    from trading.settlement import book_live_exit
    from trading.stop_index import STATUS_STOPPING

    ref = str(position_id or "").strip()
    if not ref:
        return {
            "status": "refused",
            "position_id": "",
            "reason": "position_id is required",
        }

    try:
        open_rows = registry.list_simulated_positions(
            agent_id=config.agent_id, status="open"
        )
    except Exception as exc:  # noqa: BLE001
        return {
            "status": "refused",
            "position_id": ref,
            "reason": f"load failed: {exc}",
        }

    position = next(
        (
            p
            for p in open_rows
            if str(p.position_id or "").strip() == ref
            or str(p.condition_id or "").strip().lower() == ref.lower()
        ),
        None,
    )
    if position is None:
        return {
            "status": "not_found",
            "position_id": ref,
            "reason": "position is not open",
        }

    if normalize_trading_mode(config.trading_mode) != "live":
        return {
            "status": "refused",
            "position_id": position.position_id,
            "reason": "manual close only applies to live positions",
        }

    live_status = str(position.live_order_status or "")
    if live_status in {STATUS_SUBMITTING, STATUS_PENDING}:
        return {
            "status": "refused",
            "position_id": position.position_id,
            "reason": "entry order still in flight; try again shortly",
        }
    if live_status == STATUS_CLOSING:
        return {
            "status": "refused",
            "position_id": position.position_id,
            "reason": "exit already in flight; awaiting price reconcile",
        }
    if live_status == STATUS_STOPPING:
        return {
            "status": "refused",
            "position_id": position.position_id,
            "reason": "stop-loss exit already in flight",
        }

    exec_config = config
    if getattr(config, "trading_paused", False):
        exec_config = copy.copy(config)
        exec_config.trading_paused = False

    position.exit_reason = "manual_close"
    position.exit_criteria_met = [
        {"type": "manual_close", "summary": "Closed manually by the owner from the UI"}
    ]
    deferred, exit_order_id = await book_live_exit(registry, exec_config, position)

    if position.status == "closed":
        status, reason = "closed", ""
    elif position.live_order_status == STATUS_CLOSING:
        status, reason = "closing", deferred
    else:
        status, reason = "deferred", deferred or "live exit deferred"

    registry.save_simulated_position(position)

    # Telegram: the owner commanded this close from the UI, but the alert and
    # the activity-log row still belong to the lifecycle feed. Best-effort and
    # de-duped by (position_id, exit_at) — see notifications.telegram_delivery.
    if position.status == "closed":
        try:
            from notifications.telegram_delivery import record_position_close

            record_position_close(
                position,
                source="manual",
                agent_name=str(getattr(config, "name", "") or ""),
                trading_mode=str(getattr(config, "trading_mode", "") or ""),
                exit_kind="manual",
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("manual close notify failed position=%s: %s", ref, exc)

    return {
        "status": status,
        "position_id": position.position_id,
        "reason": reason,
        "exit_price": position.exit_price if position.status == "closed" else None,
        "realized_pnl_usd": (
            position.realized_pnl_usd if position.status == "closed" else None
        ),
        "exit_order_id": exit_order_id or position.exchange_order_id or "",
        "live_order_status": position.live_order_status or "",
    }
