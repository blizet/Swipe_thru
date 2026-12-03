"""The signer shim that lets Polymarket's SDK sign without a local private key.

Every test here pins something that fails *silently* if it regresses: a wrong
recovery id, a malleable signature, or a prefix on a hex string all produce
plausible-looking output that the venue rejects much later with an unrelated
message. The reference is always ``LocalKeySigner`` — a Privy signature that is
not byte-identical to the same key signing locally is wrong by definition.
"""
from __future__ import annotations

import pytest
from eth_account import Account
from eth_account.messages import encode_defunct

from trading.signers import (
    SECP256K1_N,
    LocalKeySigner,
    PrivySigner,
    SigningError,
    flip_v,
)

# Generated for this test only; never used on any chain.
KEY = "0x" + "5c" * 32
ACCOUNT = Account.from_key(KEY)

TYPED_DATA = {
    "domain": {"name": "ClobAuthDomain", "version": "1", "chainId": 137},
    "types": {
        "EIP712Domain": [
            {"name": "name", "type": "string"},
            {"name": "version", "type": "string"},
            {"name": "chainId", "type": "uint256"},
        ],
        "ClobAuth": [
            {"name": "address", "type": "address"},
            {"name": "timestamp", "type": "string"},
            {"name": "nonce", "type": "uint256"},
            {"name": "message", "type": "string"},
        ],
    },
    "primaryType": "ClobAuth",
    "message": {
        "address": ACCOUNT.address,
        "timestamp": "1730000000",
        "nonce": 0,
        "message": "This message attests that I control the given wallet",
    },
}


class _FakePrivy:
    """Signs with the real key, as Privy's TEE would, then optionally mangles.

    ``mangle="high_s"`` returns the malleable counterpart of the same signature
    — still valid, still recoverable, and exactly what a different signing
    implementation may legitimately emit.
    """

    def __init__(self, mangle: str | None = None) -> None:
        self.mangle = mangle
        self.calls = 0

    def secp256k1_sign(self, wallet_id: str, digest: bytes) -> str:
        self.calls += 1
        signed = Account._sign_hash(digest, ACCOUNT.key)
        r, s, v = signed.r, signed.s, signed.v
        if self.mangle == "high_s":
            s, v = SECP256K1_N - s, flip_v(v)
        elif self.mangle == "zero_one":
            v -= 27
        elif self.mangle == "truncated":
            return "0x" + r.to_bytes(32, "big").hex()
        return (
            "0x"
            + r.to_bytes(32, "big").hex()
            + s.to_bytes(32, "big").hex()
            + bytes([v]).hex()
        )


def _privy(mangle: str | None = None, address: str | None = None) -> PrivySigner:
    return PrivySigner(
        _FakePrivy(mangle), wallet_id="w1", address=address or ACCOUNT.address
    )


class TestRecoveryId:
    def test_flip_v_is_arithmetic_not_xor(self) -> None:
        # v ^ 1 gives 26 and 29, both invalid, and the signature then recovers
        # to nothing. This is the literal the implementation must satisfy.
        assert flip_v(27) == 28
        assert flip_v(28) == 27

    @pytest.mark.parametrize("bad", [0, 1, 26, 29, 55])
    def test_a_recovery_id_outside_27_28_is_refused(self, bad: int) -> None:
        with pytest.raises(SigningError):
            flip_v(bad)


class TestPrivySignatureMatchesALocalKey:
    def test_typed_data_signature_is_byte_identical(self) -> None:
        local = LocalKeySigner(KEY).sign_typed_data(full_message=TYPED_DATA)
        remote = _privy().sign_typed_data(full_message=TYPED_DATA)
        assert bytes(remote.signature) == bytes(local.signature)

    def test_sign_message_signature_is_byte_identical(self) -> None:
        signable = encode_defunct(primitive=b"\x09" * 32)
        local = LocalKeySigner(KEY).sign_message(signable)
        remote = _privy().sign_message(signable)
        assert bytes(remote.signature) == bytes(local.signature)

    def test_a_high_s_signature_is_normalized_to_the_canonical_one(self) -> None:
        # The reason low-s normalization cannot be dropped in favour of the
        # recovery check alone: a high-s signature paired with the correctly
        # flipped v recovers to the *correct* address, so the check would pass
        # it through unchanged.
        local = LocalKeySigner(KEY).sign_typed_data(full_message=TYPED_DATA)
        remote = _privy("high_s").sign_typed_data(full_message=TYPED_DATA)
        assert bytes(remote.signature) == bytes(local.signature)

    def test_a_zero_or_one_recovery_id_is_normalized(self) -> None:
        local = LocalKeySigner(KEY).sign_typed_data(full_message=TYPED_DATA)
        remote = _privy("zero_one").sign_typed_data(full_message=TYPED_DATA)
        assert bytes(remote.signature) == bytes(local.signature)


class TestSignatureIsVerifiedBeforeUse:
    def test_a_signature_for_another_address_is_refused(self) -> None:
        # Privy validates nothing about the digest it signs, so a wrong
        # preimage, chain id, or verifying contract returns HTTP 200 and a
        # well-formed signature. This is the only place that is catchable.
        wrong = _privy(address="0x" + "de" * 20)
        with pytest.raises(SigningError, match="does not recover"):
            wrong.sign_typed_data(full_message=TYPED_DATA)

    def test_a_truncated_signature_is_refused(self) -> None:
        with pytest.raises(SigningError, match="65-byte"):
            _privy("truncated").sign_typed_data(full_message=TYPED_DATA)

    def test_one_signature_costs_one_privy_call(self) -> None:
        client = _FakePrivy()
        signer = PrivySigner(client, wallet_id="w1", address=ACCOUNT.address)
        signer.sign_typed_data(full_message=TYPED_DATA)
        assert client.calls == 1


class TestSdkContract:
    def test_the_signature_renders_unprefixed_for_the_sdks_own_expression(self) -> None:
        # The SDK does `"0x" + signed.signature.hex()`. hexbytes>=2 returns an
        # unprefixed string; plain `bytes` would produce "0x0x...".
        signature = _privy().sign_typed_data(full_message=TYPED_DATA).signature
        assert not signature.hex().startswith("0x")
        assert len("0x" + signature.hex()) == 132

    def test_sign_transaction_refuses_rather_than_being_absent(self) -> None:
        # The raw-EOA broadcast path is unreachable for a Deposit Wallet.
        # Reaching it means the SDK classified the wallet as an EOA, which
        # would mean signing something nobody checked.
        with pytest.raises(SigningError, match="unreachable"):
            _privy().sign_transaction({})


class _RefusingPrivy:
    """Privy answering a wallet whose owner quorum our key is not in."""

    def __init__(self, message: str) -> None:
        self.message = message

    def secp256k1_sign(self, wallet_id: str, digest: bytes) -> str:
        from clients.privy import PrivyError

        raise PrivyError(self.message)


_PRIVY_401 = "Privy 401 on /v1/wallets/w1/rpc: No valid authorization signatures were provided."


class TestAPrivyRefusalNamesTheQuorumMismatch:
    """A bare 401 sent people hunting; the wallet row already says who owns it."""

    def _signer(self, message: str, *, owner: str, configured: str) -> PrivySigner:
        return PrivySigner(
            _RefusingPrivy(message), wallet_id="w1", address=ACCOUNT.address,
            owner_quorum_id=owner, configured_quorum_id=configured,
        )

    def test_a_401_from_a_wallet_owned_by_another_quorum_says_so(self) -> None:
        from clients.privy import PrivyError

        signer = self._signer(_PRIVY_401, owner="old-quorum", configured="new-quorum")
        with pytest.raises(PrivyError) as raised:  # same type, so callers' handling is unchanged
            signer.sign_typed_data(full_message=TYPED_DATA)
        text = str(raised.value)
        assert _PRIVY_401 in text
        assert "'old-quorum'" in text and "PRIVY_OWNER_QUORUM_ID='new-quorum'" in text

    def test_matching_quorums_leave_the_error_untouched(self) -> None:
        from clients.privy import PrivyError

        signer = self._signer(_PRIVY_401, owner="q", configured="q")
        with pytest.raises(PrivyError) as raised:
            signer.sign_typed_data(full_message=TYPED_DATA)
        assert str(raised.value) == _PRIVY_401

    def test_an_unknown_owner_leaves_the_error_untouched(self) -> None:
        from clients.privy import PrivyError

        signer = self._signer(_PRIVY_401, owner="", configured="q")
        with pytest.raises(PrivyError) as raised:
            signer.sign_typed_data(full_message=TYPED_DATA)
        assert str(raised.value) == _PRIVY_401

    def test_an_error_that_is_not_an_authorization_refusal_is_not_blamed_on_the_quorum(self) -> None:
        from clients.privy import PrivyError

        signer = self._signer("Privy 500 on /v1/wallets/w1/rpc: upstream", owner="a", configured="b")
        with pytest.raises(PrivyError) as raised:
            signer.sign_typed_data(full_message=TYPED_DATA)
        assert str(raised.value) == "Privy 500 on /v1/wallets/w1/rpc: upstream"


class TestTheHintKeepsTheExceptionItself:
    def test_the_same_exception_object_is_re_raised_with_its_attributes(self) -> None:
        from clients.privy import PrivyError

        original = PrivyError(_PRIVY_401)
        original.status_code = 401  # an attribute a caller may read
        signer = PrivySigner(
            _RaisingPrivy(original), wallet_id="w1", address=ACCOUNT.address,
            owner_quorum_id="old", configured_quorum_id="new",
        )
        with pytest.raises(PrivyError) as raised:
            signer.sign_typed_data(full_message=TYPED_DATA)
        assert raised.value is original and original.status_code == 401
        assert "'old'" in str(original)

    def test_a_401_inside_a_wallet_id_or_a_5xx_body_is_not_mistaken_for_an_authorization_refusal(self) -> None:
        from clients.privy import PrivyError

        for message in (
            "Privy 500 on /v1/wallets/w401/rpc: upstream",
            "Privy 502 on /v1/wallets/w1/rpc: request id 401abc failed",
            "Privy request to /v1/wallets/w1/rpc failed: timeout 401ms",
        ):
            signer = PrivySigner(
                _RefusingPrivy(message), wallet_id="w1", address=ACCOUNT.address,
                owner_quorum_id="old", configured_quorum_id="new",
            )
            with pytest.raises(PrivyError) as raised:
                signer.sign_typed_data(full_message=TYPED_DATA)
            assert str(raised.value) == message


class _RaisingPrivy:
    def __init__(self, exc: Exception) -> None:
        self._exc = exc

    def secp256k1_sign(self, wallet_id: str, digest: bytes) -> str:
        raise self._exc
