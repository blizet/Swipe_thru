"""Offline live opening: real worker, queue, signing code and CP commit; fake I/O."""

import asyncio
import subprocess
import sys
from decimal import Decimal
from pathlib import Path

import pytest

from contracts.runtime.position import SimulatedPosition
from contracts.runtime.run import RunPayload
from persistence.ledger import JsonFileLedger
from tests.integration.order_flow.harness import CONDITION_ID, FakeSecureAdapter
from tests.integration.order_flow.test_signed_order_flow import (
    make_plane as _make_plane_fixture,
)
from tests.integration.orchestrator_agent.harness import (
    config_snapshot,
    drive_wake,
    envelope,
    reset_worker,
)
from tests.unit.orchestrator.conftest import (
    PLAN_FIND,
    ScriptedLLM,
    decision_enter,
    entry,
    market,
    tool_stub,
)

make_plane = _make_plane_fixture


def test_control_plane_commit_imports_with_only_production_pythonpath():
    root = Path(__file__).resolve().parents[3]
    roots = [
        str(root / path)
        for path in (
            "app",
            "packages/contracts/src",
            "packages/formatting/src",
            "packages/vendors/src",
            "services/unified-mcp/src",
        )
    ]
    script = f"""
import sys, socket
import dotenv
dotenv.load_dotenv = lambda *a, **kw: False
def block_network(*a, **kw):
    raise AssertionError('The import dry run must never reach the network')
socket.socket.connect = block_network
socket.socket.connect_ex = block_network
socket.create_connection = block_network
sys.path[:0] = {roots!r}
import server
import formatting
from api.routers.internal_trading import _commit_live_entry
assert callable(_commit_live_entry)
assert formatting.__file__.replace('\\\\', '/').endswith('packages/formatting/src/formatting/__init__.py')
"""
    result = subprocess.run(
        [sys.executable, "-I", "-c", script], capture_output=True, text=True, timeout=45
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("slippage", [0, 250])
@pytest.mark.parametrize("commit_crashes_once", [False, True])
def test_worker_entry_reaches_real_commit_and_outcome_without_external_io(
    monkeypatch,
    tmp_path,
    request,
    make_plane,
    slippage,
    commit_crashes_once,
):
    from api.routers import internal_trading
    from trading.clients.polymarket_adapter import UnifiedClientAdapter
    from trading.intent_processor import (
        enqueue_execution_intent,
        process_pending_execution_intents,
    )

    reset_worker()
    request.addfinalizer(reset_worker)
    real_commit = internal_trading._commit_live_entry
    plane = make_plane(
        ask="0.50", bid="0.49", fee_rate="0.04", question="Offline test market?"
    )
    monkeypatch.setenv("TRADING_MAX_SLIPPAGE_BPS", str(slippage))
    # Match the actual SDK shape: fees only on trading, never the market root.
    sdk_market = plane.clob.market
    sdk_market.trading.fees_enabled = sdk_market.fees_enabled
    sdk_market.trading.fee_schedule = sdk_market.fee_schedule
    del sdk_market.fees_enabled, sdk_market.fee_schedule

    class MatchedFakeAdapter(FakeSecureAdapter):
        async def place_limit_order(self, **kwargs):
            result = await super().place_limit_order(**kwargs)
            if kwargs["side"] == "BUY":
                result.update(
                    status="matched",
                    filled_size=str(kwargs["size"]),
                    avg_fill_price="0.50",
                )
            else:
                result["orderID"] = "0x" + "cd" * 32
            return result

    async def secure(*, signer, **kwargs):
        return MatchedFakeAdapter(signer, plane.posts)

    monkeypatch.setattr(UnifiedClientAdapter, "create_secure", staticmethod(secure))
    positions = {}

    def patch_position(patch):
        position = SimulatedPosition.from_dict(patch)
        positions[position.position_id] = position

    monkeypatch.setattr(
        plane.registry,
        "list_simulated_positions",
        lambda **kwargs: list(positions.values()),
    )
    monkeypatch.setattr(
        plane.registry, "apply_position_patch", patch_position, raising=False
    )
    monkeypatch.setattr(
        "agents.lifecycle.push_current_open_positions", lambda *a, **kw: True
    )
    monkeypatch.setattr(
        "notifications.telegram_delivery.schedule_payload_notifications",
        lambda **kw: None,
    )
    monkeypatch.setattr(
        "notifications.telegram_delivery.schedule_execution_rejection",
        lambda *a, **kw: None,
    )

    commits = []

    async def commit(**kwargs):
        commits.append(kwargs)
        if commit_crashes_once and len(commits) == 1:
            raise ModuleNotFoundError(
                "offline simulated post-fill formatting import failure"
            )
        await real_commit(**kwargs)

    monkeypatch.setattr(internal_trading, "_commit_live_entry", commit)
    quoted = market(CONDITION_ID, price=0.50, question="Offline test market?")
    quoted.update(fee_rate=0.04, fee_exponent=1)
    proposal = entry(
        CONDITION_ID,
        p=0.9,
        m=0.50,
        confidence=1,
        stake=2.60,
        exit_conditions=[
            {"type": "take_profit", "threshold": 0.8},
            {"type": "stop_loss", "threshold": 0.1},
        ],
    )
    proposal["max_entry_price"] = 0.52
    wake = drive_wake(
        monkeypatch,
        envelope(config=config_snapshot(trading_mode="live")),
        llm=ScriptedLLM(
            load_context=[PLAN_FIND],
            reasoning=["dry run"],
            decision=[decision_enter(proposal)],
        ),
        tools=tool_stub({"find_markets": {"markets": [quoted]}}),
    )
    intent = wake.run["execution_intent"]
    assert [op["kind"] for op in intent["operations"]] == ["reconcile", "enter"]
    operation = intent["operations"][1]
    assert operation["stake_usd"] >= 2.60
    assert operation["min_order_size"] == 5 and operation["fee_rate"] == 0.04
    # Exercise fallback metadata for the hand-built-intent variant too.
    if not commit_crashes_once:
        operation.pop("question", None)
        operation.pop("slug", None)

    ledger = JsonFileLedger(tmp_path / "ledger")
    ledger.persist_run_payload(RunPayload.from_dict(wake.run))
    monkeypatch.setattr("persistence.get_ledger", lambda: ledger)
    enqueue_execution_intent(intent)
    asyncio.run(process_pending_execution_intents())
    if commit_crashes_once:
        assert plane.row["status"] == "pending"
        assert len(plane.posts) == 1 and not positions
        asyncio.run(process_pending_execution_intents())

    assert plane.row["status"] == "completed" and not plane.row["last_error"]
    assert len(positions) == 1
    position = next(iter(positions.values()))
    assert position.title == "Offline test market?" and position.slug == "slug-0x1"
    assert position.live_order_status == "matched" and position.shares >= 5
    assert position.entry_price == 0.50
    assert position.target_sell_order_id == "0x" + "cd" * 32
    assert [post.payload["order"]["side"] for post in plane.posts] == ["BUY", "SELL"]
    # The resting sell is at the entry's estimate (0.9), not the 0.8 it wrote.
    assert Decimal(plane.posts[1].payload["order"]["takerAmount"]) / Decimal(
        plane.posts[1].payload["order"]["makerAmount"]
    ) == Decimal(".9")
    if slippage == 0:
        assert operation["stake_usd"] == 2.60 and position.shares == 5.09
    run = ledger.get_run_by_id(
        intent["user_id"], intent["agent_id"], intent["context"]["run_id"]
    )
    assert run.execution_outcome["status"] == "processed"
    assert not run.execution_outcome["error"]
    # Delivering the same intent again must never buy or rest a target twice.
    enqueue_execution_intent(intent)
    asyncio.run(process_pending_execution_intents())
    assert len(plane.posts) == 2 and len(positions) == 1
