"""The only module that imports polymarket-client callables."""
from __future__ import annotations

import inspect
import logging
from decimal import Decimal
from typing import Any, Literal, Protocol, runtime_checkable

logger = logging.getLogger(__name__)

Side = Literal["BUY", "SELL"]
MarketOrderType = Literal["FAK", "FOK"]

#: Parameter names the CLOB SDK may expose for a caller-supplied order id.
#: Passing one lets the venue reject a duplicate submission instead of filling
#: it twice, so we probe rather than assume a single spelling.
_CLIENT_ID_PARAMS = ("client_order_id", "client_id", "idempotency_key", "order_id")
#: Method names a secure client may expose for redeeming a resolved position.
_REDEEM_METHODS = ("redeem_positions", "redeem_position", "redeem")


def _accepted_kwarg(fn: Any, names: tuple[str, ...]) -> str | None:
    """First parameter in ``names`` the callable actually accepts."""
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return None
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
        # **kwargs forwards to an unknown signature; guessing risks a 400.
        return None
    for name in names:
        if name in params:
            return name
    return None


def _client_id_kwargs(fn: Any, client_order_id: str | None) -> dict[str, Any]:
    if not client_order_id:
        return {}
    param = _accepted_kwarg(fn, _CLIENT_ID_PARAMS)
    if param is None:
        logger.debug("SDK order call takes no client order id; skipping idempotency hint")
        return {}
    return {param: client_order_id}


#: Signers awaiting pickup by the patched ``Account.from_key``, keyed by an
#: opaque handle. The registry — rather than a module-level "current signer" —
#: is what makes the patch safe under concurrency: ``from_key`` stays a pure
#: function of its argument, so ten agents constructing clients at once cannot
#: see each other's signer.
_SIGNERS: dict[str, Any] = {}

_SEAM_INSTALLED = False


def _register_signer(signer: Any) -> str:
    import uuid

    handle = f"conduence-signer:{uuid.uuid4().hex}"
    _SIGNERS[handle] = signer
    return handle


def _install_signer_seam() -> None:
    """Teach the SDK to accept an external signer. Idempotent.

    ``polymarket-client==0.5.0`` exposes no way to supply one:
    ``AsyncSecureClient._create`` requires a non-empty ``private_key`` string
    and calls ``Account.from_key(private_key)`` (``clients/async_secure.py:401``).
    The resulting object is only ever duck-typed — ``LocalAccount`` appears
    inside ``cast(...)`` — so substituting ``Account`` in that one module is
    enough, and it is done here because this module is already the only one that
    imports polymarket-client callables.

    A real private key still works: an unrecognised argument falls through to
    the genuine ``Account.from_key``.

    Scope note: ``clients/secure.py``, ``_internal/actions/perps/credentials.py``
    and ``perps/signing.py`` each hold their own ``Account`` global. This repo
    imports neither the sync client nor perps — asserted by
    ``tests/contract/test_repo_conventions.py`` — so patching ``async_secure``
    alone is sufficient. If that assertion ever fails, patch those too rather
    than debugging ``UserInputError: Invalid private_key``.

    The right long-term fix is a ``signer=`` parameter upstream. Until then this
    is pinned to 0.5.0 and ``_seam_target_exists`` fails loudly on a bump.
    """
    global _SEAM_INSTALLED
    if _SEAM_INSTALLED:
        return
    from polymarket.clients import async_secure

    if not _seam_target_exists():
        raise RuntimeError(
            "polymarket-client changed: AsyncSecureClient._create no longer "
            "references Account, so the external-signer seam would silently "
            "stop working and every order would be signed by a key we do not "
            "have. Re-verify against the installed SDK before bumping the pin."
        )

    real_account = async_secure.Account

    class _SignerDispatchingAccount:
        @staticmethod
        def from_key(key: Any) -> Any:
            signer = _SIGNERS.get(key) if isinstance(key, str) else None
            if signer is not None:
                return signer
            return real_account.from_key(key)

        def __getattr__(self, name: str) -> Any:  # pragma: no cover - passthrough
            return getattr(real_account, name)

    async_secure.Account = _SignerDispatchingAccount()
    _SEAM_INSTALLED = True


def sdk_environment() -> Any:
    """The SDK's ``PRODUCTION`` environment, with its Polygon RPC taken from
    ``POLYGON_RPC_URL`` (``trading.wallet_balance.rpc_url``).

    The SDK hardcodes ``rpc_url="https://polygon.drpc.org"``, whose free plan
    rejects JSON-RPC batches of more than 10 calls with a 400. Deposit Wallet
    deployment checks every trading approval in one ``eth_call_batch`` (15
    calls in polymarket-client 0.5.0), and the SDK only splits a batch after
    a 5xx, so on that default provisioning always fails — surfaced by the SDK
    as "blocked by Cloudflare with status 400". Routing the SDK through the
    same configurable RPC as the balance reads is the fix.

    ``with_environment_config`` is private SDK API; ``polymarket-client`` is
    pinned in ``requirements.txt``, so a rename fails loudly on upgrade.
    """
    import dataclasses

    from polymarket._internal.environment import (
        get_environment_config,
        with_environment_config,
    )
    from polymarket.environments import PRODUCTION
    from trading.wallet_balance import rpc_url

    config = get_environment_config(PRODUCTION)
    url = rpc_url()
    if url == config.rpc_url:
        return PRODUCTION
    return with_environment_config(
        PRODUCTION, config=dataclasses.replace(config, rpc_url=url)
    )


def _seam_target_exists() -> bool:
    """Does ``_create`` still reach ``Account`` by that name?

    A canary for the monkeypatch. Cheap, hermetic, and the difference between a
    loud failure and signatures produced by the wrong key.
    """
    from polymarket.clients.async_secure import AsyncSecureClient

    create = getattr(AsyncSecureClient._create, "__func__", AsyncSecureClient._create)
    return "Account" in getattr(create, "__code__").co_names


def venue_refusal(exc: BaseException) -> str | None:
    """The reason when the order was refused outright, so none of it exists.

    The venue answers a refused order (balance, allowance, size, price) with a
    4xx, which the SDK raises; the SDK's own checks raise before anything is
    posted. A timeout, a dropped connection, a 5xx or an unreadable reply stay
    uncertain, and so does a "duplicate" refusal: that order is already there.
    A 401 is not about the order but about who sent it (see
    ``failed_before_send``). A 403 can be a geoblock or a restricted account,
    which no retry clears, so it is a refusal: reported, not resent forever.
    """
    from polymarket.errors import (
        InsufficientAllowanceError,
        InsufficientLiquidityError,
        RequestRejectedError,
        UserInputError,
    )

    reason = str(exc) or type(exc).__name__
    if isinstance(exc, (UserInputError, InsufficientAllowanceError, InsufficientLiquidityError)):
        return reason
    if (
        isinstance(exc, RequestRejectedError)
        and exc.status in {400, 403, 422}
        and "duplicat" not in reason.lower()
    ):
        return reason
    return None


def failed_before_send(exc: BaseException) -> bool:
    """True when ``exc`` means the order never reached the book and may be sent again.

    A signing failure comes before the POST, so no byte of the order reached the
    venue; a rate-limited request is turned away unprocessed, and so is one the
    venue answers 401 (expired or rotated credentials): it never looked at the
    order. A 403 is not here: it may be a geoblock that never clears. Walks only ``__cause__`` (an
    explicit ``raise ... from``), never ``__context__``, so an unrelated error
    that merely happened during another one's handling is not taken for one.
    Anything else, a timeout above all, is left uncertain: the order may exist.
    """
    from clients.privy import PrivyError
    from polymarket.errors import RateLimitError, RequestRejectedError
    from polymarket.errors import SigningError as SdkSigningError
    from trading.signers import SigningError

    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen and len(seen) < 8:
        if isinstance(current, (SigningError, SdkSigningError, PrivyError, RateLimitError)):
            return True
        if isinstance(current, RequestRejectedError) and current.status == 401:
            return True
        seen.add(id(current))
        current = current.__cause__
    return False


@runtime_checkable
class PolymarketMarketReader(Protocol):
    async def search_markets(self, query: str, *, page_size: int = 10) -> list[Any]: ...

    async def get_market(
        self,
        *,
        slug: str | None = None,
        market_id: str | None = None,
        url: str | None = None,
    ) -> Any: ...

    async def list_markets(
        self,
        *,
        closed: bool | None = False,
        condition_ids: list[str] | None = None,
        page_size: int = 20,
    ) -> list[Any]: ...

    async def get_order_book(self, token_id: str) -> Any: ...

    async def aclose(self) -> None: ...


@runtime_checkable
class PolymarketTrader(PolymarketMarketReader, Protocol):
    async def get_order(self, order_id: str) -> Any: ...

    async def list_open_orders(self, token_id: str) -> Any: ...

    async def place_limit_order(
        self,
        *,
        token_id: str,
        price: Decimal | str,
        size: Decimal | str,
        side: Side,
        post_only: bool = False,
        expiration: int | None = None,
        client_order_id: str | None = None,
    ) -> Any: ...

    async def place_market_order(
        self,
        *,
        token_id: str,
        side: Side,
        amount: Decimal | str | None = None,
        shares: Decimal | str | None = None,
        order_type: MarketOrderType = "FAK",
        client_order_id: str | None = None,
    ) -> Any: ...

    async def cancel_order(self, order_id: str) -> Any: ...

    async def cancel_all(self) -> Any: ...

    async def redeem_positions(self, *, condition_id: str) -> Any: ...


class UnifiedClientAdapter:
    """Wraps AsyncPublicClient and optionally AsyncSecureClient."""

    def __init__(self, public: Any, secure: Any | None = None) -> None:
        self._public = public
        self._secure = secure
        self._signer: Any | None = None

    @classmethod
    async def create_public(cls) -> UnifiedClientAdapter:
        from polymarket import AsyncPublicClient

        public = AsyncPublicClient()
        await public.__aenter__()
        return cls(public=public, secure=None)

    @classmethod
    async def create_secure(
        cls,
        *,
        signer: Any,
        wallet: str | None = None,
        api_key: Any | None = None,
    ) -> UnifiedClientAdapter:
        """Construct an authenticated secure client around ``signer``.

        ``signer`` satisfies ``trading.signers.Signer`` — in production a
        ``PrivySigner``, so no private key exists in this process. See
        ``_install_signer_seam`` for how it reaches the SDK, which has no
        signer-injection parameter of its own.

        ``api_key`` (a ``BuilderApiKey`` or ``RelayerApiKey``) is what makes
        Deposit Wallet actions — deployment, trading approvals, transfers —
        gasless. Every agent wallet is a Deposit Wallet (``wallet=None`` lets
        the SDK derive it from the signer), so omitting ``api_key`` here is
        not a degraded-but-working mode: the SDK raises the first time any of
        those actions is attempted. Callers are expected to have already
        checked for a configured key and failed closed before reaching here.

        The adapter owns the signer's optional ``close()`` hook, including on
        construction failure, so a pooled Privy connection shares its lifetime.
        """
        from polymarket import AsyncSecureClient

        handle = None
        adapter = None
        try:
            _install_signer_seam()
            handle = _register_signer(signer)
            secure = await AsyncSecureClient.create(
                private_key=handle,
                wallet=wallet,
                api_key=api_key,
                environment=sdk_environment(),
            )
            adapter = cls(public=secure, secure=secure)
            adapter._signer = signer
            await secure.__aenter__()
            return adapter
        except BaseException:
            try:
                if adapter is not None:
                    await adapter.aclose()
                else:
                    close = getattr(signer, "close", None)
                    if callable(close):
                        close()
            except Exception as exc:  # preserve the construction error
                logger.warning("failed trading client cleanup: %s", exc)
            raise
        finally:
            _SIGNERS.pop(handle, None)

    def _reader(self) -> Any:
        return self._public

    def _trader(self) -> Any:
        if self._secure is None:
            raise RuntimeError("Mutating call requires AsyncSecureClient (LIVE path only)")
        return self._secure

    @property
    def wallet_address(self) -> str:
        """The resolved account wallet — a Deposit Wallet address, not the
        signer's own EOA address, since ``create_secure`` is always called
        with ``wallet=None``. Only meaningful for a secure (LIVE) client."""
        return str(self._trader().wallet)

    async def setup_trading_approvals(self) -> None:
        """Approve pUSD/Conditional-Token allowances for both CLOB exchanges.

        Idempotent on the SDK side — already-approved allowances are skipped —
        so this is safe to call on every provisioning attempt, not just the
        first.
        """
        await self._trader().setup_trading_approvals()

    async def transfer_erc20(
        self, *, token_address: str, recipient_address: str, amount: int
    ) -> str:
        """Submit a gasless ERC-20 transfer and wait for a terminal outcome.

        Returns the settled transaction hash.
        """
        handle = await self._trader().transfer_erc20(
            token_address=token_address,
            recipient_address=recipient_address,
            amount=amount,
        )
        outcome = await handle.wait()
        return str(outcome.transaction_hash)

    async def search_markets(self, query: str, *, page_size: int = 10) -> list[Any]:
        pages = self._reader().search(q=query, page_size=page_size)
        page = await pages.first_page()
        return list(page.items)

    async def get_market(
        self,
        *,
        slug: str | None = None,
        market_id: str | None = None,
        url: str | None = None,
    ) -> Any:
        return await self._reader().get_market(id=market_id, slug=slug, url=url)

    async def list_markets(
        self,
        *,
        closed: bool | None = False,
        condition_ids: list[str] | None = None,
        page_size: int = 20,
    ) -> list[Any]:
        pages = self._reader().list_markets(
            closed=closed,
            condition_ids=condition_ids,
            page_size=page_size,
        )
        page = await pages.first_page()
        return list(page.items)

    async def get_order_book(self, token_id: str) -> Any:
        return await self._reader().get_order_book(token_id=token_id)

    async def get_order(self, order_id: str) -> Any:
        order = await self._trader().get_order(order_id=order_id)
        if not order.size_matched or not order.associate_trades:
            return order
        # OpenOrder.price is a LIMIT, not the execution VWAP. Resolve the
        # associated trades; maker orders may be only one leg of a trade.
        size, notional = Decimal(0), Decimal(0)
        for trade_id in set(order.associate_trades):
            page = await self._trader().list_account_trades(id=trade_id).first_page()
            for trade in page.items:
                if trade.id != trade_id or str(trade.status).lower() == "failed":
                    continue
                if trade.taker_order_id == order_id and trade.token_id == order.token_id:
                    size += trade.size
                    notional += trade.size * trade.price
                else:
                    for maker in trade.maker_orders:
                        if maker.order_id == order_id and maker.token_id == order.token_id:
                            size += maker.matched_amount
                            notional += maker.matched_amount * maker.price
        raw = order.model_dump(mode="json")
        if size > 0 and abs(size - order.size_matched) <= Decimal("0.000001"):
            raw["average_price"] = str(notional / size)
        return raw

    async def list_open_orders(self, token_id: str) -> Any:
        """The first page of this account's open orders on one token."""
        return await self._trader().list_open_orders(token_id=token_id).first_page()

    async def place_limit_order(
        self,
        *,
        token_id: str,
        price: Decimal | str,
        size: Decimal | str,
        side: Side,
        post_only: bool = False,
        expiration: int | None = None,
        client_order_id: str | None = None,
    ) -> Any:
        place = self._trader().place_limit_order
        logger.info(
            "adapter.place_limit_order token_id=%s side=%s post_only=%s",
            token_id,
            side,
            post_only,
        )
        return await place(
            token_id=token_id,
            price=price,
            size=size,
            side=side,
            post_only=post_only,
            expiration=expiration,
            **_client_id_kwargs(place, client_order_id),
        )

    async def place_market_order(
        self,
        *,
        token_id: str,
        side: Side,
        amount: Decimal | str | None = None,
        shares: Decimal | str | None = None,
        order_type: MarketOrderType = "FAK",
        client_order_id: str | None = None,
    ) -> Any:
        place = self._trader().place_market_order
        logger.info(
            "adapter.place_market_order token_id=%s side=%s order_type=%s",
            token_id,
            side,
            order_type,
        )
        return await place(
            token_id=token_id,
            side=side,
            amount=amount,
            shares=shares,
            order_type=order_type,
            **_client_id_kwargs(place, client_order_id),
        )

    async def cancel_order(self, order_id: str) -> Any:
        logger.info("adapter.cancel_order order_id=%s", order_id)
        return await self._trader().cancel_order(order_id=order_id)

    async def cancel_all(self) -> Any:
        logger.info("adapter.cancel_all")
        return await self._trader().cancel_all()

    def supports_redeem(self) -> bool:
        secure = self._secure
        if secure is None:
            return False
        return any(callable(getattr(secure, name, None)) for name in _REDEEM_METHODS)

    async def redeem_positions(self, *, condition_id: str) -> Any:
        """Claim proceeds for a resolved market.

        The installed SDK may not expose redemption at all. Callers must treat
        ``NotImplementedError`` as "leave the position pending settlement"
        rather than falling back to a sell that cannot fill on a closed book.
        """
        secure = self._trader()
        for name in _REDEEM_METHODS:
            fn = getattr(secure, name, None)
            if not callable(fn):
                continue
            logger.info("adapter.%s condition_id=%s", name, condition_id)
            param = _accepted_kwarg(fn, ("condition_id", "market_id", "condition"))
            if param is None:
                return await fn(condition_id)
            return await fn(**{param: condition_id})
        raise NotImplementedError(
            "installed polymarket-client exposes no redeem method; "
            "resolved live positions must be redeemed out of band"
        )

    async def aclose(self) -> None:
        public, secure, signer = self._public, self._secure, self._signer
        self._public = self._secure = self._signer = None
        try:
            try:
                if secure is not None and secure is not public:
                    await secure.__aexit__(None, None, None)
            finally:
                if public is not None:
                    await public.__aexit__(None, None, None)
        finally:
            close = getattr(signer, "close", None)
            if callable(close):
                close()

    async def __aenter__(self) -> UnifiedClientAdapter:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()
