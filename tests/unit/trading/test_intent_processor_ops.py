"""A live intent runs each operation on its own.

One entry the venue refuses (no price limit, an untradable market, slippage)
must not take the wake's other entries and exits down with it. Account-wide
refusals and retryable failures still stop the whole intent, and when every
operation is refused the intent is rejected as before.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from contracts.runtime.orders import OrderIntentV1
from trading import intent_processor
from trading.intent_processor import ExecutionIntentRejected


def _intent(*ops: dict) -> OrderIntentV1:
    return OrderIntentV1(
        intent_id="intent-1",
        user_id="user-1",
        agent_id="agent-1",
        trading_mode="live",
        operations=[{"operation_id": "reconcile-1", "kind": "reconcile"}, *ops],
    )


def _enter(op_id: str, *, limit: float | None = 0.6) -> dict:
    op = {"operation_id": op_id, "kind": "enter", "condition_id": op_id, "side": "YES", "stake_usd": 20.0}
    if limit is not None:
        op["max_entry_price"] = limit
    return op


@pytest.fixture
def ran(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []
    config = SimpleNamespace(user_id="user-1", agent_id="agent-1", trading_mode="live")
    monkeypatch.setattr("agents.store.AgentRegistry", lambda user_id: SimpleNamespace(get=lambda _a: config))
    monkeypatch.setattr("agents.lifecycle.push_current_open_positions", lambda *a, **k: calls.append("push"))

    async def reconcile(_registry, _config):
        calls.append("reconcile")
        return {}

    async def enter(_registry, _config, operation, *, intent_id, **_kw):
        if operation.get("max_entry_price") is None:
            raise ExecutionIntentRejected("live entry needs max_entry_price")
        if operation["condition_id"] == "boom":
            raise RuntimeError("venue timeout")
        calls.append(f"enter:{operation['operation_id']}")

    async def exit_(_registry, _config, operation):
        calls.append(f"exit:{operation['operation_id']}")

    monkeypatch.setattr("agents.wallet_reconcile.reconcile_live_agent", reconcile)
    monkeypatch.setattr(intent_processor, "_enter", enter)
    monkeypatch.setattr(intent_processor, "_exit", exit_)
    return calls


def test_one_refused_entry_does_not_stop_the_others(ran: list[str]) -> None:
    intent = _intent(
        _enter("enter-bad", limit=None),
        _enter("enter-good"),
        {"operation_id": "exit-1", "kind": "exit", "position_id": "p-1"},
    )
    rejected = asyncio.run(intent_processor._process_intent(intent))
    assert ran == ["reconcile", "enter:enter-good", "exit:exit-1", "push"]
    assert [(r["operation_id"], r["kind"]) for r in rejected] == [("enter-bad", "enter")]
    assert "max_entry_price" in rejected[0]["error"]


def test_when_every_operation_is_refused_the_intent_is_rejected() -> None:
    intent = OrderIntentV1(
        intent_id="intent-2",
        user_id="user-1",
        agent_id="agent-1",
        trading_mode="live",
        operations=[_enter("enter-bad", limit=None)],
    )
    with pytest.MonkeyPatch.context() as mp:
        config = SimpleNamespace(user_id="user-1", agent_id="agent-1", trading_mode="live")
        mp.setattr("agents.store.AgentRegistry", lambda user_id: SimpleNamespace(get=lambda _a: config))

        async def enter(*_a, **_k):
            raise ExecutionIntentRejected("live entry needs max_entry_price")

        mp.setattr(intent_processor, "_enter", enter)
        with pytest.raises(ExecutionIntentRejected, match="enter-bad"):
            asyncio.run(intent_processor._process_intent(intent))


def test_a_retryable_failure_still_retries_the_whole_intent(ran: list[str]) -> None:
    intent = _intent(_enter("boom"), _enter("enter-good"))
    with pytest.raises(RuntimeError, match="venue timeout"):
        asyncio.run(intent_processor._process_intent(intent))
    assert "enter:enter-good" not in ran


def test_an_agent_that_is_not_live_rejects_the_intent_outright(monkeypatch: pytest.MonkeyPatch) -> None:
    config = SimpleNamespace(user_id="user-1", agent_id="agent-1", trading_mode="paper")
    monkeypatch.setattr("agents.store.AgentRegistry", lambda user_id: SimpleNamespace(get=lambda _a: config))
    with pytest.raises(ExecutionIntentRejected, match="not in live mode"):
        asyncio.run(intent_processor._process_intent(_intent(_enter("enter-good"))))


def test_a_partial_rejection_completes_the_intent_and_names_what_was_refused(
    monkeypatch: pytest.MonkeyPatch, ran: list[str]
) -> None:
    marks: list[tuple] = []
    intent = _intent(_enter("enter-bad", limit=None), _enter("enter-good"))
    store = SimpleNamespace(
        list_pending_execution_intents=lambda limit: [{"intent_id": "intent-1"}],
        claim_execution_intent=lambda intent_id: {"intent_id": intent_id, "intent": intent.to_dict()},
        mark_execution_intent_complete=lambda intent_id, error="": marks.append(("complete", error)),
        mark_execution_intent_rejected=lambda intent_id, error: marks.append(("rejected", error)),
        mark_execution_intent_attempt=lambda *a, **k: marks.append(("attempt",)),
    )
    monkeypatch.setattr("fleet.route_store.get_route_store", lambda require=False: store)
    asyncio.run(intent_processor.process_pending_execution_intents())
    [(status, error)] = marks
    assert status == "complete"
    assert "enter-bad" in error and "enter-good" not in error
    assert "enter:enter-good" in ran


# ---------------------------------------------------------------------------
# One list of what is refused for good, and at what scope
# ---------------------------------------------------------------------------


def test_every_per_operation_refusal_is_also_an_intent_refusal() -> None:
    """The two lists were written out twice, so a refusal added to one and not
    the other either rejected a whole intent or escaped being isolated."""
    assert set(intent_processor._operation_rejections()) <= set(intent_processor._intent_rejections())


def test_account_wide_refusals_reject_the_whole_intent_not_one_operation() -> None:
    from trading.config import ConfigError
    from trading.domain.models import KillSwitchActiveError
    from trading.execution_errors import TradingBlocked, WalletUnavailableError

    per_operation = set(intent_processor._operation_rejections())
    for account_wide in (TradingBlocked, WalletUnavailableError, ConfigError, KillSwitchActiveError):
        assert account_wide not in per_operation, f"{account_wide.__name__} is about the account, not one operation"
        assert account_wide in set(intent_processor._intent_rejections())


def test_an_entry_over_its_cap_does_not_strand_the_exit_behind_it(ran: list[str], monkeypatch) -> None:
    """One operation's own refusal raised the account-wide error, so the loop
    aborted, the intent was rejected for good and the exit was never sent."""
    from trading.execution_errors import OperationBlocked, TradingBlocked, error_code_for

    async def enter(_registry, _config, _operation, *, intent_id, **_kw):
        raise OperationBlocked("stake $90.00 exceeds cap $50.00")

    monkeypatch.setattr(intent_processor, "_enter", enter)
    rejected = asyncio.run(
        intent_processor._process_intent(
            _intent(_enter("enter-a"), {"operation_id": "exit-b", "kind": "exit", "position_id": "p-1"})
        )
    )
    assert [r["operation_id"] for r in rejected] == ["enter-a"]
    assert "exit:exit-b" in ran
    # Still a TradingBlocked to every caller and on the wire.
    assert issubclass(OperationBlocked, TradingBlocked)
    assert error_code_for(OperationBlocked("x")) == "trading_blocked"


def test_a_configuration_error_stops_the_intent_instead_of_skipping_an_operation(ran: list[str], monkeypatch) -> None:
    """The next operation would meet the same misconfiguration; the intent is
    rejected as a whole (and is not retried), as before per-operation handling."""
    from trading.config import ConfigError

    async def enter(_registry, _config, operation, *, intent_id, **_kw):
        raise ConfigError("no venue configured")

    monkeypatch.setattr(intent_processor, "_enter", enter)
    with pytest.raises(ConfigError):
        asyncio.run(intent_processor._process_intent(_intent(_enter("enter-a"), _enter("enter-b"))))
    assert "enter:enter-b" not in ran


def test_the_drain_loop_rejects_an_intent_for_an_account_wide_error(monkeypatch: pytest.MonkeyPatch) -> None:
    from trading.execution_errors import TradingBlocked

    marks: list[tuple] = []

    async def process(_intent, **_kw):
        raise TradingBlocked("kill switch")

    intent = _intent(_enter("enter-a"))
    store = SimpleNamespace(
        list_pending_execution_intents=lambda limit: [{"intent_id": "intent-1"}],
        claim_execution_intent=lambda intent_id: {"intent_id": intent_id, "intent": intent.to_dict()},
        mark_execution_intent_complete=lambda intent_id, error="": marks.append(("complete",)),
        mark_execution_intent_rejected=lambda intent_id, error: marks.append(("rejected", error)),
        mark_execution_intent_attempt=lambda *a, **k: marks.append(("attempt",)),
    )
    monkeypatch.setattr("fleet.route_store.get_route_store", lambda require=False: store)
    monkeypatch.setattr(intent_processor, "_process_intent", process)
    asyncio.run(intent_processor.process_pending_execution_intents())
    assert [m[0] for m in marks] == ["rejected"]
