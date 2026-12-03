"""Sharing one wallet between all of a user's agents.

The numbers here are money, so every assertion is a literal. The invariants
exist because a per-agent cap is not enough once the wallet is shared: each
agent can sit inside its own allowance while the group overdraws the account,
and Polymarket sizes orders against the whole wallet with no idea the pool is
shared.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace

import pytest

from trading import allocation
from trading.allocation import (
    HOLDING_ORDER_STATUSES,
    RESTING_ORDER_STATUSES,
    read_exposure,
    AllocationError,
    allocation_of,
    assert_allocation_fits_balance,
    assert_condition_unclaimed,
    assert_new_allocation_fits_balance,
    assert_stake_fits_pool,
    clear_reservations,
    committed_usd,
    deployed_usd,
    in_flight_usd,
    live_allocation,
    release,
    reserve,
)

USER = "sb-user-1"


@dataclass
class _Policy:
    starting_capital_usd: float = 0.0


@dataclass
class _Position:
    condition_id: str = ""
    stake_usd: float = 0.0
    live_order_status: str = ""
    agent_id: str = ""
    #: The client order id the hold was taken under. Same value the store
    #: persists (``agent_positions.idempotency_key``), which is what lets the
    #: gate tell one order's row from another order's hold.
    idempotency_key: str = ""


@dataclass
class _Agent:
    agent_id: str
    trading_mode: str = "live"
    trading_paused: bool = False
    name: str = "Atlas"
    scoring_policy: _Policy = field(default_factory=_Policy)


class _Registry:
    user_id = USER

    def __init__(self, agents=(), positions=None) -> None:
        self._agents = list(agents)
        self._positions = dict(positions or {})

    def list_agents(self):
        return list(self._agents)

    def list_simulated_positions(self, *, agent_id="", status=""):
        """Mirrors the agent stores' ``load_simulated_positions``.

        An empty ``agent_id`` means every agent, which is the shape
        ``read_exposure`` relies on to answer both shared-wallet gates in one
        query instead of one per agent per gate.
        """
        del status
        if agent_id:
            return [
                _replace_agent(row, agent_id)
                for row in self._positions.get(agent_id, [])
            ]
        return [
            _replace_agent(row, owner)
            for owner, rows in self._positions.items()
            for row in rows
        ]


def _replace_agent(row: _Position, agent_id: str) -> _Position:
    """The store stamps ``agent_id`` on every row; the fixtures key by it."""
    return replace(row, agent_id=agent_id)


@pytest.fixture(autouse=True)
def _no_leaked_reservations():
    clear_reservations()
    yield
    clear_reservations()


def _agent(agent_id: str, capital: float, **kw) -> _Agent:
    return _Agent(agent_id=agent_id, scoring_policy=_Policy(capital), **kw)


class TestLiveAllocation:
    def test_only_live_unpaused_agents_count(self) -> None:
        registry = _Registry(
            [
                _agent("a", 100.0),
                _agent("b", 250.0),
                _agent("c", 999.0, trading_mode="paper"),
                _agent("d", 500.0, trading_paused=True),
            ]
        )
        assert live_allocation(registry) == (350.0, 2)

    def test_excluding_drops_one_agent(self) -> None:
        registry = _Registry([_agent("a", 100.0), _agent("b", 250.0)])
        assert live_allocation(registry, excluding="a") == (250.0, 1)

    def test_allocation_of_a_policyless_agent_is_zero(self) -> None:
        assert allocation_of(_Agent(agent_id="a", scoring_policy=None)) == 0.0


class TestCommittedUsd:
    def test_only_resting_orders_are_committed(self) -> None:
        # `matched` collateral has already left the wallet, so the balance
        # reflects it — counting it again would double-charge the owner.
        assert RESTING_ORDER_STATUSES == frozenset(
            {"submitting", "pending", "partial"}
        )
        registry = _Registry(
            [_agent("a", 1000.0)],
            {
                "a": [
                    _Position(stake_usd=10.0, live_order_status="pending"),
                    _Position(stake_usd=20.0, live_order_status="partial"),
                    _Position(stake_usd=40.0, live_order_status="matched"),
                    _Position(stake_usd=80.0, live_order_status="closed"),
                ]
            },
        )
        assert committed_usd(registry) == 30.0

    def test_a_paper_agents_orders_are_not_committed(self) -> None:
        registry = _Registry(
            [_agent("a", 100.0, trading_mode="paper")],
            {"a": [_Position(stake_usd=50.0, live_order_status="pending")]},
        )
        assert committed_usd(registry) == 0.0


class TestDeployedUsd:
    def test_filled_shares_are_not_dropped_from_what_the_owner_holds(self) -> None:
        # The sidebar showed only the wallet's pUSD, so money that had become
        # shares vanished from the owner's total. Only rows whose pUSD has
        # left the wallet count: a resting order's cash is still in the
        # balance, and a closing row's proceeds are back in it.
        assert HOLDING_ORDER_STATUSES == frozenset(
            {"matched", "partial", "pending_settlement", "stopping"}
        )
        registry = _Registry(
            [_agent("a", 1000.0), _agent("b", 1000.0, trading_paused=True)],
            {
                "a": [
                    _Position(stake_usd=40.0, live_order_status="matched"),
                    _Position(stake_usd=20.0, live_order_status="partial"),
                    _Position(stake_usd=4.0, live_order_status="stopping"),
                    _Position(stake_usd=10.0, live_order_status="pending"),
                    _Position(stake_usd=80.0, live_order_status="closing"),
                    _Position(stake_usd=160.0, live_order_status=""),
                ],
                "b": [_Position(stake_usd=8.0, live_order_status="pending_settlement")],
            },
        )
        assert deployed_usd(registry) == 72.0


class TestInFlightHolds:
    def test_a_hold_is_counted_then_released(self) -> None:
        reserve(USER, "order-1", 25.0)
        assert in_flight_usd(USER) == 25.0
        release(USER, "order-1")
        assert in_flight_usd(USER) == 0.0

    def test_resubmitting_the_same_order_replaces_its_hold(self) -> None:
        # Keyed by client order id, so a retry must not double-count.
        reserve(USER, "order-1", 25.0)
        reserve(USER, "order-1", 25.0)
        assert in_flight_usd(USER) == 25.0

    def test_releasing_twice_is_harmless(self) -> None:
        # Several paths release the same hold: the error branch, the terminal
        # status branch, and a later cancel.
        reserve(USER, "order-1", 5.0)
        release(USER, "order-1")
        release(USER, "order-1")
        assert in_flight_usd(USER) == 0.0

    def test_an_orphaned_hold_expires(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # The wrong behavior: a wake that died between reserving and recording
        # the position left a hold no code path could ever release, so the pool
        # shrank until the process restarted.
        monkeypatch.setenv("TRADING_HOLD_TTL_S", "60")
        now = {"t": 1000.0}
        monkeypatch.setattr(allocation.time, "monotonic", lambda: now["t"])
        reserve(USER, "order-1", 25.0)
        assert in_flight_usd(USER) == 25.0
        now["t"] += 61.0
        assert in_flight_usd(USER) == 0.0

    def test_a_hold_needs_a_key(self) -> None:
        with pytest.raises(AllocationError):
            reserve(USER, "", 5.0)


class TestSolvency:
    def test_allocations_within_the_balance_pass(self) -> None:
        registry = _Registry([_agent("a", 300.0), _agent("b", 200.0)])
        assert (
            assert_allocation_fits_balance(
                registry, _agent("b", 200.0), balance_usd=500.0
            )
            is None
        )

    def test_allocations_over_the_balance_are_refused_with_the_numbers(self) -> None:
        registry = _Registry([_agent("a", 400.0), _agent("b", 300.0)])
        with pytest.raises(AllocationError) as excinfo:
            assert_allocation_fits_balance(
                registry, _agent("b", 300.0), balance_usd=600.0
            )
        message = str(excinfo.value)
        assert "$300.00" in message and "$700.00" in message and "$600.00" in message

    def test_raising_one_agents_allocation_replaces_it_rather_than_adding(self) -> None:
        # The candidate is already live at 200; asking for 400 must be judged as
        # 300 + 400, not 300 + 200 + 400.
        registry = _Registry([_agent("a", 300.0), _agent("b", 200.0)])
        with pytest.raises(AllocationError, match=r"\$700\.00"):
            assert_allocation_fits_balance(
                registry, _agent("b", 400.0), balance_usd=650.0
            )


class TestNewAllocationSolvency:
    def test_a_new_allocation_inside_the_free_money_passes(self) -> None:
        # Wallet holds 10, one live agent is allocated 8 → 2 is free, so a new
        # agent asking for 2 fits.
        registry = _Registry([_agent("a", 8.0)])
        assert (
            assert_new_allocation_fits_balance(
                registry, requested_usd=2.0, balance_usd=10.0
            )
            is None
        )

    def test_a_new_allocation_over_the_free_money_is_refused_with_the_numbers(
        self,
    ) -> None:
        # The same wallet: 8 is held, only 2 is free — asking for 4 must be
        # refused as 8 + 4 = 12 against the 10.00 balance.
        registry = _Registry([_agent("a", 8.0)])
        with pytest.raises(AllocationError) as excinfo:
            assert_new_allocation_fits_balance(
                registry, requested_usd=4.0, balance_usd=10.0
            )
        message = str(excinfo.value)
        assert "$4.00" in message and "$12.00" in message and "$10.00" in message

    def test_paused_live_agents_free_up_their_share(self) -> None:
        # A paused live agent is not a standing claim, so its capital counts
        # as free money for a new live allocation.
        registry = _Registry([_agent("a", 8.0, trading_paused=True)])
        assert (
            assert_new_allocation_fits_balance(
                registry, requested_usd=10.0, balance_usd=10.0
            )
            is None
        )


class TestStakeAgainstTheSharedPool:
    def test_a_stake_that_fits_passes(self) -> None:
        registry = _Registry([_agent("a", 100.0)])
        assert (
            assert_stake_fits_pool(registry, stake_usd=50.0, balance_usd=100.0) is None
        )

    def test_another_agents_resting_order_blocks_the_stake(self) -> None:
        # Neither agent exceeds its own allowance; together they overdraw the
        # wallet, and Polymarket would be the one to say so.
        registry = _Registry(
            [_agent("a", 100.0), _agent("b", 100.0)],
            {"a": [_Position(stake_usd=80.0, live_order_status="pending")]},
        )
        with pytest.raises(AllocationError, match="holding the difference"):
            assert_stake_fits_pool(registry, stake_usd=50.0, balance_usd=100.0)

    def test_an_empty_balance_read_is_reported_as_a_read_not_as_another_agents_hold(self) -> None:
        # Nothing is committed anywhere, so blaming another agent's order was
        # wrong and sent people looking for an order that did not exist.
        registry = _Registry([_agent("a", 100.0)])
        with pytest.raises(AllocationError, match=r"the wallet\'s balance reads \$0\.00, less than the \$5\.00 this order needs"):
            assert_stake_fits_pool(registry, stake_usd=5.0, balance_usd=0.0)

    def test_an_in_flight_hold_blocks_the_stake(self) -> None:
        # Covers the window between the gate and the position row being written.
        registry = _Registry([_agent("a", 100.0)])
        reserve(USER, "order-1", 80.0)
        with pytest.raises(AllocationError):
            assert_stake_fits_pool(registry, stake_usd=50.0, balance_usd=100.0)

    def test_a_resting_rows_own_hold_is_not_counted_twice(self) -> None:
        # The wrong behavior: an order that rests keeps its in-flight hold and
        # also gets a position row, so its notional was counted in both ledgers
        # for the life of the process — a $400 order made $800 unavailable and
        # refused a $500 order that fit.
        registry = _Registry(
            [_agent("a", 1000.0)],
            {
                "a": [
                    _Position(
                        stake_usd=400.0,
                        live_order_status="pending",
                        idempotency_key="buy_1",
                    )
                ]
            },
        )
        reserve(USER, "buy_1", 400.0)
        assert (
            assert_stake_fits_pool(registry, stake_usd=500.0, balance_usd=1000.0)
            is None
        )

    def test_a_hold_for_a_different_order_still_counts(self) -> None:
        # De-duplication keys on identity, not on "some row is resting": a
        # second, unrecorded order is real exposure.
        registry = _Registry(
            [_agent("a", 1000.0)],
            {
                "a": [
                    _Position(
                        stake_usd=400.0,
                        live_order_status="pending",
                        idempotency_key="buy_1",
                    )
                ]
            },
        )
        reserve(USER, "buy_2", 400.0)
        with pytest.raises(AllocationError, match="holding the difference"):
            assert_stake_fits_pool(registry, stake_usd=500.0, balance_usd=1000.0)


class TestOneLiveAgentPerCondition:
    def test_a_condition_another_live_agent_holds_is_refused(self) -> None:
        # Reconciliation reads positions per wallet, so two agents in one
        # condition are indistinguishable and neither can be settled.
        registry = _Registry(
            [_agent("a", 100.0, name="Atlas"), _agent("b", 100.0)],
            {"a": [_Position(condition_id="0xCOND")]},
        )
        with pytest.raises(AllocationError, match="Atlas"):
            assert_condition_unclaimed(registry, agent_id="b", condition_id="0xcond")

    def test_an_agents_own_condition_does_not_block_it(self) -> None:
        registry = _Registry(
            [_agent("a", 100.0)], {"a": [_Position(condition_id="0xcond")]}
        )
        assert (
            assert_condition_unclaimed(registry, agent_id="a", condition_id="0xcond")
            is None
        )

    def test_a_paper_agents_position_does_not_block_a_live_one(self) -> None:
        registry = _Registry(
            [_agent("a", 100.0, trading_mode="paper"), _agent("b", 100.0)],
            {"a": [_Position(condition_id="0xcond")]},
        )
        assert (
            assert_condition_unclaimed(registry, agent_id="b", condition_id="0xcond")
            is None
        )

    def test_an_empty_condition_id_is_not_a_claim(self) -> None:
        assert assert_condition_unclaimed(_Registry(), agent_id="b", condition_id="") is None


class TestExposureIsOneQuery:
    """Why the snapshot exists at all.

    Both shared-wallet gates used to walk the owner's agents and fetch
    positions per agent — one round trip each, per gate, all of them blocking
    the event loop mid-order. Six live agents meant twelve reads before a
    single byte of the order went out.
    """

    def _counting_registry(self, agents, positions):
        class _Counting(_Registry):
            def __init__(self) -> None:
                super().__init__(agents, positions)
                self.position_queries: list[str] = []

            def list_simulated_positions(self, *, agent_id="", status=""):
                self.position_queries.append(agent_id)
                return super().list_simulated_positions(
                    agent_id=agent_id, status=status
                )

        return _Counting()

    def test_a_whole_fleet_costs_one_position_query(self) -> None:
        registry = self._counting_registry(
            [_agent(f"a{n}", 100.0) for n in range(6)],
            {f"a{n}": [_Position(stake_usd=1.0, live_order_status="pending")] for n in range(6)},
        )
        exposure = read_exposure(registry)
        assert registry.position_queries == [""]
        assert exposure.committed_usd == 6.0

    def test_both_gates_share_one_snapshot(self) -> None:
        registry = self._counting_registry(
            [_agent("a", 500.0), _agent("b", 500.0)],
            {
                "a": [_Position(condition_id="0xaaa", stake_usd=10.0, live_order_status="pending")],
                "b": [_Position(condition_id="0xbbb", stake_usd=20.0, live_order_status="partial")],
            },
        )
        exposure = read_exposure(registry)
        assert_stake_fits_pool(
            registry, stake_usd=5.0, balance_usd=100.0, exposure=exposure
        )
        assert_condition_unclaimed(
            registry, agent_id="a", condition_id="0xccc", exposure=exposure
        )
        assert registry.position_queries == [""]

    def test_a_paper_agents_open_position_is_not_exposure(self) -> None:
        # Paper positions are not money. Counting them would refuse live orders
        # against capital that was never committed.
        registry = self._counting_registry(
            [_agent("live", 500.0), _agent("paper", 500.0, trading_mode="paper")],
            {
                "live": [_Position(stake_usd=10.0, live_order_status="pending")],
                "paper": [_Position(stake_usd=900.0, live_order_status="pending")],
            },
        )
        assert read_exposure(registry).committed_usd == 10.0

    def test_no_live_agents_reads_no_positions_at_all(self) -> None:
        registry = self._counting_registry(
            [_agent("a", 100.0, trading_mode="paper")],
            {"a": [_Position(stake_usd=10.0, live_order_status="pending")]},
        )
        assert read_exposure(registry) == read_exposure(registry)
        assert registry.position_queries == []

    def test_the_first_live_holder_of_a_condition_owns_the_claim(self) -> None:
        registry = self._counting_registry(
            [_agent("a", 500.0), _agent("b", 500.0)],
            {
                "a": [_Position(condition_id="0xDUP", stake_usd=1.0)],
                "b": [_Position(condition_id="0xdup", stake_usd=1.0)],
            },
        )
        assert read_exposure(registry).claims["0xdup"] in {"a", "b"}


class TestInFlightConditionClaim:
    """The gap between submitting an order and recording its row.

    Per-user sandboxes closed this with a process-local commit lock: two wakes
    for one agent ran in one process, and the second waited. On a shared pool
    those two wakes can be on different machines, so the only thing both pass
    through is this reservation ledger — read and written under
    ``reservation_lock`` with no await between.
    """

    def test_a_second_wake_cannot_enter_a_market_the_first_is_already_buying(
        self,
    ) -> None:
        from trading.allocation import assert_condition_not_in_flight

        reserve(USER, "order-1", 25.0, condition_id="0xCOND", agent_id="agent-a")

        with pytest.raises(AllocationError) as exc:
            assert_condition_not_in_flight(
                USER, agent_id="agent-a", condition_id="0xCOND"
            )
        assert "this agent" in str(exc.value)

    def test_another_agent_is_blocked_before_its_row_exists_too(self) -> None:
        """``assert_condition_unclaimed`` reads recorded positions, so on its
        own it lets a second agent in during the whole submission window."""
        from trading.allocation import assert_condition_not_in_flight

        reserve(USER, "order-1", 25.0, condition_id="0xCOND", agent_id="agent-a")

        with pytest.raises(AllocationError) as exc:
            assert_condition_not_in_flight(
                USER, agent_id="agent-b", condition_id="0xCOND"
            )
        assert "another of your live agents" in str(exc.value)

    def test_a_different_market_is_untouched(self) -> None:
        from trading.allocation import assert_condition_not_in_flight

        reserve(USER, "order-1", 25.0, condition_id="0xCOND", agent_id="agent-a")
        assert (
            assert_condition_not_in_flight(
                USER, agent_id="agent-a", condition_id="0xOTHER"
            )
            is None
        )

    def test_condition_matching_ignores_case(self) -> None:
        """One condition covers both sides of a binary market and reaches here
        from two sources with different casing."""
        from trading.allocation import assert_condition_not_in_flight

        reserve(USER, "order-1", 25.0, condition_id="0xAbCd", agent_id="agent-a")
        with pytest.raises(AllocationError):
            assert_condition_not_in_flight(
                USER, agent_id="agent-a", condition_id="0XABCD".lower()
            )

    def test_releasing_the_order_frees_the_market_again(self) -> None:
        from trading.allocation import assert_condition_not_in_flight, in_flight_conditions

        reserve(USER, "order-1", 25.0, condition_id="0xCOND", agent_id="agent-a")
        assert in_flight_conditions(USER) == {"0xcond": "agent-a"}

        release(USER, "order-1")
        assert in_flight_conditions(USER) == {}
        assert (
            assert_condition_not_in_flight(
                USER, agent_id="agent-a", condition_id="0xCOND"
            )
            is None
        )

    def test_a_dead_wakes_claim_expires_instead_of_locking_the_market_forever(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A wake that died between reserving and recording must not bar its
        own agent from that market until the process restarts."""
        from trading.allocation import assert_condition_not_in_flight

        monkeypatch.setenv("TRADING_HOLD_TTL_S", "60")
        now = {"t": 1000.0}
        monkeypatch.setattr(allocation.time, "monotonic", lambda: now["t"])

        reserve(USER, "order-1", 25.0, condition_id="0xCOND", agent_id="agent-a")
        with pytest.raises(AllocationError):
            assert_condition_not_in_flight(
                USER, agent_id="agent-a", condition_id="0xCOND"
            )

        now["t"] += 61.0
        assert (
            assert_condition_not_in_flight(
                USER, agent_id="agent-a", condition_id="0xCOND"
            )
            is None
        )

    def test_a_hold_with_no_condition_blocks_nothing(self) -> None:
        """A SELL reserves nothing and names no condition; blocking on it would
        trap an agent in a market it is trying to leave."""
        from trading.allocation import assert_condition_not_in_flight, in_flight_conditions

        reserve(USER, "order-1", 25.0)
        assert in_flight_conditions(USER) == {}
        assert (
            assert_condition_not_in_flight(
                USER, agent_id="agent-a", condition_id="0xCOND"
            )
            is None
        )
