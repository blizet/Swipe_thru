"""Moving funds out of a user's Privy-custodied Polymarket wallet.

Withdrawal is the highest-privilege thing this codebase does, and the only exit:
there is no key export, because the signing key lives in Privy's TEE and this
process never sees it. A user who wants out withdraws their pUSD.

Two controls, both server-side, because Privy's policy engine cannot cover the
signing path this uses (``secp256k1_sign`` is absent from its ``method`` enum,
and the engine default-denies anything a policy does not name):

**A bound destination.** Funds may only go to the one address the user bound to
their wallet. Without it, a stolen session, an XSS, or an IDOR on the route is a
drain — address validation alone stops a typo, not an attacker. Binding is
write-once here; changing it is a deliberate, separately-authorized act.

**A per-wallet lock.** Polymarket's gasless relayer batches carry a nonce, so
two concurrent withdrawals from one wallet can collide. CLOB *orders* are
off-chain signatures with no nonce and are safe concurrently; on-chain
operations are not.

That lock is ``trading.session``'s, not a local one. It has to be: redemption
takes the same nonce and goes through the session pool, so a lock held only
here would leave a withdrawal and a redeem free to collide. One lock per
wallet, covering every nonce-bearing operation, is the only version of this
control that holds.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from trading import session
from trading.clients.polymarket_adapter import UnifiedClientAdapter
from trading.config import builder_api_key
from trading.wallet_balance import PUSD_CONTRACT_ADDRESS

_ADDRESS_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")

#: pUSD uses 6 decimals, the same as the USDC backing it. Mirrors
#: ``trading.wallet_balance``, which reads it from the chain.
PUSD_DECIMALS = 6

class WalletTransferError(Exception):
    """A withdrawal or a destination binding was refused, or failed."""


@dataclass(frozen=True)
class WithdrawResult:
    transaction_hash: str
    amount: Decimal


def is_valid_evm_address(value: str) -> bool:
    return bool(_ADDRESS_RE.match(str(value or "").strip()))


def bind_withdraw_address(registry: Any, address: str) -> str:
    """Bind the one address this user's withdrawals may go to.

    Write-once. Re-binding to the same address is a no-op so a retry is safe;
    re-binding to a different one is refused, because an attacker who can change
    the destination has defeated the control entirely. Changing it deliberately
    is a separate, higher-friction operation that does not exist yet.
    """
    target = str(address or "").strip()
    if not is_valid_evm_address(target):
        raise WalletTransferError(f"'{address}' is not a valid wallet address")

    wallet = registry.load_user_wallet()
    if not wallet or not str(wallet.get("privy_wallet_id") or "").strip():
        raise WalletTransferError("no trading wallet has been provisioned yet")

    deposit_address = str(wallet.get("wallet_address") or "").strip()
    if deposit_address and target.lower() == deposit_address.lower():
        raise WalletTransferError(
            "the withdrawal address cannot be the trading wallet itself"
        )

    current = str(wallet.get("withdraw_to") or "").strip()
    if current:
        if current.lower() == target.lower():
            return current
        raise WalletTransferError(
            "a withdrawal address is already bound to this wallet and cannot be "
            "changed here"
        )

    registry.save_user_wallet(
        privy_wallet_id=str(wallet.get("privy_wallet_id") or ""), withdraw_to=target
    )
    return target


def _signer_for_wallet(registry: Any, wallet: dict[str, Any], *, reason: str) -> Any:
    from trading.config import privy_config, privy_timeout_s
    from clients.privy import PrivyClient
    from trading.signers import PrivySigner

    cfg = privy_config()
    if cfg is None:
        raise WalletTransferError(
            "PRIVY_APP_ID/_APP_SECRET/_AUTHORIZATION_KEY/_OWNER_QUORUM_ID are "
            "not configured"
        )
    wallet_id = str(wallet.get("privy_wallet_id") or "").strip()
    signer_address = str(wallet.get("signer_address") or "").strip()
    if not wallet_id or not signer_address:
        raise WalletTransferError("this wallet is not fully provisioned")

    registry.record_wallet_access(reason=reason)
    client = PrivyClient(
        app_id=cfg.app_id,
        app_secret=cfg.app_secret,
        authorization_key=cfg.authorization_key,
        timeout_s=privy_timeout_s(),
    )
    return PrivySigner(client, wallet_id=wallet_id, address=signer_address)


async def withdraw_pusd(
    registry: Any, *, to_address: str, amount: str
) -> WithdrawResult:
    """Send pUSD from this user's Deposit Wallet to their bound address. Gasless."""
    wallet = registry.load_user_wallet()
    if not wallet:
        raise WalletTransferError("no trading wallet has been provisioned yet")
    if not str(wallet.get("wallet_address") or "").strip():
        raise WalletTransferError("this wallet has no Deposit Wallet address yet")

    bound = str(wallet.get("withdraw_to") or "").strip()
    if not bound:
        raise WalletTransferError(
            "no withdrawal address is bound to this wallet. Bind the address you "
            "control before withdrawing."
        )
    requested = str(to_address or "").strip()
    if not is_valid_evm_address(requested):
        raise WalletTransferError(f"'{to_address}' is not a valid wallet address")
    if requested.lower() != bound.lower():
        raise WalletTransferError(
            "withdrawals may only go to the address bound to this wallet"
        )

    try:
        parsed_amount = Decimal(str(amount))
    except (InvalidOperation, ValueError) as exc:
        raise WalletTransferError(f"'{amount}' is not a valid pUSD amount") from exc
    if parsed_amount <= 0:
        raise WalletTransferError("amount must be greater than 0")

    api_key = builder_api_key()
    if api_key is None:
        raise WalletTransferError(
            "POLYMARKET_BUILDER_API_KEY/_SECRET/_PASSPHRASE are not configured"
        )

    signer = _signer_for_wallet(registry, wallet, reason="wallet_transfer.withdraw")
    base_units = int(parsed_amount * (Decimal(10) ** PUSD_DECIMALS))

    async def _factory() -> Any:
        return await UnifiedClientAdapter.create_secure(
            signer=signer, wallet=None, api_key=api_key
        )

    async def _transfer(adapter: Any) -> str:
        return await adapter.transfer_erc20(
            token_address=PUSD_CONTRACT_ADDRESS,
            recipient_address=bound,
            amount=base_units,
        )

    tx_hash = await session.run_with_trader(
        signer.wallet_id, factory=_factory, action=_transfer, exclusive=True
    )
    return WithdrawResult(transaction_hash=str(tx_hash), amount=parsed_amount)


__all__ = [
    "PUSD_DECIMALS",
    "WalletTransferError",
    "WithdrawResult",
    "bind_withdraw_address",
    "is_valid_evm_address",
    "withdraw_pusd",
]
