"""The control plane's edges for the order-flow tests, each a recording fake.

An order travels: worker decision -> ``OrderIntentV1`` -> outbox -> ``_enter`` ->
``TradingService`` gates -> ``PrivySigner`` -> Privy's HTTP API -> the order body
posted to Polymarket's CLOB. Everything in that chain is the real module except
the four places it would touch the outside world:

    Privy's HTTP API        ``PrivyHttp``   a stand-in for the signing enclave: it signs the 32-byte
                                           digest it is sent with the wallet's key, or misbehaves on cue
    Polymarket public data  ``FakeClob``    market lookup and order book
    Polymarket's CLOB       ``FakeSecureAdapter``  builds the order with the SDK's own functions (typed
                                           data, amounts, ERC-7739 wrapper), has OUR signer sign it, and
                                           records the exact body it would POST
    the database            ``FakeStore`` / ``FakeRegistry``
"""
from __future__ import annotations

import base64
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

from eth_account import Account
from eth_utils.address import to_checksum_address

USER_ID = "user-int-1"
AGENT_ID = "agent-int-1"

#: The wallet's signing key. It exists only inside ``PrivyHttp``, as it exists only inside Privy's enclave.
SIGNER_ACCOUNT = Account.from_key("0x" + "11" * 32)
#: A different key, for an enclave that answers with a signature from the wrong wallet.
OTHER_ACCOUNT = Account.from_key("0x" + "22" * 32)
DEPOSIT_WALLET = to_checksum_address("0x" + "ab" * 20)
PRIVY_WALLET_ID = "wallet-int-1"
QUORUM_ID = "quorum-int"
CONDITION_ID = "0x1"
#: Real token ids are 77-digit uint256s; this one is as long as they get.
TOKEN_YES = "71321045679252212594626385532706912750332728571942532289631379312455583992563"
TOKEN_NO = "52114319501245915516055106046884209969172672563381256473830345011823474126744"
SECP256K1_N = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141


def p256_authorization_key() -> str:
    """A throwaway P-256 key in the format ``PRIVY_AUTHORIZATION_KEY`` takes."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    key = ec.generate_private_key(ec.SECP256R1())
    der = key.private_bytes(
        encoding=serialization.Encoding.DER,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    return base64.b64encode(der).decode("ascii")


# ---------------------------------------------------------------------------------------------------------
# Privy
# ---------------------------------------------------------------------------------------------------------


class _Response:
    def __init__(self, status_code: int, payload: Any) -> None:
        self.status_code = status_code
        self._payload = payload

    def json(self) -> Any:
        return self._payload


@dataclass
class PrivyHttp:
    """Privy's ``/v1/wallets/{id}/rpc`` as an enclave: signs a digest, or misbehaves on cue.

    ``mode``: ``tee`` signs correctly; ``high_s`` returns the malleable twin of a valid signature;
    ``zero_one`` returns the raw recovery bit (0/1) instead of 27/28; ``other_key`` signs with a wallet
    that is not the order's; ``garbage`` and ``truncated`` return malformed signatures; ``unauthorized``
    refuses the way Privy does when the authorization key is not in the wallet's owner quorum.
    """

    mode: str = "tee"
    requests: list[SimpleNamespace] = field(default_factory=list)

    def post(self, url: str, json: Any = None, headers: Any = None) -> _Response:
        self.requests.append(SimpleNamespace(url=url, body=json, headers=dict(headers or {})))
        if self.mode == "unauthorized":
            return _Response(
                401, {"error": "No valid authorization signatures were provided. Your payload may be malformed."}
            )
        digest = bytes.fromhex(json["params"]["hash"][2:])
        account = OTHER_ACCOUNT if self.mode == "other_key" else SIGNER_ACCOUNT
        signed = Account._sign_hash(digest, account.key)
        r, s, v = signed.r, signed.s, signed.v
        if self.mode == "high_s":
            s, v = SECP256K1_N - s, 55 - v
        elif self.mode == "zero_one":
            v -= 27
        packed = r.to_bytes(32, "big") + s.to_bytes(32, "big") + bytes([v])
        if self.mode == "garbage":
            signature = "0x" + "zz" * 65
        elif self.mode == "truncated":
            signature = "0x" + packed[:32].hex()
        else:
            signature = "0x" + packed.hex()
        return _Response(200, {"method": "secp256k1_sign", "data": {"signature": signature, "encoding": "hex"}})

    def close(self) -> None:
        return None


# ---------------------------------------------------------------------------------------------------------
# Polymarket
# ---------------------------------------------------------------------------------------------------------


class FakeClob:
    """Polymarket's public side: one market and its order book."""

    def __init__(
        self,
        *,
        tick: str = "0.01",
        bid: str = "0.29",
        ask: str | None = "0.31",
        question: str = "Will X?",
        closed: bool = False,
        accepting: bool = True,
        fee_rate: str | None = "0.05",
    ) -> None:
        self.bid, self.ask = bid, ask
        self.market = SimpleNamespace(
            id="market-int-1",
            slug="slug-0x1",
            condition_id=CONDITION_ID,
            question=question,
            outcomes=SimpleNamespace(
                yes=SimpleNamespace(token_id=TOKEN_YES), no=SimpleNamespace(token_id=TOKEN_NO)
            ),
            trading=SimpleNamespace(minimum_tick_size=tick, minimum_order_size="5"),
            state=SimpleNamespace(closed=closed, accepting_orders=accepting),
        )
        if fee_rate is not None:
            # What Gamma reports for a market with platform fees (``feeSchedule``).
            self.market.fees_enabled = True
            self.market.fee_schedule = SimpleNamespace(rate=Decimal(fee_rate), exponent=1, taker_only=True)
        self.book_reads = 0

    async def list_markets(self, *, closed: Any = None, condition_ids: Any = None, page_size: int = 5) -> list[Any]:
        wanted = {str(c).lower() for c in condition_ids or []}
        return [self.market] if CONDITION_ID in wanted else []

    async def get_order_book(self, token_id: str) -> Any:
        self.book_reads += 1
        level = lambda price: SimpleNamespace(price=price, size="10000")  # noqa: E731
        return SimpleNamespace(
            bids=[level(self.bid)], asks=[level(self.ask)] if self.ask is not None else []
        )


class FakeSecureAdapter:
    """What ``UnifiedClientAdapter.create_secure`` would hand back, minus the network.

    ``place_limit_order`` does what the SDK does and nothing else: it turns the request into amounts with the
    SDK's own rounding, builds the SDK's own unsigned order and typed data for a Deposit Wallet (signature
    type 3), asks the signer it was given (OUR ``PrivySigner``) to sign that typed data, wraps the result as
    the SDK does, and records the exact JSON body it would POST to ``/order``.
    """

    def __init__(self, signer: Any, posts: list[SimpleNamespace], lose_answer: Exception | None = None) -> None:
        self._signer = signer
        self._posts = posts
        self._lose_answer = lose_answer

    async def place_limit_order(
        self,
        *,
        token_id: str,
        price: Decimal,
        size: Decimal,
        side: str,
        post_only: bool = False,
        expiration: int | None = None,
        client_order_id: str | None = None,
    ) -> Any:
        from polymarket._internal.actions.orders.limit import _compute_limit_order_amounts
        from polymarket._internal.actions.orders.orders import create_signed_order, create_unsigned_order
        from polymarket._internal.actions.orders.post import build_post_order_request
        from polymarket._internal.actions.orders.types import OrderDraft
        from polymarket._internal.actions.orders.typed_data import (
            build_order_signature,
            build_order_typed_data,
        )
        from polymarket.environments import PRODUCTION

        config = PRODUCTION._config  # noqa: SLF001 - the SDK offers no public accessor
        offered, requested = _compute_limit_order_amounts(
            price=Decimal(price), size=Decimal(size), side=side, tick_size=Decimal("0.01")
        )
        draft = OrderDraft(
            chain_id=config.chain_id,
            exchange_address=config.standard_exchange,
            expiration=expiration or 0,
            funder_address=DEPOSIT_WALLET,
            offered_amount=offered,
            order_type="GTC",
            side=side,
            signer=self._signer.address,
            requested_amount=requested,
            token_id=token_id,
        )
        order = create_unsigned_order(draft, wallet=DEPOSIT_WALLET, wallet_type="DEPOSIT_WALLET")
        typed = build_order_typed_data(order)
        # The SDK reads exactly one attribute off the result: ``.signature``, a HexBytes.
        raw = "0x" + self._signer.sign_typed_data(full_message=typed).signature.hex()
        final = build_order_signature(order, raw)
        signed_order = create_signed_order(order, final, post_only=post_only)
        path, payload = build_post_order_request(signed_order, owner_api_key="int-clob-api-key")
        self._posts.append(
            SimpleNamespace(path=path, payload=payload, typed_data=typed, order=order, client_order_id=client_order_id)
        )
        if self._lose_answer is not None:
            raise self._lose_answer  # the order left, then the answer was lost
        return {"success": True, "orderID": "0x" + "ab" * 32, "status": "live", "errorMsg": ""}

    async def aclose(self) -> None:
        return None


# ---------------------------------------------------------------------------------------------------------
# The database
# ---------------------------------------------------------------------------------------------------------


def _now_iso(offset_s: float = 0.0) -> str:
    return datetime.fromtimestamp(time.time() + offset_s, tz=timezone.utc).isoformat()


@dataclass
class FakeStore:
    """The database edges: intent outbox, submission journal and run outcomes."""

    intents: dict[str, dict[str, Any]] = field(default_factory=dict)
    submissions: dict[str, dict[str, Any]] = field(default_factory=dict)
    execution_outcomes: dict[tuple[str, str, str], dict[str, Any]] = field(default_factory=dict)
    age_s: float = 0.0  # how long the next enqueued intent will already have waited

    def update_run_execution(
        self, user_id: str, agent_id: str, run_id: str, outcome: dict[str, Any]
    ) -> dict[str, Any]:
        from contracts.runtime.run import merge_execution_outcome

        key = (user_id, agent_id, run_id)
        merged = merge_execution_outcome(self.execution_outcomes.get(key), outcome)
        self.execution_outcomes[key] = merged
        return merged

    def enqueue_execution_intent(self, *, intent_id: str, user_id: str, agent_id: str, intent: dict[str, Any]) -> None:
        self.intents.setdefault(
            intent_id,
            {"intent_id": intent_id, "user_id": user_id, "agent_id": agent_id, "intent": intent,
             "status": "pending", "attempt_count": 0, "last_error": None, "created_at": _now_iso(-self.age_s)},
        )

    def list_pending_execution_intents(self, *, limit: int = 100) -> list[dict[str, Any]]:
        return [dict(r) for r in self.intents.values() if r["status"] == "pending"][:limit]

    def claim_execution_intent(self, intent_id: str, **_kw: Any) -> dict[str, Any] | None:
        row = self.intents.get(intent_id)
        if row is None or row["status"] != "pending":
            return None
        row["status"] = "processing"
        return dict(row)

    def mark_execution_intent_complete(self, intent_id: str, *, error: str = "") -> None:
        self.intents[intent_id].update(status="completed", last_error=error or None)

    def mark_execution_intent_rejected(self, intent_id: str, *, error: str) -> None:
        self.intents[intent_id].update(status="rejected", last_error=error)

    def mark_execution_intent_attempt(self, intent_id: str, *, attempt_count: int, error: str = "") -> None:
        self.intents[intent_id].update(status="pending", attempt_count=attempt_count, last_error=error or None)

    def mark_execution_intent_uncertain(self, intent_id: str, *, attempt_count: int, error: str) -> None:
        self.intents[intent_id].update(status="reconcile_required", attempt_count=attempt_count, last_error=error)

    def get_order_submission(self, key: str) -> dict[str, Any] | None:
        return self.submissions.get(key)

    def list_target_submissions(self, position_id: str, *, user_id: str, agent_id: str) -> list[dict[str, Any]]:
        return [
            {"idempotency_key": key, **row} for key, row in self.submissions.items()
            if key.startswith(f"{position_id}:target:")
        ]

    def record_order_cancelled(self, key: str, record: dict[str, Any]) -> None:
        self.submissions[key].update(record=record)

    def begin_order_submission(self, key: str, *, user_id: str, agent_id: str, request: dict[str, Any]) -> bool:
        if key in self.submissions:
            return False
        self.submissions[key] = {"user_id": user_id, "agent_id": agent_id, "request": request, "status": "submitting"}
        return True

    def record_order_submission(self, key: str, record: dict[str, Any]) -> None:
        self.submissions[key].update(record=record, status="submitted")

    def release_order_submission(self, key: str) -> None:
        if self.submissions.get(key, {}).get("status") == "submitting":
            del self.submissions[key]


class FakeRegistry:
    """The owner's agents, positions and wallet row, in memory."""

    user_id = USER_ID

    def __init__(self, *, owner_quorum_id: str = QUORUM_ID) -> None:
        self.config = SimpleNamespace(
            user_id=USER_ID, agent_id=AGENT_ID, name="Atlas", trading_mode="live", trading_paused=False,
            scoring_policy=SimpleNamespace(starting_capital_usd=1000.0, max_stake_fraction=0.5),
        )
        self.wallet = {
            "privy_wallet_id": PRIVY_WALLET_ID,
            "signer_address": SIGNER_ACCOUNT.address,
            "wallet_address": DEPOSIT_WALLET,
            "owner_quorum_id": owner_quorum_id,
        }
        self.credential_accesses: list[tuple[str, str]] = []

    def get(self, agent_id: str) -> Any:
        return self.config if agent_id == AGENT_ID else None

    def list_agents(self, **_kw: Any) -> list[Any]:
        return [self.config]

    def list_simulated_positions(self, **_kw: Any) -> list[Any]:
        return []

    def load_user_wallet(self) -> dict[str, Any]:
        return dict(self.wallet)

    def record_credential_access(self, agent_id: str, *, reason: str) -> None:
        self.credential_accesses.append((agent_id, reason))
