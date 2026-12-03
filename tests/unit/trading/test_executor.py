"""The sandbox→control-plane order transport boundary.

The sandbox holds no Privy key, no Builder key, and no arming flags, so a live
order only ever executes in the control plane. These tests pin the two halves
of that contract: the transport picks sides by *process role* — never by which
credentials happen to be present, which is how a sandbox once ran the
control-plane path in-process — and a refusal keeps its exception type across
the HTTP hop, because ``live.py`` branches on it.
"""
from __future__ import annotations
import time
from decimal import Decimal

import pytest

from trading.config import ConfigError, order_intent_ttl_s
from trading.signers import WalletUnavailableError
from trading.domain.models import (
    KillSwitchActiveError,
    MarketNotTradableError,
    OrderExpiredError,
    OrderRequest,
    TokenUnresolvedError,
)
from trading.executor import (
    ExecutionTransportError,
    RemoteExecutor,
    _pooled_execution_client,
    aclose_execution_clients,
    error_code_for,
    get_executor,
    raise_for_code,
    sandbox_execution_env,
)
from trading.pricing import PriceOutOfRangeError, SlippageExceededError
from trading.service import TradingBlocked


class TestTransportErrorMapping:
    """A refusal must arrive as the same exception it left as."""

    CASES = (
        (TradingBlocked("paused"), "trading_blocked", TradingBlocked),
        (KillSwitchActiveError(), "kill_switch", KillSwitchActiveError),
        (ConfigError("not armed"), "not_armed", ConfigError),
        (WalletUnavailableError("no wallet"), "credential", WalletUnavailableError),
        (TokenUnresolvedError("no token"), "token_unresolved", TokenUnresolvedError),
        (MarketNotTradableError("closed"), "market_not_tradable", MarketNotTradableError),
        (OrderExpiredError("stale"), "order_expired", OrderExpiredError),
        (SlippageExceededError("too wide"), "slippage", SlippageExceededError),
        (PriceOutOfRangeError("out of band"), "price_out_of_range", PriceOutOfRangeError),
    )

    @pytest.mark.parametrize(("exc", "code", "kind"), CASES)
    def test_round_trip(self, exc: Exception, code: str, kind: type[Exception]) -> None:
        assert error_code_for(exc) == code
        with pytest.raises(kind):
            raise_for_code(code, str(exc))

    def test_an_operation_refusal_keeps_its_scope_across_the_hop(self) -> None:
        """Same code as ever, so an older peer reads a TradingBlocked; the scope
        is what a newer one reads back as the per-operation refusal."""
        from trading.execution_errors import OperationBlocked, error_scope_for

        exc = OperationBlocked("stake over cap")
        assert error_code_for(exc) == "trading_blocked"
        assert error_scope_for(exc) == "operation"
        assert error_scope_for(TradingBlocked("paused")) == ""
        with pytest.raises(OperationBlocked):
            raise_for_code("trading_blocked", str(exc), scope="operation")
        with pytest.raises(TradingBlocked) as account_wide:
            raise_for_code("trading_blocked", "paused")
        assert not isinstance(account_wide.value, OperationBlocked)

    def test_an_unknown_failure_becomes_a_transport_error(self) -> None:
        assert error_code_for(RuntimeError("boom")) == "execution_failed"
        with pytest.raises(ExecutionTransportError):
            raise_for_code("execution_failed", "boom")

    def test_an_unrecognised_code_does_not_pass_silently(self) -> None:
        with pytest.raises(ExecutionTransportError):
            raise_for_code("something_new", "boom")


class _Reply:
    def __init__(self, status_code: int, payload: dict | None, text: str = "") -> None:
        self.status_code = status_code
        self._payload = payload
        self.text = text

    def json(self) -> dict:
        if self._payload is None:
            raise ValueError("not json")
        return self._payload


class _StubTransport:
    """Stands in for the HTTP hop so the executor contract is testable.

    A scripted entry that is an ``Exception`` is raised instead of returned, so
    a connect failure and its retry are expressible in the same script.
    """

    def __init__(self, *replies: _Reply | Exception) -> None:
        self._replies = list(replies)
        self.calls: list[tuple[str, dict, dict]] = []

    async def post(self, url, headers=None, json=None, timeout=None):  # noqa: A002
        self.calls.append((url, headers or {}, json or {}))
        nxt = self._replies.pop(0) if self._replies else _Reply(200, {"ok": True})
        if isinstance(nxt, Exception):
            raise nxt
        return nxt


@pytest.fixture()
def remote(monkeypatch: pytest.MonkeyPatch):
    """A RemoteExecutor whose pooled HTTP client is a scripted stub.

    The seam is the pool, not ``AsyncClient``: ``_post`` borrows a long-lived
    client per loop rather than opening one per call, so patching the
    constructor would leave the stub unused.
    """

    def _build(*replies: _Reply | Exception) -> tuple[RemoteExecutor, _StubTransport]:
        transport = _StubTransport(*replies)
        monkeypatch.setattr(
            "trading.remote._pooled_execution_client", lambda: transport
        )
        executor = RemoteExecutor(
            base_url="https://cp.example.com/",
            wake_token="wake-token",
            user_id="u1",
            agent_id="a1",
        )
        return executor, transport

    return _build


class TestRemoteExecutor:
    pytestmark = pytest.mark.asyncio

    async def test_it_sends_scope_and_the_wake_bearer_only(self, remote) -> None:
        record = {
            "id": "1",
            "exchange_order_id": "x1",
            "token_id": "t1",
            "side": "BUY",
            "size": "10",
            "filled_size": "10",
            "avg_fill_price": "0.45",
            "correlation_id": "c1",
        }
        executor, transport = remote(_Reply(200, {"record": record}))
        out = await executor.execute_order(
            None,
            OrderRequest(token_id="t1", side="BUY", size=Decimal("10")),
            stake_usd=4.5,
        )
        assert out.fill_price == Decimal("0.45")
        url, headers, body = transport.calls[0]
        assert url == "https://cp.example.com/api/internal/trading/orders"
        assert headers["Authorization"] == "Bearer wake-token"
        # No per-agent secret rides along: the sandbox holds none, and the
        # control plane scopes the call from the body against its registry.
        assert "X-Agent-Execution-Token" not in headers
        assert body["user_id"] == "u1" and body["agent_id"] == "a1"
        assert body["stake_usd"] == 4.5

    async def test_entry_intent_receives_only_an_acceptance_not_an_order_record(self, remote) -> None:
        executor, transport = remote(_Reply(200, {"ok": True, "accepted": True}))
        await executor.submit_entry_intent(
            None,
            OrderRequest(
                token_id="t1",
                condition_id="c1",
                side="BUY",
                size=Decimal("10"),
                idempotency_key="buy_1",
            ),
            stake_usd=4.5,
            position={"position_id": "p1", "condition_id": "c1"},
            trigger_id="tr1",
            run_id="run1",
            conviction=0.7,
        )
        _, _, body = transport.calls[0]
        assert body["entry"]["position"]["position_id"] == "p1"
        assert body["entry"]["run_id"] == "run1"
        assert "record" not in body

    async def test_an_undated_intent_leaves_with_a_deadline(self, remote) -> None:
        # The control plane refuses an intent past expires_at, so the transport
        # must stamp one — an order that lingers between processes would
        # otherwise execute at a price the agent never saw.
        executor, transport = remote(_Reply(200, {"ok": True, "record": {
            "id": "1", "token_id": "t1", "side": "BUY", "size": "10",
            "filled_size": "0", "correlation_id": "c1",
        }}))
        await executor.execute_order(
            None,
            OrderRequest(token_id="t1", side="BUY", size=Decimal("10")),
            stake_usd=1.0,
        )
        _, _, body = transport.calls[0]
        sent = body["request"]["expires_at"]
        expected = int(time.time() + order_intent_ttl_s())
        assert sent is not None
        assert abs(sent - expected) <= 5

    async def test_a_deadline_the_caller_set_is_not_restamped(self, remote) -> None:
        executor, transport = remote(_Reply(200, {"ok": True, "record": {
            "id": "1", "token_id": "t1", "side": "BUY", "size": "10",
            "filled_size": "0", "correlation_id": "c1",
        }}))
        deadline = int(time.time()) + 30
        await executor.execute_order(
            None,
            OrderRequest(
                token_id="t1", side="BUY", size=Decimal("10"), expires_at=deadline
            ),
            stake_usd=1.0,
        )
        _, _, body = transport.calls[0]
        assert body["request"]["expires_at"] == deadline

    async def test_the_deadline_survives_the_wire_round_trip(self) -> None:
        # The boundary crossing in one assertion: what the sandbox serializes
        # is what the control plane's OrderRequest.model_validate accepts.
        request = OrderRequest(
            token_id="t1",
            side="BUY",
            size=Decimal("10"),
            price=Decimal("0.55"),
            expires_at=int(time.time()) + 60,
            idempotency_key="buy_x",
        )
        restored = OrderRequest.model_validate(request.model_dump(mode="json"))
        assert restored.expires_at == request.expires_at
        assert restored.price == request.price
        assert restored.idempotency_key == "buy_x"

    async def test_a_refusal_keeps_its_type(self, remote) -> None:
        executor, _ = remote(
            _Reply(409, {"error": "agent trading is paused", "code": "trading_blocked"})
        )
        with pytest.raises(TradingBlocked, match="paused"):
            await executor.execute_order(
                None,
                OrderRequest(token_id="t1", side="BUY", size=Decimal("10")),
                stake_usd=1.0,
            )

    async def test_a_closed_market_stays_a_closed_market(self, remote) -> None:
        executor, _ = remote(
            _Reply(409, {"error": "not accepting orders", "code": "market_not_tradable"})
        )
        with pytest.raises(MarketNotTradableError):
            await executor.execute_order(
                None,
                OrderRequest(token_id="t1", side="SELL", size=Decimal("10")),
                stake_usd=None,
            )

    async def test_a_stale_intent_stays_an_expired_intent(self, remote) -> None:
        executor, _ = remote(
            _Reply(409, {"error": "order intent expired", "code": "order_expired"})
        )
        with pytest.raises(OrderExpiredError):
            await executor.execute_order(
                None,
                OrderRequest(token_id="t1", side="BUY", size=Decimal("10")),
                stake_usd=1.0,
            )

    async def test_a_non_json_error_still_raises(self, remote) -> None:
        executor, _ = remote(_Reply(502, None, text="upstream exploded"))
        with pytest.raises(ExecutionTransportError, match="upstream exploded"):
            await executor.get_order(None, "x1")

    async def test_a_missing_record_is_not_silently_an_empty_order(self, remote) -> None:
        executor, _ = remote(_Reply(200, {"ok": True}))
        with pytest.raises(ExecutionTransportError, match="no record"):
            await executor.execute_order(
                None,
                OrderRequest(token_id="t1", side="BUY", size=Decimal("10")),
                stake_usd=1.0,
            )

    async def test_an_unknown_order_reads_as_absent_not_as_failure(self, remote) -> None:
        executor, _ = remote(_Reply(200, {"ok": True}))
        assert await executor.get_order(None, "x1") is None

    async def test_resolve_market_parses_venue_constraints(self, remote) -> None:
        executor, _ = remote(
            _Reply(
                200,
                {
                    "market": {
                        "token_id": "no-token",
                        "outcome": "no",
                        "tick_size": "0.01",
                        "min_order_size": "5",
                        "accepting_orders": True,
                    }
                },
            )
        )
        market = await executor.resolve_market(None, condition_id="c1", side="no")
        assert market.token_id == "no-token"
        assert market.tick_size == Decimal("0.01")
        assert market.tradable is True

    async def test_redeem_reports_whether_it_happened(self, remote) -> None:
        executor, _ = remote(_Reply(200, {"redeemed": False}))
        assert await executor.redeem(None, condition_id="c1") is False


def _sandbox_env(monkeypatch: pytest.MonkeyPatch, *, url: str | None) -> None:
    monkeypatch.setenv("USER_SANDBOX_RUNTIME", "1")
    monkeypatch.setenv("WAKE_AUTH_TOKEN", "wake")
    if url is None:
        monkeypatch.delenv("CONTROL_PLANE_URL", raising=False)
    else:
        monkeypatch.setenv("CONTROL_PLANE_URL", url)


class TestTransportSelection:
    """Role decides the side. Regression: selection used to probe for an
    ``AGENT_EXECUTION_TOKEN`` that no code ever minted, so every sandbox fell
    through to ``LocalExecutor`` and ran the control-plane order path
    in-process — with no keys, no balance, and no arming flags."""

    def test_a_sandbox_gets_the_remote_path(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _sandbox_env(monkeypatch, url="https://cp.example.com")
        assert sandbox_execution_env() == ("https://cp.example.com", "wake")
        executor = get_executor(user_id="u1", agent_id="a1", registry=object())
        assert getattr(executor, "transport", "") == "remote"

    def test_a_sandbox_with_a_registry_never_executes_orders_in_process(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The incident: a sandbox always has a registry, and a missing env var
        # used to demote the order onto the in-process control-plane path,
        # where it died at the first arming gate. No executor is the honest
        # answer — live.py then skips loudly.
        _sandbox_env(monkeypatch, url=None)
        assert sandbox_execution_env() is None
        assert get_executor(user_id="u1", agent_id="a1", registry=object()) is None

    def test_the_control_plane_gets_the_local_path(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("USER_SANDBOX_RUNTIME", raising=False)
        monkeypatch.delenv("CONTROL_PLANE_URL", raising=False)
        assert sandbox_execution_env() is None
        executor = get_executor(user_id="u1", agent_id="a1", registry=object())
        assert getattr(executor, "transport", "") == "local"

    def test_a_control_plane_url_does_not_make_the_control_plane_a_sandbox(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The control plane has CONTROL_PLANE_URL set too — pointing at
        # itself. Role, not the URL's presence, decides the side.
        monkeypatch.delenv("USER_SANDBOX_RUNTIME", raising=False)
        monkeypatch.setenv("CONTROL_PLANE_URL", "https://cp.example.com")
        assert sandbox_execution_env() is None
        executor = get_executor(user_id="u1", agent_id="a1", registry=object())
        assert getattr(executor, "transport", "") == "local"

    def test_no_role_and_no_registry_means_no_executor(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("USER_SANDBOX_RUNTIME", raising=False)
        monkeypatch.delenv("CONTROL_PLANE_URL", raising=False)
        assert get_executor(user_id="u1", agent_id="a1", registry=None) is None


class TestConnectResilience:
    """A dead handshake must not read as a dead order.

    A real WTI fill was lost because ``orders/get`` ``ConnectTimeout``'d: the
    client was rebuilt per call, so every status check paid a fresh TCP+TLS
    handshake, and the empty-stringing exception left nothing in the log to
    diagnose.
    """

    pytestmark = pytest.mark.asyncio

    async def test_a_connect_timeout_is_named_not_blank(self, remote) -> None:
        import httpx

        # str(ConnectTimeout()) is "" — without the class name the operator
        # sees only "call failed: " and cannot tell connect from read.
        executor, _ = remote(httpx.ConnectTimeout(""), httpx.ConnectTimeout(""))
        with pytest.raises(ExecutionTransportError) as caught:
            await executor.get_order(None, "order-1")
        assert "ConnectTimeout" in str(caught.value)

    async def test_one_connect_timeout_is_retried_and_succeeds(self, remote) -> None:
        import httpx

        record = {
            "id": "1",
            "exchange_order_id": "x1",
            "token_id": "t1",
            "side": "BUY",
            "size": "10",
            "filled_size": "10",
            "avg_fill_price": "0.45",
            "correlation_id": "c1",
        }
        executor, transport = remote(
            httpx.ConnectError("no route"), _Reply(200, {"record": record})
        )
        out = await executor.get_order(None, "order-1")
        assert out is not None and out.filled_size == Decimal("10")
        assert len(transport.calls) == 2

    async def test_two_connect_timeouts_still_raise(self, remote) -> None:
        import httpx

        executor, transport = remote(
            httpx.ConnectTimeout(""), httpx.ConnectTimeout("")
        )
        with pytest.raises(ExecutionTransportError):
            await executor.get_order(None, "order-1")
        # Retried exactly once, not a loop.
        assert len(transport.calls) == 2

    async def test_a_read_timeout_is_not_retried(self, remote) -> None:
        import httpx

        # The request reached the control plane, so replaying a non-idempotent
        # POST /orders could double-submit. Only connect-phase failures retry.
        executor, transport = remote(httpx.ReadTimeout("too slow"))
        with pytest.raises(ExecutionTransportError):
            await executor.execute_order(
                None,
                OrderRequest(token_id="t1", side="BUY", size=Decimal("10")),
                stake_usd=4.5,
            )
        assert len(transport.calls) == 1

    async def test_the_pool_reuses_one_client_per_loop(self) -> None:
        # Rebuilding per call is what made every status check re-handshake.
        try:
            first = _pooled_execution_client()
            assert _pooled_execution_client() is first
            assert first.is_closed is False
        finally:
            await aclose_execution_clients()

    async def test_connect_is_bounded_tighter_than_the_read(self) -> None:
        executor = RemoteExecutor(
            base_url="https://cp.example.com",
            wake_token="t",
            user_id="u1",
            agent_id="a1",
            timeout_s=120.0,
        )
        # The read stays long because the control plane may still be
        # submitting; establishing a connection is never slow when it works.
        assert executor._connect_timeout < executor._timeout


@pytest.mark.parametrize(
    ('side', 'making', 'taking', 'size', 'shares', 'price'),
    [('BUY', '1.9995', '13.33', '13.33', '13.33', '0.15'),
     ('SELL', '39.99', '5.5986', '39.99', '39.99', '0.14'),
     ('BUY', '1.5', '10', '20', '10', '0.15')],
)
def test_immediate_sdk_fills_are_not_read_as_zero(side, making, taking, size, shares, price):
    from polymarket.models.clob.order_response import AcceptedOrder
    from trading.gateways.live_gateway import record_from_sdk

    response = AcceptedOrder(order_id='order-1', status='matched', making_amount=making,
                             taking_amount=taking, trade_ids=('trade-1',), transactions_hashes=())
    result = record_from_sdk(response, OrderRequest(token_id='t1', side=side, size=size))
    assert (result.filled_size, result.fill_price) == (Decimal(shares), Decimal(price))
    assert result.fully_filled == (shares == size)


@pytest.mark.parametrize('response', [
    {'status': 'live', 'makingAmount': '5', 'takingAmount': '10'},
    {'status': 'delayed', 'makingAmount': '5', 'takingAmount': '10'},
    {'status': 'matched', 'makingAmount': 'NaN', 'takingAmount': '10'},
    {'status': 'matched', 'makingAmount': '5000000', 'takingAmount': '10000000'},
    {'status': 'matched', 'makingAmount': '11', 'takingAmount': '10'},
    {'status': 'matched', 'makingAmount': '-5', 'takingAmount': '10'},
    {'status': 'matched', 'success': False, 'makingAmount': '5', 'takingAmount': '10'},
])
def test_unconfirmed_or_invalid_amounts_do_not_become_inventory(response):
    from trading.gateways.live_gateway import record_from_sdk

    record = record_from_sdk(response, OrderRequest(token_id='t1', side='BUY', size=10))
    assert (record.filled_size, record.fill_price) == (Decimal(0), None)


def test_a_resting_partial_order_does_not_release_its_unfilled_remainder():
    from trading.gateways.live_gateway import record_from_sdk
    from trading.domain.order_state import OrderStatus

    result = record_from_sdk({'id': 'x1', 'status': 'live', 'size_matched': '4',
                              'average_price': '0.5'},
                             OrderRequest(token_id='t1', side='BUY', size=10))
    assert (result.status, result.filled_size, result.remaining_size) == (OrderStatus.LIVE, Decimal(4), Decimal(6))


class _SubmissionStore:
    """Atomic database boundary; rows survive independent processor instances."""

    def __init__(self):
        from threading import Lock
        self.rows = {}
        self.lock = Lock()
        self.fail_save = False

    def begin_order_submission(self, key, **row):
        with self.lock:
            if key in self.rows:
                return False
            self.rows[key] = {**row, 'status': 'submitting'}
            return True

    def get_order_submission(self, key):
        with self.lock:
            return self.rows.get(key)

    def record_order_submission(self, key, record):
        with self.lock:
            if self.fail_save:
                raise OSError('database unavailable after venue acceptance')
            self.rows[key].update(status='submitted', record=record)


def _journal_request():
    return OrderRequest(token_id='t1', side='BUY', size=10, price='0.5', idempotency_key='key-1')


def _journal_record():
    from trading.domain.models import OrderRecord
    from trading.domain.order_state import OrderStatus
    return OrderRecord(id='r1', exchange_order_id='x1', token_id='t1', side='BUY', size=10,
                       filled_size=10, avg_fill_price='0.5', status=OrderStatus.MATCHED, correlation_id='c1')


@pytest.mark.asyncio
async def test_concurrent_processors_do_not_send_the_same_order_twice():
    import asyncio
    from trading.submissions import SubmissionUncertain, submit_once

    store = _SubmissionStore()
    entered, release = asyncio.Event(), asyncio.Event()
    sends = []

    async def venue():
        sends.append('send')
        entered.set()
        await release.wait()
        return _journal_record()

    async def run():
        return await submit_once(store, user_id='u1', agent_id='a1', request=_journal_request(), submit=venue)

    first = asyncio.create_task(run())
    await entered.wait()
    try:
        with pytest.raises(SubmissionUncertain):
            await run()
    finally:
        release.set()
        result = await first
    replay = await run()
    assert (sends, result.exchange_order_id, replay.exchange_order_id) == (['send'], 'x1', 'x1')


@pytest.mark.asyncio
@pytest.mark.parametrize('lost_result', [True, False])
async def test_a_timeout_or_failed_journal_write_never_triggers_another_send(lost_result):
    from trading.submissions import SubmissionUncertain, submit_once

    store, sends = _SubmissionStore(), []
    store.fail_save = not lost_result

    async def venue():
        sends.append('send')
        if lost_result:
            raise TimeoutError('answer lost')
        return _journal_record()

    async def run():
        return await submit_once(store, user_id='u1', agent_id='a1', request=_journal_request(), submit=venue)

    with pytest.raises((TimeoutError, OSError)):
        await run()
    with pytest.raises(SubmissionUncertain):
        await run()
    assert (sends, store.rows['key-1']['status']) == (['send'], 'submitting')


@pytest.mark.asyncio
async def test_a_bookkeeping_retry_can_replay_after_the_agent_is_paused(monkeypatch):
    from types import SimpleNamespace
    from trading.service import TradingService
    from trading.submissions import submit_once

    store, sends = _SubmissionStore(), []

    async def venue():
        sends.append('send')
        return _journal_record()

    await submit_once(store, user_id='u1', agent_id='a1', request=_journal_request(), submit=venue)
    monkeypatch.setattr('fleet.route_store.get_route_store', lambda: store)
    service = TradingService(SimpleNamespace(user_id='u1'))
    result = await service.execute_order(SimpleNamespace(agent_id='a1', trading_paused=True),
                                         _journal_request(), stake_usd=5)
    assert (result.exchange_order_id, sends) == ('x1', ['send'])
    with pytest.raises(ValueError, match='different owner or request'):
        await service.execute_order(SimpleNamespace(agent_id='a1'),
                                     _journal_request().model_copy(update={'size': Decimal(11)}), stake_usd=5)


@pytest.mark.asyncio
async def test_a_rejected_sdk_cancel_is_not_reported_as_success(monkeypatch):
    from types import SimpleNamespace
    from polymarket.models.clob.cancel import CancelOrdersResponse
    from trading.gateways.live_gateway import LiveGateway

    monkeypatch.setenv('TRADING_ENV', 'live')

    async def cancel(order_id):
        return CancelOrdersResponse(canceled=(), not_canceled={order_id: 'not cancelled'})

    result = await LiveGateway(SimpleNamespace(cancel_order=cancel)).cancel_order('x1')
    assert (result.order_id, result.success) == ('x1', False)


@pytest.mark.asyncio
async def test_resting_order_prices_come_from_its_own_trade_legs():
    from types import SimpleNamespace
    from trading.clients.polymarket_adapter import UnifiedClientAdapter

    order = SimpleNamespace(size_matched=Decimal(10), associate_trades=('trade-1',), token_id='t1',
                             model_dump=lambda **kw: {'id': 'x1', 'size_matched': '10', 'price': '0.6'})
    trade = SimpleNamespace(id='trade-1', taker_order_id='someone-else', token_id='t1', status='CONFIRMED',
                             maker_orders=[SimpleNamespace(order_id='x1', token_id='t1',
                                                           matched_amount=Decimal(10), price=Decimal('0.55'))])

    async def get_order(**kwargs):
        return order

    async def first_page():
        return SimpleNamespace(items=[trade])

    adapter = UnifiedClientAdapter(None, SimpleNamespace(get_order=get_order,
                                   list_account_trades=lambda **kw: SimpleNamespace(first_page=first_page)))
    result = await adapter.get_order('x1')
    assert (result['average_price'], result['price']) == ('0.55', '0.6')
