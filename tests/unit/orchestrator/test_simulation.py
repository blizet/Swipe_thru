"""Simulation entry/exit and P&L."""
from __future__ import annotations

import pytest

from agents.config import AgentConfig
from agents.store import AgentRegistry, JsonFileAgentStore
import agents.store as store_module
from contracts.markets import simulate_pnl
from contracts.runtime.position import SimulatedPosition
from trading.simulation import (
    build_position_from_decision,
    close_position,
    default_exit_plan,
    evaluate_exit,
)


def test_evaluate_exit_does_not_fire_on_an_open_market_regardless_of_exit_plan() -> None:
    position = SimulatedPosition(
        user_id="u",
        agent_id="a",
        condition_id="0x1",
        title="Senate vote?",
        entry_price=0.32,
        exit_plan=default_exit_plan(0.32),
    )
    should_exit, reason, _, exit_price = evaluate_exit(
        position,
        {"yes_price": [0.58, 0.42], "status": "open"},
        market_closed=False,
    )
    assert should_exit is False
    assert reason == ""
    assert exit_price is None


@pytest.mark.parametrize(
    ("outcome_prices", "expected"),
    [
        ([1.0, 0.0], 1.0),
        ([0.0, 1.0], 0.0),
    ],
)
def test_evaluate_exit_reads_an_exact_resolution(outcome_prices, expected) -> None:
    position = SimulatedPosition(
        user_id="u",
        agent_id="a",
        condition_id="0x1",
        entry_price=0.62,
        exit_plan=[],
    )
    should_exit, reason, _, exit_price = evaluate_exit(
        position,
        {"outcomes": ["Yes", "No"], "outcomePrices": outcome_prices, "status": "resolved"},
        market_closed=True,
    )
    assert should_exit is True
    assert reason == "market_closed"
    assert exit_price == pytest.approx(expected)


def test_evaluate_exit_refuses_to_close_an_unreadable_resolution() -> None:
    position = SimulatedPosition(
        user_id="u",
        agent_id="a",
        condition_id="0x1",
        entry_price=0.62,
        exit_plan=[],
    )
    should_exit, _, _, exit_price = evaluate_exit(
        position,
        {"outcomes": ["Yes", "No"], "outcomePrices": [0.0, 0.0], "status": "resolved"},
        market_closed=True,
    )
    assert should_exit is False
    assert exit_price is None


def test_simulate_pnl_yes_side() -> None:
    pnl_usd, pnl_pct = simulate_pnl(
        side="yes", entry_price=0.40, exit_price=0.55, stake_usd=100
    )
    assert pnl_usd == pytest.approx(37.5)
    assert pnl_pct == pytest.approx(37.5)


def test_close_position_records_pnl() -> None:
    position = SimulatedPosition(
        user_id="u",
        agent_id="a",
        condition_id="0x1",
        entry_price=0.50,
        stake_usd=100,
    )
    close_position(
        position,
        exit_price=0.65,
        exit_reason="take_profit",
        exit_criteria_met=[{"type": "take_profit", "summary": "hit target"}],
    )
    assert position.status == "closed"
    assert position.realized_pnl_usd == pytest.approx(30.0)
    assert position.realized_pnl_pct == pytest.approx(30.0)


def test_registry_persists_simulated_position(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(store_module, "_store", JsonFileAgentStore(tmp_path))
    registry = AgentRegistry("sb-sim-user")
    config = registry.create(
        AgentConfig(user_id="sb-sim-user", name="Oxion")
    )
    position = build_position_from_decision(
        config,
        {"conditionId": "0xabc", "question": "BTC above 100k?"},
        {
            "should_enter": True,
            "side": "yes",
            "entry_thesis": "BTC narrative strengthening",
            "entry_conditions": [
                {"type": "news", "source": "OpenNews", "summary": "ETF inflows"}
            ],
            "exit_plan": default_exit_plan(0.42),
        },
        source_goal="find BTC markets",
        entry_price=0.42,
    )
    registry.open_simulated_position(position)
    loaded = registry.list_simulated_positions(agent_id=config.agent_id, status="open")
    assert len(loaded) == 1
    assert loaded[0].entry_thesis.startswith("BTC narrative")
