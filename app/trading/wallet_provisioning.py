"""Provisions each user's Privy-custodied wallet: one EVM signer and its Polymarket Deposit Wallet.

There is no key generation here and no ciphertext anywhere. A wallet's signing
key is created inside Privy's TEE and never leaves it; Conduence holds only
handles plus one P-256 authorization key that is not in the database.

``provision_user_wallet`` is the Polymarket entry point:

1. Ask Privy for a wallet owned by Conduence's key quorum.
2. Record the handles, before anything else can fail.
3. Ask the SDK to derive and deploy that signer's Polymarket Deposit Wallet and
   set up trading approvals — both gasless, via the platform Builder API key.
4. Record the resolved Deposit Wallet address, which is what users fund.

``provision_treasury_accounts`` is the Add Funds entry point: the same
provisioning, reported as ``{venue: error}``.

One wallet per user, shared by every agent they own. Each agent's exposure is
bounded by its own ``scoring_policy.starting_capital_usd``, so the owner tops up
a single address no matter how many agents they run. This also keeps Conduence
to one Polymarket account per person, which their retail terms require.
"""
from __future__ import annotations

import logging
from typing import Any

from trading.clients.polymarket_adapter import UnifiedClientAdapter
from trading.config import builder_api_key

logger = logging.getLogger(__name__)


async def _deploy_and_approve(signer: Any, api_key: Any) -> str:
    """Deploy (if needed) the signer's Deposit Wallet and set up trading
    approvals. Returns the resolved Deposit Wallet address.

    ``wallet=None`` lets the SDK derive the Deposit Wallet from the signer — it
    is CREATE2-derived, which is why the signer can never be rotated without
    stranding the funds. ``setup_trading_approvals`` is idempotent SDK-side and
    runs once per wallet, not once per agent.
    """
    adapter = await UnifiedClientAdapter.create_secure(
        signer=signer, wallet=None, api_key=api_key
    )
    try:
        wallet_address = adapter.wallet_address
        await adapter.setup_trading_approvals()
        return wallet_address
    finally:
        await adapter.aclose()


async def provision_user_wallet(registry: Any, *, user_id: str) -> str | None:
    """Idempotently give ``user_id`` one Privy-custodied Polymarket wallet.

    Returns ``None`` on success, including the already-provisioned no-op, so
    callers may invoke it idempotently from the wallet route (``POST
    /api/user/wallet``). Agent creation and live-mode switches deliberately do
    NOT call it: they require the wallet to already exist and its balance to
    cover the requested allocation.

    Ownership is deliberately staged. The wallet is created owned by Conduence's
    app-level key quorum (``PRIVY_OWNER_QUORUM_ID``), because
    ``PATCH /v1/wallets`` requires the *owner's* signature — a signer-only
    Conduence could never rotate its own authorization key or adjust the signer
    set, and creation is the only zero-touch window. Adding the user's Privy
    identity to that quorum later makes it 1-of-2 without changing the EOA, and
    therefore without changing the CREATE2-derived Deposit Wallet address. That
    ordering keeps user co-ownership a later decision rather than a foreclosed
    one.

    No ``policy_ids``: the policy ``method`` enum has no ``secp256k1_sign`` and
    the engine default-denies any method a policy does not name, so an
    enumerating policy would refuse every order. Risk enforcement stays in
    ``TradingService``, which is where it already lives.
    """
    from trading.config import privy_config
    from trading.signers import PrivySigner

    existing = registry.load_user_wallet()
    if existing and str(existing.get("wallet_address") or "").strip():
        return None

    api_key = builder_api_key()
    if api_key is None:
        return (
            "Cannot provision a trading wallet: POLYMARKET_BUILDER_API_KEY/"
            "_SECRET/_PASSPHRASE are not configured."
        )
    cfg = privy_config()
    if cfg is None:
        return (
            "Cannot provision a trading wallet: PRIVY_APP_ID/_APP_SECRET/"
            "_AUTHORIZATION_KEY/_OWNER_QUORUM_ID are not configured."
        )

    client = _privy_client(cfg)
    created = _ensure_evm_signer(client, registry, cfg, user_id=user_id, existing=existing)
    if isinstance(created, str):
        return created
    wallet_id, signer_address = created

    signer = PrivySigner(client, wallet_id=wallet_id, address=signer_address)
    try:
        wallet_address = await _deploy_and_approve(signer, api_key)
    except Exception as exc:  # noqa: BLE001
        logger.error("deposit wallet deployment failed user_id=%s: %s", user_id, exc)
        return f"Could not deploy the Deposit Wallet: {exc}"

    try:
        registry.save_user_wallet(
            privy_wallet_id=wallet_id, wallet_address=wallet_address
        )
    except Exception as exc:  # noqa: BLE001
        logger.error("user wallet address write failed user_id=%s: %s", user_id, exc)
        return f"Could not record the Deposit Wallet address: {exc}"
    return None


def _privy_client(cfg: Any) -> Any:
    from clients.privy import PrivyClient
    from trading.config import privy_timeout_s

    return PrivyClient(
        app_id=cfg.app_id,
        app_secret=cfg.app_secret,
        authorization_key=cfg.authorization_key,
        timeout_s=privy_timeout_s(),
    )


def _ensure_evm_signer(
    client: Any, registry: Any, cfg: Any, *, user_id: str, existing: dict[str, Any] | None
) -> tuple[str, str] | str:
    """The user's EVM wallet handles, creating the wallet once. A string is an error.

    This EOA signs for the Polymarket Deposit Wallet, so it is needed before
    the user can be funded.
    """
    from clients.privy import PrivyError

    wallet_id = str((existing or {}).get("privy_wallet_id") or "").strip()
    signer_address = str((existing or {}).get("signer_address") or "").strip()
    if wallet_id and signer_address:
        return wallet_id, signer_address

    try:
        created = client.create_wallet(
            owner_id=cfg.owner_quorum_id, external_id=user_id
        )
    except PrivyError as exc:
        logger.error("privy wallet creation failed user_id=%s: %s", user_id, exc)
        return f"Could not create a trading wallet: {exc}"

    wallet_id = str(created.get("id") or "").strip()
    signer_address = str(created.get("address") or "").strip()
    if not wallet_id or not signer_address:
        return "Privy returned a wallet with no id or address."

    # Persist the handles BEFORE deployment. Deployment is gasless and
    # retryable; a wallet Privy has created but we have not recorded is not
    # — ``external_id`` is unique per app, so a retry would collide rather
    # than return the wallet we already made. Resuming from a recorded
    # handle above is the other half of that.
    try:
        registry.save_user_wallet(
            privy_wallet_id=wallet_id,
            owner_quorum_id=cfg.owner_quorum_id,
            signer_address=signer_address,
            wallet_address="",
        )
    except Exception as exc:  # noqa: BLE001
        logger.error("user wallet row write failed user_id=%s: %s", user_id, exc)
        return f"Could not record the trading wallet: {exc}"
    return wallet_id, signer_address


async def provision_treasury_accounts(registry: Any, *, user_id: str) -> dict[str, str]:
    """The one account a user is funded on: the Polymarket Deposit Wallet.

    Creates the Privy EVM signer and the Deposit Wallet where missing, exactly as
    ``provision_user_wallet`` does. Returns ``{}`` on success and
    ``{"polymarket": error}`` when it could not be provisioned.
    """
    from contracts.market_ref import VENUE_POLYMARKET

    error = await provision_user_wallet(registry, user_id=user_id)
    return {VENUE_POLYMARKET: error} if error else {}


__all__ = [
    "provision_treasury_accounts",
    "provision_user_wallet",
]
