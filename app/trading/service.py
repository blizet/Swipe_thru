"""Trading Service — gate, reserve, sign, submit.

Runs only where the Privy authorization key exists, which is the control plane. Sandboxes
reach this through ``trading.executor.RemoteExecutor``.

The order path is ordered by cost, and deliberately so — it used to run every
gate and every network call sequentially on the API event loop, which meant one
order at a time for the whole deployment:

1. **Pure gates.** The intent deadline, mode, pause, kill switch, arming, and
   this agent's own stake cap. No I/O, so a refusal costs nothing.
2. **The book read.** A network call, but it depends on nothing the reservation
   ledger holds, so it runs before any lock is taken.
3. **Shared-wallet gates and the reservation, under one per-owner lock.** The
   wallet row, the owner's open positions and the pUSD balance are read once,
   in a worker thread, and handed to both gates as a snapshot. Holding the lock
   across check-and-reserve is what makes the ledger sound.
4. **Submission, unlocked and off this loop.** ``trading.session`` runs it
   against a pooled client on a dedicated event loop, so the blocking Privy
   signature stalls a shard rather than the API, and different owners sign in
   parallel.
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Awaitable, Callable, Literal

from trading.book import BookQuote, quote_for_size
from trading.config import (
    ConfigError,
    assert_live_armed,
    builder_api_key,
    clob_timeout_s,
    live_trading_armed,
    market_cache_ttl_s,
    max_slippage_bps,
    trading_kill_switch,
)
from trading import session
from trading.clients.polymarket_adapter import UnifiedClientAdapter
from trading.domain.models import (
    CancelResult,
    ExecutionMarket,
    KillSwitchActiveError,
    OrderExpiredError,
    OrderRecord,
    OrderRequest,
    TokenUnresolvedError,
)
from trading.gateways.live_gateway import LiveGateway, record_from_sdk
from trading.markets.market_service import MarketService, normalize_outcome
from trading.pricing import assert_within_slippage, slippage_bps

from trading.domain.order_state import OrderStatus
from trading.execution_errors import OperationBlocked, TradingBlocked

logger = logging.getLogger(__name__)

#: An order in one of these states is still resting at the venue, so its
#: notional stays reserved against the shared wallet.
_RESTING_STATUSES = frozenset(
    {OrderStatus.SUBMITTED, OrderStatus.LIVE, OrderStatus.UNKNOWN}
)


@dataclass(frozen=True)
class _WalletState:
    """One blocking read of everything the shared-wallet gates need.

    Gathered in a single worker-thread hop rather than fetched piecemeal inside
    the gates, which is what let a dozen synchronous reads accumulate on the
    event loop mid-order.

    An empty ``address`` means this owner has no wallet to check against — a
    sandbox-side registry, or an agent that predates user wallets. ``None`` for
    either field means the read failed, which the gates treat as "do not
    block": an unreadable wallet is not evidence of insolvency, and the
    per-agent cap still applies.
    """

    address: str = ""
    balance_usd: float | None = None
    exposure: Any | None = None
    wallet: dict[str, Any] | None = None


def _assert_polymarket_id(value: str, what: str) -> None:
    """Refuse an id from a venue this product no longer trades.

    Ids from removed venues carry a ``venue:`` prefix. Sending one to the
    Polymarket gateway would only fail somewhere less obvious, so it is refused
    here by name: the position or order must be closed on that venue directly.
    """
    if ":" in str(value or ""):
        raise OperationBlocked(
            f"{what} {value!r} belongs to a venue that is no longer supported; "
            "close it on that venue directly"
        )


class TradingService:
    def __init__(self, registry: Any) -> None:
        self._registry = registry
        self._public: UnifiedClientAdapter | None = None

    async def _public_reader(self) -> UnifiedClientAdapter:
        if self._public is None:
            self._public = await UnifiedClientAdapter.create_public()
        return self._public

    async def _markets(self) -> MarketService:
        return MarketService(await self._public_reader(), cache_ttl_seconds=market_cache_ttl_s())

    async def resolve_execution_market(
        self, *, condition_id: str, side: str
    ) -> ExecutionMarket:
        """Token id plus the venue constraints needed to build a valid order."""
        outcome: Literal["yes", "no"] = normalize_outcome(side)  # type: ignore[assignment]
        markets = await self._markets()
        info = await markets.get_by_condition(condition_id)
        return ExecutionMarket.from_market_info(info, outcome=outcome)

    async def book_quote(
        self, *, token_id: str, side: str, size: Decimal
    ) -> BookQuote | None:
        """What ``size`` would pay right now, or None if the book is unreadable."""
        try:
            reader = await self._public_reader()
            book = await asyncio.wait_for(
                reader.get_order_book(token_id), timeout=clob_timeout_s()
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("order book read failed token_id=%s: %s", token_id, exc)
            return None
        return quote_for_size(book, side=side, size=size)

    def _assert_intent_fresh(self, request: OrderRequest) -> None:
        """Refuse an order intent whose deadline passed on the way here.

        The sandbox stamps ``expires_at`` when a decision leaves for this
        process. An intent that could not be submitted inside its window would
        execute at a price the agent never saw, so it dies here — before any
        other gate, all of which cost nothing but none of which matter for an
        order that is already stale. ``None`` means the caller did not date the
        intent (a control-plane-local caller), which stays valid.
        """
        expires_at = getattr(request, "expires_at", None)
        if expires_at is None:
            return
        if float(expires_at) < time.time():
            raise OrderExpiredError(
                f"order intent expired at {int(float(expires_at))}; refusing to "
                "submit a decision the agent made at a price it no longer has"
            )

    def _assert_armed(self, config: Any) -> None:
        """Mode, pause, kill switch, arming. Pure — no I/O, no allocation reads.

        Split out so the order path can refuse a paused agent or a disarmed
        worker before spending a single round trip. Every one of these is
        re-checked per call, never once at startup.
        """
        from agents.config import normalize_trading_mode

        if normalize_trading_mode(getattr(config, "trading_mode", "paper")) != "live":
            raise TradingBlocked("agent is not in live mode")
        if getattr(config, "trading_paused", False):
            raise TradingBlocked("agent trading is paused")
        if trading_kill_switch():
            raise KillSwitchActiveError()
        if not live_trading_armed():
            raise ConfigError("worker live trading is not armed")
        assert_live_armed()

    def _assert_stake_within_agent_cap(self, config: Any, *, stake_usd: float) -> None:
        """One agent against its own allocation. Pure arithmetic.

        Bounds this agent alone; ``_assert_stake_fits_shared_wallet`` bounds all
        of the owner's agents against the actual money.
        """
        policy = getattr(config, "scoring_policy", None)
        capital = float(getattr(policy, "starting_capital_usd", 0) or 0)
        fraction = float(getattr(policy, "max_stake_fraction", 0) or 0)
        if capital <= 0 or fraction <= 0:
            raise OperationBlocked("scoring policy has no enforceable capital cap")
        ceiling = capital * fraction
        if float(stake_usd) > ceiling + 1e-9:
            raise OperationBlocked(
                f"stake ${stake_usd:.2f} exceeds cap ${ceiling:.2f} "
                f"({fraction:.0%} of ${capital:.0f})"
            )
        if float(stake_usd) > capital + 1e-9:
            raise OperationBlocked(f"stake ${stake_usd:.2f} exceeds starting capital ${capital:.0f}")

    def _assert_agent_may_trade(
        self,
        config: Any,
        *,
        stake_usd: float | None,
        state: _WalletState | None = None,
    ) -> None:
        """Every gate, in one call. The entry point for non-order operations.

        ``state`` lets the order path hand in a wallet snapshot it already read
        off the event loop; without it the shared-wallet gate reads its own,
        which blocks. Cancel, redeem and status pass ``stake_usd=None`` and so
        never reach either.
        """
        self._assert_armed(config)
        if stake_usd is None:
            return
        self._assert_stake_fits_shared_wallet(
            config, stake_usd=float(stake_usd), state=state
        )
        self._assert_stake_within_agent_cap(config, stake_usd=float(stake_usd))

    def _assert_market_not_claimed(
        self,
        config: Any,
        request: OrderRequest,
        *,
        state: _WalletState | None = None,
    ) -> None:
        """Only one of an owner's live agents may hold a given market.

        Enforced here rather than in the sandbox because only the control plane
        can see the owner's other agents. Buys only: a sell is the exit of a
        position that already exists, and blocking it would trap the agent in a
        market it is trying to leave.

        The reason this matters is reconciliation. Position state is reported per
        *wallet*, so two agents in one condition are indistinguishable on-chain —
        when one exits fully the wallet still reports the condition open, and
        that agent's row is kept forever without ever booking its exit.
        """
        if str(getattr(request, "side", "")).upper() != "BUY":
            return
        condition_id = str(getattr(request, "condition_id", "") or "").strip()
        if not condition_id:
            return
        if not callable(getattr(self._registry, "list_agents", None)):
            return

        from trading.allocation import AllocationError, assert_condition_unclaimed

        try:
            assert_condition_unclaimed(
                self._registry,
                agent_id=getattr(config, "agent_id", ""),
                condition_id=condition_id,
                exposure=None if state is None else state.exposure,
            )
        except AllocationError as exc:
            raise OperationBlocked(str(exc)) from exc

    def _read_wallet_state(self) -> _WalletState:
        """The owner's wallet row, open-position exposure, and pUSD balance.

        Every read here is a blocking synchronous request — the store methods
        are plain ``def`` and the balance is a raw ``eth_call`` — so this is
        called through ``asyncio.to_thread`` on the order path. Gathering all
        three in one place is what makes that possible: the gates used to
        interleave a dozen such reads with their own logic.

        ``balance_usd`` and ``exposure`` are ``None`` when unavailable, which
        the gates read as "do not block". A wallet that cannot be read is not
        evidence of insolvency, and the per-agent cap still applies.
        """
        load = getattr(self._registry, "load_user_wallet", None)
        if not callable(load):
            return _WalletState()
        try:
            wallet = load() or {}
        except Exception as exc:  # noqa: BLE001
            logger.warning("user wallet read failed: %s", exc)
            return _WalletState()
        address = str(wallet.get("wallet_address") or "").strip()
        if not address:
            return _WalletState()

        from trading.allocation import AllocationError, read_exposure
        from trading.wallet_balance import get_pusd_balance

        balance: float | None
        try:
            balance = float(get_pusd_balance(address))
        except Exception as exc:  # noqa: BLE001
            logger.warning("shared-wallet balance read failed: %s", exc)
            balance = None

        exposure: Any | None
        try:
            exposure = read_exposure(self._registry)
        except AllocationError as exc:
            logger.warning("shared-wallet exposure read failed: %s", exc)
            exposure = None
        return _WalletState(
            address=address,
            balance_usd=balance,
            exposure=exposure,
            wallet=wallet,
        )

    def _assert_stake_fits_shared_wallet(
        self,
        config: Any,
        *,
        stake_usd: float,
        state: _WalletState | None = None,
    ) -> None:
        """Every agent this owner runs shares one wallet.

        The per-agent cap bounds one agent against its own allocation. This
        bounds all of them against the actual money, which Polymarket cannot do
        for us: it sizes an order against the whole wallet balance and has no
        idea the pool is shared. A balance read that fails is not allowed to
        block trading — the per-agent cap still applies — but a read that
        succeeds and says there is not enough is.

        ``state`` is the snapshot the order path already read off the loop.
        Without one this reads its own, which blocks the caller.
        """
        from trading.allocation import AllocationError, assert_stake_fits_pool

        resolved = self._read_wallet_state() if state is None else state
        if not resolved.address or resolved.balance_usd is None:
            return
        try:
            assert_stake_fits_pool(
                self._registry,
                stake_usd=stake_usd,
                balance_usd=resolved.balance_usd,
                exposure=resolved.exposure,
            )
        except AllocationError as exc:
            raise OperationBlocked(str(exc)) from exc

    def _signing_wallet(
        self, *, wallet: dict[str, Any] | None = None
    ) -> tuple[Any, str, str]:
        """Validate current signing configuration and resolve this owner's EOA."""
        from eth_utils.address import to_checksum_address
        from trading.config import privy_config
        from trading.signers import WalletUnavailableError

        cfg = privy_config()
        if cfg is None:
            raise ConfigError(
                "PRIVY_APP_ID/_APP_SECRET/_AUTHORIZATION_KEY/_OWNER_QUORUM_ID "
                "are not set. Agent wallets are custodied by Privy; without "
                "these the control plane cannot sign anything."
            )

        # One wallet per user, shared by all their agents. Reuses the row the
        # order path already read rather than fetching it a second time — it is
        # a blocking call, and the two reads were adjacent in the same order.
        row = self._registry.load_user_wallet() if wallet is None else wallet
        wallet = row or {}
        wallet_id = str(wallet.get("privy_wallet_id") or "").strip()
        signer_address = str(wallet.get("signer_address") or "").strip()
        if not wallet_id or not signer_address:
            raise WalletUnavailableError(
                "this agent's owner has no provisioned trading wallet"
            )
        return cfg, wallet_id, str(to_checksum_address(signer_address))

    def _signer_for(
        self,
        config: Any,
        *,
        wallet: dict[str, Any] | None = None,
        reuse_connections: bool = False,
    ) -> Any:
        """Construct and audit a Privy signer when a session needs one."""
        from trading.config import privy_timeout_s
        from clients.privy import PrivyClient
        from trading.signers import PrivySigner

        cfg, wallet_id, signer_address = self._signing_wallet(wallet=wallet)

        self._registry.record_credential_access(
            config.agent_id, reason="trading_service.privy_sign"
        )
        client = PrivyClient(
            app_id=cfg.app_id,
            app_secret=cfg.app_secret,
            authorization_key=cfg.authorization_key,
            timeout_s=privy_timeout_s(),
            reuse_connections=reuse_connections,
        )
        return PrivySigner(
            client,
            wallet_id=wallet_id,
            address=signer_address,
            owner_quorum_id=str((wallet or {}).get("owner_quorum_id") or ""),
            configured_quorum_id=cfg.owner_quorum_id,
        )

    def _builder_key(self) -> Any:
        api_key = builder_api_key()
        if api_key is None:
            raise ConfigError(
                "POLYMARKET_BUILDER_API_KEY/_SECRET/_PASSPHRASE are not set. Every "
                "agent wallet is a Deposit Wallet, and Deposit Wallet actions "
                "(deployment, approvals, transfers) require a Builder API key to be "
                "gasless. Refusing to construct a trading client that would fail "
                "deep inside the SDK on the first such action instead."
            )
        return api_key

    async def _run_on_session(
        self,
        config: Any,
        action: Callable[[LiveGateway], Awaitable[Any]],
        *,
        exclusive: bool = False,
        state: _WalletState | None = None,
    ) -> Any:
        """Run ``action`` against the owner's pooled client, off this loop.

        Three things happen here that used to happen per order on the event
        loop, and each was costing real time:

        1. The Builder key and Privy config are checked first, so a
           misconfigured deployment refuses without a round trip.
        2. The current wallet identity is checked on every call. Signer
           construction and its blocking audit write happen only on a pool
           miss, in a worker thread.
        3. The SDK client itself is pooled per wallet on a dedicated loop
           (``trading.session``), so ``create`` — four round trips and a Privy
           signature — happens once per TTL instead of once per order, and the
           blocking signature never stalls the API.

        ``exclusive`` serializes same-wallet work for gasless relayer calls,
        whose batches carry a nonce. CLOB orders are off-chain signatures and
        pass it as ``False``.
        """
        api_key = self._builder_key()
        wallet = None if state is None else state.wallet
        if wallet is None:
            # Read the row here, not inside ``_signing_wallet``, so its owner
            # quorum can ride along to the signer (it explains a Privy 401).
            wallet = await asyncio.to_thread(self._registry.load_user_wallet)
        # ``or {}``: no row means no wallet, and ``_signing_wallet`` says so
        # without reading the registry a second time on the event loop.
        wallet = wallet or {}
        _, wallet_key, address = self._signing_wallet(wallet=wallet)
        owner_quorum_id = str(wallet.get("owner_quorum_id") or "")

        async def factory() -> Any:
            signer = await asyncio.to_thread(
                self._signer_for,
                config,
                wallet={
                    "privy_wallet_id": wallet_key,
                    "signer_address": address,
                    "owner_quorum_id": owner_quorum_id,
                },
                reuse_connections=True,
            )
            # wallet=None lets the SDK derive and, if needed, deploy the
            # signer's Deposit Wallet — every agent wallet is one, there is no
            # EOA fallback.
            return await UnifiedClientAdapter.create_secure(
                signer=signer, wallet=None, api_key=api_key
            )

        async def run(adapter: Any) -> Any:
            # LiveGateway is a thin per-call wrapper that re-checks arming and
            # the kill switch. Deliberately never ``aclose``d here: the adapter
            # underneath it belongs to the pool, and closing it would defeat
            # the pooling and break the next caller's client mid-flight.
            return await action(LiveGateway(adapter))

        return await session.run_with_trader(
            wallet_key, factory=factory, action=run, exclusive=exclusive
        )

    async def _assert_book_within_policy(self, request: OrderRequest) -> None:
        """Pre-trade slippage gate.

        A taker order (FAK/FOK) has no limit price to protect it, so refuse
        outright when the resting depth cannot fill the size or would fill it
        worse than policy. A limit order is already bounded by its own price.
        """
        if request.order_type not in {"FAK", "FOK"}:
            return
        reference = request.price
        quote = await self.book_quote(
            token_id=request.token_id, side=request.side, size=request.size
        )
        if quote is None:
            raise OperationBlocked(
                "cannot price a market order without an order book; refusing to "
                "submit an unbounded taker order"
            )
        if not quote.depth_sufficient:
            raise OperationBlocked(
                f"order book holds only {quote.fillable_size} of the "
                f"{request.size} requested on {request.side}"
            )
        if reference is None or quote.vwap is None:
            return
        assert_within_slippage(
            expected=reference,
            actual=quote.vwap,
            side=request.side,
            limit_bps=max_slippage_bps(),
        )

    async def execute_order(
        self, config: Any, request: OrderRequest, *, stake_usd: float | None
    ) -> OrderRecord:
        from fleet.route_store import get_route_store
        from trading.submissions import replay_submission

        store = get_route_store()
        if store is not None:
            if not request.idempotency_key:
                raise ValueError("durable live orders require an idempotency key")
            # Replaying an existing order performs no trade. Balance, freshness,
            # pause and market gates must not prevent its bookkeeping recovery.
            record = await replay_submission(
                store, user_id=str(self._registry.user_id), agent_id=str(config.agent_id), request=request
            )
            if record is not None:
                return record
        return await self._execute_order(config, request, stake_usd=stake_usd, submission_store=store)

    async def _execute_order(
        self,
        config: Any,
        request: OrderRequest,
        *,
        stake_usd: float | None,
        submission_store: Any = None,
    ) -> OrderRecord:
        # Ordered by cost. A stale intent is refused before anything else — it
        # is already dead on arrival. The pure gates then refuse a paused agent
        # or a disarmed worker for free; the book read is a network call but
        # depends on nothing the reservation ledger holds, so it runs before
        # the lock.
        self._assert_intent_fresh(request)
        self._assert_armed(config)
        if stake_usd is not None:
            self._assert_stake_within_agent_cap(config, stake_usd=float(stake_usd))
        await self._assert_book_within_policy(request)

        from trading.allocation import (
            assert_condition_not_in_flight,
            release,
            reservation_lock,
            reserve,
        )

        user_id = str(self._registry.user_id)
        reservation_key = str(
            getattr(request, "idempotency_key", "") or f"{config.agent_id}:{id(request)}"
        )

        # Check and reserve under one lock, per owner.
        #
        # Hold this order's notional against the shared wallet from the moment
        # it is submitted. Polymarket sizes the next order against the whole
        # wallet minus everything resting, so without this two of an owner's
        # agents can each pass their own cap and jointly overdraw the pool.
        # Keyed by the client order id, which is also how the merged fill stream
        # is attributed back to one agent.
        #
        # What makes the ledger sound is that ``in_flight_usd`` is read inside
        # the gate and ``reserve`` follows it with no ``await`` in between, so
        # a second order for this owner cannot pass a check against a balance
        # the first has already claimed. Before this path was reordered the
        # book read sat in that gap and both orders passed.
        #
        # The lock is not carrying that guarantee — it protects the section
        # against a future edit reintroducing an await, and covers the one part
        # of the check that *is* a snapshot: ``committed_usd``, read before the
        # threaded hop. It is released before submission, so signing and
        # posting — the slow part — still overlap across owners.
        request_condition = str(getattr(request, "condition_id", "") or "")
        is_buy = str(getattr(request, "side", "")).upper() == "BUY"
        async with reservation_lock(user_id):
            state = await asyncio.to_thread(self._read_wallet_state)
            self._assert_agent_may_trade(config, stake_usd=stake_usd, state=state)
            self._assert_market_not_claimed(config, request, state=state)
            if is_buy:
                # _assert_market_not_claimed reads RECORDED positions, so it
                # cannot see an order already flying into this market — which
                # is the entire duration of a concurrent wake's decision, and
                # on a shared pool those two wakes are on different machines
                # with no lock between them.
                assert_condition_not_in_flight(
                    user_id,
                    agent_id=str(getattr(config, "agent_id", "") or ""),
                    condition_id=request_condition,
                )
            if stake_usd is not None:
                reserve(
                    user_id,
                    reservation_key,
                    float(stake_usd),
                    condition_id=request_condition if is_buy else "",
                    agent_id=str(getattr(config, "agent_id", "") or ""),
                )

        async def submit() -> OrderRecord:
            return await self._run_on_session(
                config,
                lambda gateway: asyncio.wait_for(
                    gateway.submit_order(request), timeout=clob_timeout_s()
                ),
                state=state,
            )

        from trading.submissions import submit_once

        # The claim is written only after all pre-trade gates pass. Once venue
        # interaction begins, a lost answer must retain its reservation.
        try:
            record = await submit_once(
                submission_store, user_id=user_id, agent_id=str(config.agent_id),
                request=request, submit=submit,
            )
        except Exception as exc:
            from trading.clients.polymarket_adapter import failed_before_send

            if failed_before_send(exc):
                # Nothing was sent, so nothing is resting: holding the stake would
                # count it against the wallet a second time when the retry arrives.
                release(user_id, reservation_key)
            raise

        # A terminal outcome frees the reservation: filled capital is real spend
        # the balance already reflects, and a rejected order never committed
        # anything. SUBMITTED and LIVE are still resting so they keep the hold,
        # and UNKNOWN keeps it too — holding capital we are unsure about is the
        # safe direction to be wrong in.
        if getattr(record, "status", None) not in _RESTING_STATUSES:
            release(user_id, reservation_key)

        self._warn_on_adverse_fill(request, record)
        return record

    def _warn_on_adverse_fill(self, request: OrderRequest, record: OrderRecord) -> None:
        """A fill cannot be unwound, so a breach here is a loud audit line."""
        fill = record.fill_price
        if fill is None or request.price is None:
            return
        observed = slippage_bps(request.price, fill, side=request.side)
        if observed > max_slippage_bps():
            logger.error(
                "live fill breached slippage policy agent_order=%s side=%s "
                "expected=%s filled=%s adverse_bps=%s limit_bps=%s",
                record.exchange_order_id,
                request.side,
                request.price,
                fill,
                observed,
                max_slippage_bps(),
            )

    async def cancel_order(self, config: Any, order_id: str) -> CancelResult:
        _assert_polymarket_id(order_id, "order")
        self._assert_agent_may_trade(config, stake_usd=None)
        return await self._run_on_session(
            config,
            lambda gateway: asyncio.wait_for(
                gateway.cancel_order(order_id), timeout=clob_timeout_s()
            ),
        )

    async def redeem(self, config: Any, *, condition_id: str) -> bool:
        """Claim proceeds on a resolved market.

        Returns False when the installed SDK cannot redeem, which leaves the
        position pending settlement instead of pretending it closed.
        """
        _assert_polymarket_id(condition_id, "market")
        self._assert_agent_may_trade(config, stake_usd=None)
        try:
            # Redemption is a gasless relayer batch, and those carry a nonce —
            # exclusive so two of an owner's agents cannot interleave one.
            await self._run_on_session(
                config,
                lambda gateway: asyncio.wait_for(
                    gateway.redeem(condition_id), timeout=clob_timeout_s()
                ),
                exclusive=True,
            )
        except NotImplementedError as exc:
            logger.warning(
                "redeem unavailable agent_id=%s condition_id=%s: %s",
                getattr(config, "agent_id", ""),
                condition_id,
                exc,
            )
            return False
        return True

    async def has_open_sell(self, config: Any, token_id: str) -> bool | None:
        """Whether a SELL rests on this token; ``None`` when that cannot be told."""
        self._assert_agent_may_trade(config, stake_usd=None)
        try:
            page = await self._run_on_session(
                config,
                lambda gateway: asyncio.wait_for(
                    gateway.open_orders(token_id), timeout=clob_timeout_s()
                ),
            )
            if any(str(order.side).upper() == "SELL" for order in page.items):
                return True
            return None if page.has_more else False
        except Exception as exc:  # noqa: BLE001
            logger.warning("open orders read failed agent_id=%s: %s", config.agent_id, exc)
            return None

    async def get_order(self, config: Any, order_id: str) -> OrderRecord | None:
        _assert_polymarket_id(order_id, "order")
        self._assert_agent_may_trade(config, stake_usd=None)
        try:
            raw = await self._run_on_session(
                config,
                lambda gateway: asyncio.wait_for(
                    gateway.get_order(order_id), timeout=clob_timeout_s()
                ),
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("get_order failed agent_id=%s: %s", config.agent_id, exc)
            return None
        fields = raw if isinstance(raw, dict) else raw.model_dump(mode="json")
        token_id = str(fields.get("token_id") or fields.get("asset_id") or "")
        side = str(fields.get("side") or "BUY").upper()
        if side not in {"BUY", "SELL"}:
            side = "BUY"
        size = Decimal(str(fields.get("original_size") or fields.get("size") or 0))
        req = OrderRequest(token_id=token_id or "unknown", side=side, size=size or Decimal("0"))  # type: ignore[arg-type]
        record = record_from_sdk(raw, req)
        if not record.exchange_order_id:
            record.exchange_order_id = order_id
        return record


__all__ = [
    "TokenUnresolvedError",
    "TradingBlocked",
    "TradingService",
]
