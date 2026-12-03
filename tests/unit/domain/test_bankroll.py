"""What an agent can spend, derived from its positions."""
from __future__ import annotations

from types import SimpleNamespace

from orchestrator.agent.bankroll import Bankroll, from_positions, load_bankroll
from contracts.agent.scoring_policy import ScoringPolicy


def test_available_is_equity_minus_what_is_already_committed() -> None:
    b = Bankroll(starting_capital_usd=10_000.0, committed_usd=2_500.0)
    assert b.equity_usd == 10_000.0
    assert b.available_usd == 7_500.0


def test_realized_profit_never_raises_equity_but_losses_lower_it() -> None:
    won = Bankroll(starting_capital_usd=10_000.0, realized_pnl_usd=1_340.50)
    lost = Bankroll(starting_capital_usd=10_000.0, realized_pnl_usd=-800.0)
    assert won.equity_usd == 10_000.0
    assert won.available_usd == 10_000.0
    assert lost.equity_usd == 9_200.0


def test_available_floors_at_zero_rather_than_going_negative() -> None:
    b = Bankroll(starting_capital_usd=1_000.0, realized_pnl_usd=-900.0, committed_usd=500.0)
    assert b.equity_usd == 100.0
    assert b.available_usd == 0.0


def test_watchlist_rows_are_never_counted_as_committed_capital() -> None:
    rows = [
        {"status": "open", "stake_usd": 250.0},
        {"status": "watching", "stake_usd": 0.0},
        {"status": "watching", "stake_usd": 999.0},
    ]
    b = from_positions(10_000.0, rows)
    assert b.committed_usd == 250.0
    assert b.open_positions == 1


def test_spend_moves_cash_into_committed_without_touching_equity() -> None:
    b = Bankroll(starting_capital_usd=10_000.0).spend(600.0)
    assert b.committed_usd == 600.0
    assert b.equity_usd == 10_000.0
    assert b.available_usd == 9_400.0


def test_load_bankroll_combines_open_positions_with_banked_pnl() -> None:
    class Registry:
        def list_simulated_positions(self, **_):
            return [{"status": "open", "stake_usd": 300.0}]

        def realized_summary(self, **_):
            return {"realized_pnl_usd": 500.0, "closed_positions": 4}

    config = SimpleNamespace(agent_id="agent-1", scoring_policy=ScoringPolicy())
    b = load_bankroll(Registry(), config)
    assert b.equity_usd == 10_000.0
    assert b.committed_usd == 300.0
    assert b.available_usd == 9_700.0
    assert b.closed_positions == 4
