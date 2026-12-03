"""Signers for the Polymarket SDK, with the private key held outside this process.

``polymarket-client==0.5.0`` has no signer-injection parameter — ``_create``
raises ``UserInputError("private_key is required")`` and then calls
``Account.from_key`` (``clients/async_secure.py:394-401``). But the signer is
duck-typed at runtime: ``LocalAccount`` appears only inside ``cast(...)``. The
*complete* surface the SDK touches is four members, and only three are reachable
on the Deposit Wallet path this product uses:

===========================================  =====  ==============================
Member                                       Sites  Reachable here?
===========================================  =====  ==============================
``signer.address``                              44  yes
``signer.sign_typed_data(full_message=...)``     6  yes — L1 auth, orders, RFQ
``signer.sign_message(signable)``                3  yes — gasless relayer batches
``signer.sign_transaction(tx)``                  2  no — raw-EOA broadcast only
===========================================  =====  ==============================

``sign_transaction`` sits behind four ``wallet_type == "EOA"`` gates, and
``classify_wallet_type`` returns ``"EOA"`` only when the wallet equals the signer
address. Every call site in this repo passes ``wallet=None``, so it is dead — it
raises here rather than being silently omitted.

Why digests and not documents
-----------------------------
``LocalAccount.sign_typed_data(full_message=X)`` is defined as signing
``keccak(0x19 || version || header || body)`` of ``encode_typed_data(X)``, and
``sign_message(signable)`` is the same expression. For typed data
``version == 0x01``, ``header == domainSeparator`` and ``body == hashStruct``, so
that expression *is* the canonical EIP-712 digest — verified equal to
``keccak(0x1901 || domainSeparator || hashStruct)``. (Call it the EIP-712 digest;
"EIP-191 digest" reads as the ``"\\x19Ethereum Signed Message:\\n32"`` preimage,
which would be wrong.)

Hashing needs no private key, so both methods collapse to one primitive: hash
locally, ask Privy to sign 32 bytes. Two consequences worth the trade:

- Polymarket order typed data is a nested EIP-7739 ``TypedDataSign`` document
  (signature type 3, POLY_1271) carrying a bare 77-digit ``uint256`` token id.
  Sent to a remote encoder that value breaks RFC 8785 canonicalization of the
  authorization payload; as a digest it never appears.
- Privy's policy engine cannot cover ``secp256k1_sign`` (absent from the closed
  ``method`` enum), so all risk enforcement stays in Conduence. That is where it
  already lives, and a policy believed to be enforcing but silently matching
  nothing — the failure mode of the typed-data alternative — is worse than none.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from trading.execution_errors import WalletUnavailableError

logger = logging.getLogger(__name__)

#: Order of the secp256k1 group. A signature with ``s`` above N/2 is the
#: malleable counterpart of a valid one.
SECP256K1_N = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141


class SigningError(Exception):
    """A signature could not be produced, or did not verify."""


def _is_privy_401(exc: BaseException) -> bool:
    from clients.privy import PrivyError

    return isinstance(exc, PrivyError) and str(exc).startswith("Privy 401 on ")


def flip_v(v: int) -> int:
    """27 <-> 28.

    Deliberately not ``v ^ 1``: XOR on Ethereum's 27/28 encoding yields 26 and
    29, both invalid, and the resulting signature recovers to nothing. An
    earlier draft of this module had the XOR.
    """
    if v not in (27, 28):
        raise SigningError(f"recovery id {v} is not 27 or 28")
    return 55 - v


@runtime_checkable
class Signer(Protocol):
    """What the Polymarket SDK actually needs. Nothing more."""

    @property
    def address(self) -> str: ...

    def sign_typed_data(self, *, full_message: dict[str, Any]) -> Any: ...

    def sign_message(self, signable: Any) -> Any: ...


@dataclass(frozen=True)
class _Signed:
    """The SDK reads exactly one attribute off a signature result.

    ``HexBytes``, not ``bytes``: ``hexbytes>=2`` returns ``.hex()`` *unprefixed*,
    which is what the SDK's ``"0x" + signed.signature.hex()`` assumes. A plain
    ``bytes`` would yield ``0x0x...`` on Python 3.11+.
    """

    signature: Any


def _digest_of(signable: Any) -> bytes:
    from eth_account.messages import _hash_eip191_message

    return _hash_eip191_message(signable)


def _digest_of_typed_data(full_message: dict[str, Any]) -> bytes:
    from eth_account.messages import encode_typed_data

    return _digest_of(encode_typed_data(full_message=full_message))


class LocalKeySigner:
    """An in-process ``eth_account`` key.

    Kept for tests, and as the reference implementation the Privy path is
    verified byte-for-byte against. Not used in production: the whole point of
    the Privy path is that no raw key exists here.
    """

    def __init__(self, private_key: str) -> None:
        from eth_account import Account

        self._account = Account.from_key(private_key)

    @property
    def address(self) -> str:
        return str(self._account.address)

    def sign_typed_data(self, *, full_message: dict[str, Any]) -> Any:
        return self._account.sign_typed_data(full_message=full_message)

    def sign_message(self, signable: Any) -> Any:
        return self._account.sign_message(signable)

    def sign_transaction(self, transaction: Any) -> Any:
        return self._account.sign_transaction(transaction)


class PrivySigner:
    """Signs through Privy. The key never exists in this process.

    ``wallet_id`` is Privy's opaque handle (or an ``ext_wal_<external_id>``
    alias); ``address`` is the EOA that handle controls, and is what every
    signature is asserted to recover to.
    """

    def __init__(
        self,
        client: Any,
        *,
        wallet_id: str,
        address: str,
        owner_quorum_id: str = "",
        configured_quorum_id: str = "",
    ) -> None:
        from eth_utils.address import to_checksum_address

        self._client = client
        self._wallet_id = str(wallet_id)
        self._address = str(to_checksum_address(address))
        # Only for explaining a refusal: Privy answers a wallet whose owner
        # quorum our authorization key is not in with a bare 401.
        self._owner_quorum_id = str(owner_quorum_id or "")
        self._configured_quorum_id = str(configured_quorum_id or "")

    def _owner_mismatch_hint(self) -> str:
        owner, configured = self._owner_quorum_id, self._configured_quorum_id
        if not owner or not configured or owner == configured:
            return ""
        return (
            f"The wallet is owned by key quorum {owner!r} but this environment is "
            f"configured with PRIVY_OWNER_QUORUM_ID={configured!r}; the authorization "
            "key here must belong to the wallet's owner quorum to sign for it."
        )

    @property
    def address(self) -> str:
        return self._address

    @property
    def wallet_id(self) -> str:
        """Privy's handle for this wallet.

        Read by ``trading.session`` to pin a wallet to one pooled client and
        one event loop. Not part of the SDK's signer surface.
        """
        return self._wallet_id

    def close(self) -> None:
        """Release the Privy transport when the owning SDK session retires."""
        self._client.close()

    def _sign_digest(self, digest: bytes) -> Any:
        from eth_account import Account
        from hexbytes import HexBytes

        try:
            raw = self._client.secp256k1_sign(self._wallet_id, digest)
        except Exception as exc:  # noqa: BLE001
            hint = self._owner_mismatch_hint()
            # Anchored on the text ``PrivyClient._parse`` itself writes for a 401,
            # not a substring: a wallet id or a 5xx body can contain "401".
            if hint and _is_privy_401(exc):
                # The same exception object, re-raised: its type and attributes
                # are untouched, only the message gains the explanation.
                exc.args = (f"{exc} {hint}", *exc.args[1:])
            raise
        r, s, v = _split_signature(raw)

        # Low-s FIRST. Verified empirically: a high-s signature paired with the
        # correctly flipped v recovers to the *correct* address, so the recovery
        # check below would happily accept a malleable signature on its own.
        if s * 2 > SECP256K1_N:
            s, v = SECP256K1_N - s, flip_v(v)

        for candidate in (v, flip_v(v)):
            packed = r.to_bytes(32, "big") + s.to_bytes(32, "big") + bytes([candidate])
            try:
                recovered = Account._recover_hash(digest, signature=packed)
            except Exception:  # noqa: BLE001
                continue
            if str(recovered) == self._address:
                return _Signed(HexBytes(packed))

        # Privy validates nothing about the digest it signs, so a wrong preimage,
        # chain id, or verifying contract returns a well-formed signature and a
        # 200. This is the only place that mistake is catchable, and it costs one
        # ecrecover against a network round-trip already paid for.
        raise SigningError(
            f"Privy signature does not recover to {self._address}; refusing to "
            "submit. The digest, chain id, or verifying contract is wrong, or "
            "the wallet id does not match the address."
        )

    def sign_typed_data(self, *, full_message: dict[str, Any]) -> Any:
        return self._sign_digest(_digest_of_typed_data(full_message))

    def sign_message(self, signable: Any) -> Any:
        return self._sign_digest(_digest_of(signable))

    def sign_transaction(self, transaction: Any) -> Any:
        raise SigningError(
            "sign_transaction is the raw-EOA broadcast path, which is "
            "unreachable for a Deposit Wallet. Reaching here means the SDK "
            "classified the wallet as EOA — the wallet address equals the "
            "signer address, which should never happen."
        )


def _split_signature(raw: str) -> tuple[int, int, int]:
    """``0x``-prefixed 65-byte hex -> (r, s, v) with v normalized to 27/28."""
    text = str(raw or "").strip()
    if text.startswith("0x") or text.startswith("0X"):
        text = text[2:]
    try:
        data = bytes.fromhex(text)
    except ValueError as exc:
        raise SigningError("Privy returned a non-hex signature") from exc
    if len(data) != 65:
        raise SigningError(f"expected a 65-byte signature, got {len(data)} bytes")
    r = int.from_bytes(data[0:32], "big")
    s = int.from_bytes(data[32:64], "big")
    v = data[64]
    if v in (0, 1):
        # Some signers emit the raw recovery bit rather than Ethereum's offset.
        v += 27
    if v not in (27, 28):
        raise SigningError(f"unexpected recovery id {v}")
    return r, s, v


__all__ = [
    "SECP256K1_N",
    "WalletUnavailableError",
    "LocalKeySigner",
    "PrivySigner",
    "Signer",
    "SigningError",
    "flip_v",
]
