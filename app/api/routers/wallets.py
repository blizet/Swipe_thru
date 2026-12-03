"""Wallet similarity and user wallet management."""
from __future__ import annotations

from fastapi import APIRouter

from api.deps import (
    AgentRegistry,
    AuthedUser,
    Depends,
    JSONResponse,
    Request,
    _user_wallet_payload,
    asyncio,
    config_status,
    fetch_similar_wallets,
    get_current_user,
    logger,
    normalize_wallet_address,
    zep,
)

router = APIRouter()


@router.get("/api/wallets/{wallet_address}/similar")
async def wallet_similar(
    wallet_address: str,
    request: Request,
):
    """Similar wallets by market overlap — metrics always included."""
    if not config_status.ready:
        return JSONResponse({"error": "not configured"}, status_code=503)

    if not normalize_wallet_address(wallet_address):
        return JSONResponse({"error": "Invalid wallet address."}, status_code=400)

    sort = str(request.query_params.get("sort") or "overlap").strip()
    if sort not in {"overlap", "overlap_profitable"}:
        sort = "overlap"
    window = str(request.query_params.get("window") or "all_time").strip() or "all_time"
    try:
        limit = int(request.query_params.get("limit") or 20)
    except ValueError:
        limit = 20

    payload = await fetch_similar_wallets(
        wallet_address,
        sort=sort,
        limit=max(1, min(limit, 50)),
        window=window,
    )
    if payload.get("error"):
        return JSONResponse(payload, status_code=400)
    return JSONResponse(payload)


@router.get("/api/user/wallet")
async def user_wallet(user: AuthedUser = Depends(get_current_user)):
    """This user's one trading wallet: address, balance, and allocation.

    User-scoped, not agent-scoped: every agent an owner runs shares one wallet,
    so the owner tops up a single address. ``allocated_usd`` is the sum of the
    live agents' ``starting_capital_usd``, which is what bounds each of them —
    if it exceeds the balance those agents cannot all trade, and the UI needs to
    say so before the venue does.

    Read-only. No signature, no Privy call: just an ``eth_call`` of
    ``balanceOf`` against the public RPC.
    """
    if not config_status.ready:
        return JSONResponse({"error": "not configured"}, status_code=503)
    return JSONResponse(await _user_wallet_payload(user.user_id))


@router.post("/api/user/wallet")
async def user_wallet_provision(user: AuthedUser = Depends(get_current_user)):
    """Create this user's one trading wallet on demand.

    The explicit wallet boundary: agents can only be created live or switched
    to live once this exists and its balance covers the requested allocation.
    Idempotent — an already-provisioned wallet is just returned with its
    current state, so the UI can offer a single "Top up wallet" click whether
    or not the wallet exists yet.
    """
    if not config_status.ready:
        return JSONResponse({"error": "not configured"}, status_code=503)
    # Trading state lives on user_profiles. Create the required profile row
    # before provisioning records Privy's durable identifiers.
    from storage.user_profile_store import ensure_user_profile

    ensure_user_profile(user)
    registry = AgentRegistry(user.user_id, zep=zep)

    from trading.wallet_provisioning import provision_user_wallet

    error = await provision_user_wallet(registry, user_id=user.user_id)
    if error:
        return JSONResponse({"error": error}, status_code=502)
    return JSONResponse(await _user_wallet_payload(user.user_id))


@router.post("/api/user/wallet/withdraw-address")
async def user_wallet_bind_withdraw_address(
    request: Request, user: AuthedUser = Depends(get_current_user)
):
    """Bind the one address this user's withdrawals may go to.

    Write-once. The whole point of the control is that an attacker holding a
    session cannot redirect funds, so changing it is deliberately not possible
    here.
    """
    if not config_status.ready:
        return JSONResponse({"error": "not configured"}, status_code=503)
    body = await request.json()
    if not isinstance(body, dict):
        return JSONResponse({"error": "invalid body"}, status_code=400)
    registry = AgentRegistry(user.user_id, zep=zep)

    from trading.wallet_transfer import WalletTransferError, bind_withdraw_address

    try:
        bound = await asyncio.to_thread(
            bind_withdraw_address, registry, str(body.get("address") or "")
        )
    except WalletTransferError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    except Exception as exc:  # noqa: BLE001
        logger.error("withdraw address binding failed user_id=%s: %s", user.user_id, exc)
        return JSONResponse({"error": "Could not bind the address."}, status_code=502)
    return JSONResponse({"action": "withdraw_address_bound", "withdraw_to": bound})


@router.post("/api/user/wallet/withdraw")
async def user_wallet_withdraw(user: AuthedUser = Depends(get_current_user)):
    """Retired: it moved pUSD without the treasury ledger, hold or enable flag.

    ``POST /api/treasury/withdraw`` is the one withdrawal path. It checks
    ``TREASURY_MOVEMENTS_ENABLED``, holds the amount and records the movement.
    """
    return JSONResponse(
        {"error": "This route has been replaced by POST /api/treasury/withdraw."},
        status_code=410,
    )
