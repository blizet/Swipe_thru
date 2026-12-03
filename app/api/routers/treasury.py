"""The user's money: portfolio, Add Funds, sync and withdrawals.

Every route is user-scoped and reads the treasury ledger (``treasury.service``).
Deposits are credited by a balance sync, never by anything the browser says;
``POST /api/treasury/sync`` only asks for that sync to run now.
"""
from __future__ import annotations

from fastapi import APIRouter

from contracts.market_ref import VENUE_POLYMARKET
from api.deps import (
    AgentRegistry,
    AuthedUser,
    Depends,
    JSONResponse,
    Request,
    config_status,
    get_current_user,
    logger,
    zep,
)

router = APIRouter()


def _service():
    from treasury.service import get_treasury_service

    return get_treasury_service()


async def _body(request: Request) -> dict | None:
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return None
    return body if isinstance(body, dict) else None


@router.get("/api/treasury/portfolio")
async def treasury_portfolio(user: AuthedUser = Depends(get_current_user)):
    """Cash in the Polymarket account (available, held, last on-chain read),
    recent movements, open positions, and totals."""
    if not config_status.ready:
        return JSONResponse({"error": "not configured"}, status_code=503)
    try:
        return JSONResponse(await _service().portfolio(user.user_id))
    except Exception as exc:  # noqa: BLE001
        logger.error("treasury portfolio failed user_id=%s: %s", user.user_id, exc)
        return JSONResponse({"error": "Could not load your portfolio."}, status_code=502)


@router.post("/api/treasury/accounts")
async def treasury_accounts(user: AuthedUser = Depends(get_current_user)):
    """Add Funds: create the Polymarket Deposit Wallet this user is funded on.

    Idempotent. A failure is named in ``errors``.
    """
    if not config_status.ready:
        return JSONResponse({"error": "not configured"}, status_code=503)
    from storage.user_profile_store import ensure_user_profile
    from trading.wallet_provisioning import provision_treasury_accounts

    ensure_user_profile(user)
    registry = AgentRegistry(user.user_id, zep=zep)
    errors = await provision_treasury_accounts(registry, user_id=user.user_id)
    payload = await _service().portfolio(user.user_id)
    payload["errors"] = errors
    if errors and not payload.get("provisioned"):
        return JSONResponse(payload, status_code=502)
    return JSONResponse(payload)


@router.post("/api/treasury/sync")
async def treasury_sync(user: AuthedUser = Depends(get_current_user)):
    """Read this user's balances now and credit anything that arrived."""
    if not config_status.ready:
        return JSONResponse({"error": "not configured"}, status_code=503)
    service = _service()
    try:
        decisions = await service.sync_user(user.user_id)
    except Exception as exc:  # noqa: BLE001
        logger.error("treasury sync failed user_id=%s: %s", user.user_id, exc)
        return JSONResponse({"error": "Could not refresh your balances."}, status_code=502)
    payload = await service.portfolio(user.user_id)
    payload["sync"] = decisions
    return JSONResponse(payload)


@router.post("/api/treasury/withdraw")
async def treasury_withdraw(request: Request, user: AuthedUser = Depends(get_current_user)):
    """Withdraw pUSD from the Polymarket account to the bound address.

    ``idempotency_key`` makes a repeated submit (a double click, a retry after a
    dropped response) return the first withdrawal instead of starting another.
    """
    if not config_status.ready:
        return JSONResponse({"error": "not configured"}, status_code=503)
    body = await _body(request)
    if body is None:
        return JSONResponse({"error": "invalid body"}, status_code=400)
    from treasury.movements import MovementRefused

    try:
        movement = await _service().request_withdrawal(
            user.user_id,
            venue=str(body.get("venue") or VENUE_POLYMARKET),
            amount=str(body.get("amount") or ""),
            idempotency_key=str(body.get("idempotency_key") or ""),
        )
    except MovementRefused as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    except Exception as exc:  # noqa: BLE001
        logger.error("treasury withdrawal failed user_id=%s: %s", user.user_id, exc)
        return JSONResponse({"error": "Withdrawal failed."}, status_code=502)
    return JSONResponse(
        {
            "action": "treasury_withdrawal",
            "id": movement.movement_id,
            "status": movement.status,
            "error": movement.error,
        },
        status_code=400 if movement.status == "failed" else 200,
    )
