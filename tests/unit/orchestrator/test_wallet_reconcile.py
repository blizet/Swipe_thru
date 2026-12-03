"""Wallet snapshot vs live book — CLOB can retire inventory without a wake."""
from __future__ import annotations

from agents.wallet_reconcile import (
    ACTION_CONFIRM,
    ACTION_KEEP,
    apply_decision,
    classify_against_wallet,
    open_condition_ids,
    open_items_by_condition,
    yes_entry_from_wallet_item,
)
from contracts.runtime.position import SimulatedPosition


def _item(*, cid="0xabc", status="open", shares=10.0, price=0.55, side="yes", avg=0.40):
    return {
        "market": {
            "condition_id": cid,
            "status": status,
            "side": side,
        },
        "position": {"shares": shares, "avg_entry_price": avg},
        "current": {"price": price},
        "pnl": {},
    }


def _pos(
    *,
    cid="0xabc",
    live="matched",
    side="yes",
    entry=0.40,
    shares=10.0,
) -> SimulatedPosition:
    return SimulatedPosition(
        user_id="u1",
        agent_id="agent-1",
        condition_id=cid,
        title="Will X?",
        side=side,
        stake_usd=100.0,
        entry_price=entry,
        shares=shares,
        live_order_status=live,
    )


def test_open_condition_ids_ignore_resolved_rows() -> None:
    items = [
        _item(cid="0xopen", status="open"),
        _item(cid="0xwin", status="resolved_win", shares=0.0),
    ]
    assert open_condition_ids(items) == {"0xopen"}


def test_still_in_wallet_is_kept() -> None:
    pos = _pos()
    decision = classify_against_wallet(
        pos, open_cids={"0xabc"}
    )
    assert decision.action == ACTION_KEEP


def test_empty_wallet_payload_is_not_classified_here() -> None:
    """Caller must no-op when Predexon returns no rows; this only tests keep-if-open."""
    decision = classify_against_wallet(
        _pos(), open_cids={"0xabc"}
    )
    assert decision.action == ACTION_KEEP


class _FakeRegistry:
    def __init__(
        self,
        rows: list[SimulatedPosition],
        *,
        wallet_address: str = "0xabc",
    ) -> None:
        self.rows = rows
        self.saved: list[SimulatedPosition] = []
        self._wallet_address = wallet_address

    def load_user_wallet(self) -> dict[str, str]:
        """One wallet per owner. Reconcile reads it here, not off the agent."""
        return {"wallet_address": self._wallet_address}

    def list_simulated_positions(self, agent_id="", status=""):
        if status:
            return [p for p in self.rows if p.status == status]
        return list(self.rows)

    def save_simulated_position(self, position):
        self.saved.append(position)
        return position


def test_reconcile_live_agent_does_not_wipe_on_empty_fetch(monkeypatch) -> None:
    import asyncio

    from agents.wallet_reconcile import reconcile_live_agent

    config = type("Cfg", (), {"trading_mode": "live", "agent_id": "agent-1"})()
    registry = _FakeRegistry([_pos(live="pending")])

    async def fake_resolve(_address: str, *, fresh: bool = False):
        return []

    monkeypatch.setattr(
        "agents.wallet_reconcile.resolve_wallet_position_items",
        fake_resolve,
    )
    out = asyncio.run(reconcile_live_agent(registry, config))
    assert out == {"closed": 0, "deferred": 0, "kept": 0, "skipped": 0, "confirmed": 0}
    assert registry.saved == []
    assert registry.rows[0].status == "open"


def test_paper_agent_is_skipped() -> None:
    import asyncio

    from agents.wallet_reconcile import reconcile_live_agent

    config = type("Cfg", (), {"trading_mode": "paper", "agent_id": "agent-1"})()
    registry = _FakeRegistry([_pos()])
    out = asyncio.run(reconcile_live_agent(registry, config))
    assert out["closed"] == 0
    assert registry.saved == []


def test_a_live_row_the_wallet_no_longer_holds_is_kept_not_closed(monkeypatch) -> None:
    """Fill confirmation only: a wallet diff never closes a row any more."""
    import asyncio

    from agents.wallet_reconcile import reconcile_live_agent

    config = type("Cfg", (), {"trading_mode": "live", "agent_id": "agent-1"})()
    registry = _FakeRegistry([_pos(live="matched"), _pos(cid="0xpending", live="pending")])

    async def fake_resolve(_address: str, *, fresh: bool = False):
        return [
            _item(cid="0xstill-open", status="open"),
            _item(cid="0xabc", status="resolved_win", shares=0.0, price=1.0),
        ]

    monkeypatch.setattr(
        "agents.wallet_reconcile.resolve_wallet_position_items",
        fake_resolve,
    )
    out = asyncio.run(reconcile_live_agent(registry, config))
    assert (out["closed"], out["kept"]) == (0, 2)
    assert registry.saved == []


def test_an_owner_without_a_trading_wallet_is_skipped() -> None:
    """No wallet means nothing to reconcile against — never an empty book."""
    import asyncio

    from agents.wallet_reconcile import reconcile_live_agent

    config = type("Cfg", (), {"trading_mode": "live", "agent_id": "agent-1"})()
    registry = _FakeRegistry([_pos(live="pending")], wallet_address="")
    out = asyncio.run(reconcile_live_agent(registry, config))
    assert out["closed"] == 0
    assert registry.saved == []


def _paper_pos(*, cid="0xabc", exit_plan=None) -> SimulatedPosition:
    return SimulatedPosition(
        user_id="u1",
        agent_id="agent-1",
        condition_id=cid,
        title="Will X?",
        side="yes",
        stake_usd=100.0,
        entry_price=0.30,
        shares=10.0,
        exit_plan=list(exit_plan or []),
    )


def _paper_resolved_snap(*, cid="0xabc") -> dict:
    return {
        "conditionId": cid,
        "outcomes": ["Yes", "No"],
        "outcomePrices": [1.0, 0.0],
        "status": "resolved",
    }


def _paper_open_snap(*, cid="0xabc", price=0.40) -> dict:
    return {
        "conditionId": cid,
        "outcomes": ["Yes", "No"],
        "outcomePrices": [price, round(1.0 - price, 4)],
        "status": "open",
    }


def test_paper_resolved_keyset_closes_market_closed() -> None:
    import asyncio

    from agents.wallet_reconcile import reconcile_paper_agent

    config = type("Cfg", (), {"trading_mode": "paper", "agent_id": "agent-1", "scoring_policy": None})()
    pos = _paper_pos()
    registry = _FakeRegistry([pos])
    out = asyncio.run(
        reconcile_paper_agent(
            registry,
            config,
            market_snapshots={"0xabc": _paper_resolved_snap()},
        )
    )
    assert out["closed"] == 1
    assert registry.saved[0].status == "closed"
    assert registry.saved[0].exit_reason == "market_closed"


def _past_end_snap(**fields) -> dict:
    """The Nov 22 ceasefire market as Predexon returned it: past its end date, still open."""
    return {**_paper_open_snap(price=0.3202), "endDate": "2026-11-22T20:29:00Z", **fields}


def _paused_paper_config():
    return type("Cfg", (), {"trading_mode": "paper", "agent_id": "agent-1", "scoring_policy": None})()


def test_paper_past_end_date_stays_open_until_the_market_really_resolves() -> None:
    import asyncio

    from agents.wallet_reconcile import reconcile_paper_agent

    plan = [{"type": "take_profit", "threshold": 0.49}, {"type": "stop_loss", "threshold": 0.20}]
    registry = _FakeRegistry([_paper_pos(exit_plan=plan)])

    def reconcile(row):
        return asyncio.run(
            reconcile_paper_agent(
                registry, _paused_paper_config(), market_snapshots={"0xabc": row}
            )
        )

    assert reconcile(_past_end_snap())["closed"] == 0
    assert registry.saved == []

    settled = _past_end_snap(status="closed", closed=True, outcomePrices=[1.0, 0.0])
    assert reconcile(settled)["closed"] == 1
    assert registry.saved[0].exit_reason == "market_closed"
    assert registry.saved[0].exit_price == 1.0


def test_paper_stop_still_fires_past_the_end_date() -> None:
    import asyncio

    from agents.wallet_reconcile import reconcile_paper_agent

    registry = _FakeRegistry([_paper_pos(exit_plan=[{"type": "stop_loss", "threshold": 0.20}])])
    asyncio.run(
        reconcile_paper_agent(
            registry,
            _paused_paper_config(),
            market_snapshots={"0xabc": _past_end_snap(outcomePrices=[0.15, 0.85])},
        )
    )
    assert [(p.exit_reason, p.exit_price) for p in registry.saved] == [("stop_loss", 0.20)]


def test_live_past_end_date_is_never_redeemed(monkeypatch) -> None:
    import asyncio

    import trading.settlement
    from agents.wallet_reconcile import _settle_resolved_live

    async def redeem(*_args, **_kwargs):
        raise AssertionError("redeemed a market that has not resolved")

    monkeypatch.setattr(trading.settlement, "book_live_exit", redeem)
    held = _paper_pos()
    still_open = asyncio.run(
        _settle_resolved_live(
            _FakeRegistry([held]),
            _paused_paper_config(),
            [held],
            {"0xabc": _past_end_snap()},
            {"closed": 0, "deferred": 0, "kept": 0, "skipped": 0},
        )
    )
    assert still_open == [held]


def _closed_mid_range_snap(price: float = 0.62) -> dict:
    """Closed by the provider, outcome not posted: a last trade, not a settlement."""
    return {**_paper_open_snap(price=price), "status": "closed", "closed": True}


def test_paper_closed_market_with_a_mid_range_quote_waits() -> None:
    import asyncio

    from agents.wallet_reconcile import reconcile_paper_agent

    registry = _FakeRegistry([_paper_pos()])
    out = asyncio.run(
        reconcile_paper_agent(
            registry, _paused_paper_config(), market_snapshots={"0xabc": _closed_mid_range_snap()}
        )
    )
    assert out["closed"] == 0
    assert registry.saved == []


def test_live_closed_market_with_a_mid_range_quote_is_not_redeemed(monkeypatch) -> None:
    import asyncio

    import trading.settlement
    from agents.wallet_reconcile import _settle_resolved_live

    async def redeem(*_args, **_kwargs):
        raise AssertionError("redeemed a market whose outcome is not posted")

    monkeypatch.setattr(trading.settlement, "book_live_exit", redeem)
    held = _paper_pos()
    still_open = asyncio.run(
        _settle_resolved_live(
            _FakeRegistry([held]),
            _paused_paper_config(),
            [held],
            {"0xabc": _closed_mid_range_snap()},
            {"closed": 0, "deferred": 0, "kept": 0, "skipped": 0},
        )
    )
    assert still_open == [held]


def test_a_position_far_past_its_end_date_is_flagged_once(monkeypatch, caplog) -> None:
    import asyncio
    import logging

    import agents.wallet_reconcile as wallet_reconcile
    from agents.wallet_reconcile import reconcile_paper_agent

    monkeypatch.setattr(wallet_reconcile, "_overdue_warned", set())
    registry = _FakeRegistry([_paper_pos()])
    stuck = {**_paper_open_snap(price=0.40), "endDate": "2020-01-01T00:00:00Z"}

    def reconcile(row):
        asyncio.run(
            reconcile_paper_agent(
                registry, _paused_paper_config(), market_snapshots={"0xabc": row}
            )
        )

    with caplog.at_level(logging.WARNING, logger="agents.wallet_reconcile"):
        reconcile(stuck)
        reconcile(stuck)
        reconcile({**stuck, "endDate": "2099-01-01T00:00:00Z"})
    flagged = [r for r in caplog.records if "past its market's end date" in r.getMessage()]
    assert len(flagged) == 1
    assert registry.saved == []


def test_paper_still_open_and_target_not_reached_does_not_write() -> None:
    import asyncio

    from agents.wallet_reconcile import reconcile_paper_agent

    config = type("Cfg", (), {"trading_mode": "paper", "agent_id": "agent-1", "scoring_policy": None})()
    pos = _paper_pos(exit_plan=[{"type": "take_profit", "threshold": 0.80}])
    registry = _FakeRegistry([pos])
    out = asyncio.run(
        reconcile_paper_agent(
            registry,
            config,
            market_snapshots={"0xabc": _paper_open_snap(price=0.40)},
        )
    )
    assert out["closed"] == 0
    assert registry.saved == []
    assert pos.status == "open"


def test_paper_take_profit_closes_at_its_level_not_the_price() -> None:
    import asyncio

    import pytest

    from contracts.agent.scoring_policy import DEFAULT_ROUND_TRIP_COST_BPS
    from agents.wallet_reconcile import reconcile_paper_agent
    from contracts.markets import simulate_pnl

    config = type("Cfg", (), {"trading_mode": "paper", "agent_id": "agent-1", "scoring_policy": None})()
    pos = _paper_pos(exit_plan=[{"type": "take_profit", "threshold": 0.50}])
    registry = _FakeRegistry([pos])
    out = asyncio.run(
        reconcile_paper_agent(
            registry,
            config,
            market_snapshots={"0xabc": _paper_open_snap(price=0.55)},
        )
    )
    assert out["closed"] == 1
    assert registry.saved[0].status == "closed"
    assert registry.saved[0].exit_reason == "take_profit"
    assert registry.saved[0].exit_price == 0.50
    gross, _ = simulate_pnl(side="yes", entry_price=0.30, exit_price=0.50, stake_usd=100.0)
    cost = 100.0 * (DEFAULT_ROUND_TRIP_COST_BPS / 10_000.0)
    assert registry.saved[0].realized_pnl_usd == pytest.approx(gross - cost)


def test_paper_reconcile_never_calls_wallet(monkeypatch) -> None:
    import asyncio

    from agents.wallet_reconcile import reconcile_paper_agent

    called = {"n": 0}

    async def boom(_address: str, *, fresh: bool = False):
        called["n"] += 1
        return []

    monkeypatch.setattr(
        "agents.wallet_reconcile.resolve_wallet_position_items",
        boom,
    )
    config = type("Cfg", (), {"trading_mode": "paper", "agent_id": "agent-1", "scoring_policy": None})()
    registry = _FakeRegistry([_paper_pos()])
    asyncio.run(
        reconcile_paper_agent(
            registry,
            config,
            market_snapshots={"0xabc": _paper_resolved_snap()},
        )
    )
    assert called["n"] == 0


def test_paper_missing_snapshot_stays_open() -> None:
    import asyncio

    from agents.wallet_reconcile import reconcile_paper_agent

    config = type("Cfg", (), {"trading_mode": "paper", "agent_id": "agent-1", "scoring_policy": None})()
    pos = _paper_pos()
    registry = _FakeRegistry([pos])
    out = asyncio.run(
        reconcile_paper_agent(
            registry, config, market_snapshots={}
        )
    )
    assert out["closed"] == 0
    assert registry.saved == []
    assert pos.status == "open"


def test_paper_stop_loss_closes_at_its_level_not_the_price() -> None:
    import asyncio

    from agents.wallet_reconcile import reconcile_paper_agent

    config = type("Cfg", (), {"trading_mode": "paper", "agent_id": "agent-1", "scoring_policy": None})()
    pos = _paper_pos(exit_plan=[{"type": "stop_loss", "threshold": 0.20}])
    registry = _FakeRegistry([pos])
    out = asyncio.run(
        reconcile_paper_agent(
            registry,
            config,
            market_snapshots={"0xabc": _paper_open_snap(price=0.15)},
        )
    )
    assert out["closed"] == 1
    assert registry.saved[0].exit_reason == "stop_loss"
    assert registry.saved[0].exit_price == 0.20


def test_cluster_fallback_when_primary_wallet_is_empty(monkeypatch) -> None:
    import asyncio

    from agents.wallet_reconcile import resolve_wallet_position_items

    async def fake_fetch(address: str, *, fresh: bool = False):
        if address == "0xabc":
            return []
        return [_item(cid="0xabc", status="open")]

    async def fake_cluster(_address: str):
        return {"wallets": ["0xsibling"]}

    monkeypatch.setattr(
        "agents.wallet_reconcile.fetch_wallet_position_items",
        fake_fetch,
    )
    monkeypatch.setattr(
        "agents.predexon_mcp.get_polymarket_wallet_cluster",
        fake_cluster,
    )
    rows = asyncio.run(resolve_wallet_position_items("0xabc", fresh=True))
    assert rows
    assert open_condition_ids(rows) == {"0xabc"}


def test_reconcile_bypasses_stale_wallet_cache(monkeypatch) -> None:
    import asyncio
    import time

    from agents import wallet_reconcile as wr

    wr._wallet_cache["0xabc"] = (
        time.monotonic() + 60.0,
        [_item(cid="0xother", status="open")],
    )
    fetches = {"n": 0}

    async def fake_paginated(address, **_kwargs):
        fetches["n"] += 1
        return {"positions": [_item(cid="0xabc", status="open", shares=40.0)]}

    monkeypatch.setattr(
        "agents.predexon_mcp.get_polymarket_all_positions_paginated",
        fake_paginated,
    )
    config = type(
        "Cfg",
        (),
        {
            "trading_mode": "live",
            "wallet_address": "0xabc",
            "agent_id": "agent-1",
            "user_id": "u1",
        },
    )()
    registry = _FakeRegistry([_pos(live="pending", shares=100.0)])
    out = asyncio.run(wr.reconcile_live_agent(registry, config))
    assert fetches["n"] == 1
    assert out["confirmed"] == 1


def test_concurrent_reconcile_shares_one_run(monkeypatch) -> None:
    import asyncio

    from agents import wallet_reconcile as wr

    wr._reconcile_inflight.clear()
    started = asyncio.Event()
    release = asyncio.Event()
    calls = {"n": 0}

    async def slow_resolve(address: str, *, fresh: bool = False):
        calls["n"] += 1
        started.set()
        await release.wait()
        return [_item(cid="0xabc", status="open")]

    monkeypatch.setattr(wr, "resolve_wallet_position_items", slow_resolve)
    config = type(
        "Cfg",
        (),
        {
            "trading_mode": "live",
            "wallet_address": "0xabc",
            "agent_id": "agent-1",
            "user_id": "u1",
            "status": "Paused",
        },
    )()
    registry = _FakeRegistry([_pos(live="pending")])

    async def _go():
        t1 = asyncio.create_task(wr.reconcile_agent(registry, config))
        await started.wait()
        t2 = asyncio.create_task(wr.reconcile_agent(registry, config))
        release.set()
        return await asyncio.gather(t1, t2)

    first, second = asyncio.run(_go())
    assert calls["n"] == 1
    assert first == second


def test_a_pending_row_the_wallet_holds_is_sized_from_entry_not_the_mark() -> None:
    """The fill that was lost: wallet proves it filled, get_order never got through.

    ``avg_entry_price`` is 0.40 and the live mark is 0.55. Reading the mark
    would book a 15c phantom loss on a position that never moved.
    """
    items = [_item(shares=40.0, avg=0.40, price=0.55)]
    decision = classify_against_wallet(
        _pos(live="pending", shares=100.0),
        open_cids=open_condition_ids(items),
        open_by_cid=open_items_by_condition(items),
    )
    assert decision.action == ACTION_CONFIRM
    pos = apply_decision(_pos(live="pending", shares=100.0), decision)
    assert pos.entry_price == 0.40
    # ``pending`` stored the *requested* 100; the wallet holds 40.
    assert pos.shares == 40.0


def test_a_confirmed_row_never_lands_on_matched() -> None:
    """A wallet snapshot proves inventory exists, not that the order is done."""
    items = [_item(shares=40.0)]
    decision = classify_against_wallet(
        _pos(live="pending"),
        open_cids=open_condition_ids(items),
        open_by_cid=open_items_by_condition(items),
    )
    pos = apply_decision(_pos(live="pending"), decision)
    assert pos.live_order_status == "partial"
    assert pos.status == "open"


def test_a_confirmed_no_row_stores_its_entry_in_yes_terms() -> None:
    # entry_price is YES-denominated everywhere (live.py _record_entry_fill),
    # so a NO holding bought at 0.40 entered YES at 0.60.
    item = _item(side="no", avg=0.40)
    assert yes_entry_from_wallet_item(item, side="no") == 0.60
    assert yes_entry_from_wallet_item(item, side="yes") == 0.40


def test_a_pending_row_whose_wallet_holds_the_other_outcome_is_kept() -> None:
    # Holding NO in the same market is not this YES row's fill.
    items = [_item(side="no")]
    decision = classify_against_wallet(
        _pos(live="pending", side="yes"),
        open_cids=open_condition_ids(items),
        open_by_cid=open_items_by_condition(items),
    )
    assert decision.action == ACTION_KEEP


def test_a_pending_row_absent_from_the_wallet_is_kept_not_confirmed() -> None:
    # An unfilled GTC still resting on the CLOB. Nothing to size from.
    items = [_item(cid="0xother")]
    decision = classify_against_wallet(
        _pos(cid="0xabc", live="pending"),
        open_cids=open_condition_ids(items),
        open_by_cid=open_items_by_condition(items),
    )
    assert decision.action == ACTION_KEEP


def test_a_row_a_real_get_order_already_sized_is_not_resized() -> None:
    # partial/matched came from a get_order confirm; the wallet must not
    # overwrite it, and a closed row must never reopen.
    items = [_item(shares=40.0)]
    for status in ("partial", "matched", "closing"):
        decision = classify_against_wallet(
            _pos(live=status, shares=10.0),
            open_cids=open_condition_ids(items),
            open_by_cid=open_items_by_condition(items),
        )
        assert decision.action == ACTION_KEEP, status


def test_page_reload_does_nothing_for_an_active_agent() -> None:
    """An Active agent's book worker owns its book; the reload leaves it alone."""
    import asyncio

    from agents import wallet_reconcile as wr

    wr._reconcile_inflight.clear()
    config = type(
        "Cfg",
        (),
        {"trading_mode": "paper", "agent_id": "agent-1", "user_id": "u1", "status": "Active", "scoring_policy": None},
    )()
    registry = _FakeRegistry([_paper_pos()])
    out = asyncio.run(
        wr.reconcile_agent(registry, config, market_snapshots={"0xabc": _paper_resolved_snap()})
    )
    assert out == {"closed": 0, "deferred": 0, "kept": 0, "skipped": 0}
    assert registry.saved == []


class _FakeVenue:
    """Just enough of LocalExecutor for the live reconcile paths."""

    def __init__(self, _registry=None, *, order=None, tradable=True) -> None:
        self._order = order
        self._tradable = tradable
        self.redeemed: list[str] = []

    async def get_order(self, _config, _order_id):
        return self._order

    async def resolve_market(self, _config, *, condition_id, side):
        from types import SimpleNamespace

        return SimpleNamespace(tradable=self._tradable, tick_size=0.01, market_id="m")

    async def redeem(self, _config, *, condition_id):
        self.redeemed.append(condition_id)
        return True

    async def cancel_order(self, _config, _order_id):
        return None


def test_a_filled_resting_take_profit_is_booked_at_its_fill(monkeypatch) -> None:
    import asyncio
    from decimal import Decimal
    from types import SimpleNamespace

    from agents.wallet_reconcile import reconcile_live_agent

    filled = SimpleNamespace(fully_filled=True, fill_price=Decimal("0.70"), filled_size=Decimal(10))
    monkeypatch.setattr(
        "trading.executor.LocalExecutor", lambda registry: _FakeVenue(order=filled)
    )
    config = type("Cfg", (), {"trading_mode": "live", "agent_id": "agent-1"})()
    held = _pos(side="no", live="matched")
    held.target_sell_order_id = "tp-1"
    registry = _FakeRegistry([held])
    out = asyncio.run(reconcile_live_agent(registry, config))
    assert out["closed"] == 1
    saved = registry.saved[0]
    # A NO sold at 0.70 is a YES exit at 0.30.
    assert (saved.status, saved.exit_reason, saved.exit_price, saved.target_sell_order_id) == (
        "closed",
        "take_profit",
        0.30,
        "",
    )


def test_a_paused_live_agent_redeems_resolved_positions_and_books_unfilled_ones_flat(
    monkeypatch,
) -> None:
    import asyncio

    from agents.wallet_reconcile import reconcile_live_agent

    venue = _FakeVenue(tradable=False)
    monkeypatch.setattr("trading.executor.LocalExecutor", lambda registry: venue)
    config = type("Cfg", (), {"trading_mode": "live", "agent_id": "agent-1"})()
    filled = _pos(cid="0xwon", live="matched", entry=0.40, shares=250.0)
    filled.token_id = "tok-1"
    unfilled = _pos(cid="0xnever", live="pending", entry=0.40, shares=0.0)
    registry = _FakeRegistry([filled, unfilled])
    snaps = {"0xwon": _paper_resolved_snap(cid="0xwon"), "0xnever": _paper_resolved_snap(cid="0xnever")}
    out = asyncio.run(
        reconcile_live_agent(registry, config, market_snapshots=snaps, settle_resolved=True)
    )
    assert out["closed"] == 2
    by_cid = {p.condition_id: p for p in registry.saved}
    assert venue.redeemed == ["0xwon"]
    assert (by_cid["0xwon"].exit_price, by_cid["0xwon"].realized_pnl_usd > 0) == (1.0, True)
    assert (by_cid["0xnever"].exit_price, by_cid["0xnever"].realized_pnl_usd) == (0.40, 0.0)


class _BookRegistry:
    """The four registry calls paper booking makes, over an in-memory book."""

    def __init__(self, rows: list[SimulatedPosition]) -> None:
        self.rows = {p.position_id: p for p in rows}
        self.writes = 0

    def list_simulated_positions(self, agent_id="", status=""):
        return [p for p in self.rows.values() if not status or p.status == status]

    def open_simulated_position(self, position):
        self.writes += 1
        self.rows[position.position_id] = position
        return position

    def save_simulated_position(self, position):
        self.writes += 1
        self.rows[position.position_id] = position
        return position

    def apply_position_patch(self, patch):
        self.writes += 1
        stored = self.rows[patch["position_id"]]
        merged = SimulatedPosition.from_dict({**stored.to_dict(), **patch})
        self.rows[merged.position_id] = merged
        return merged


def test_replaying_a_paper_intent_books_each_operation_once() -> None:
    from agents.settlement import book_paper_intent
    from contracts.runtime.orders import OrderIntentV1

    config = type(
        "Cfg", (), {"user_id": "u1", "agent_id": "agent-1", "scoring_policy": None}
    )()
    held = SimulatedPosition(
        user_id="u1",
        agent_id="agent-1",
        condition_id="0xabc",
        side="yes",
        stake_usd=100.0,
        entry_price=0.40,
        position_id="sim-held",
    )
    kept = SimulatedPosition(
        user_id="u1",
        agent_id="agent-1",
        condition_id="0x777",
        side="yes",
        stake_usd=100.0,
        entry_price=0.50,
        position_id="sim-kept",
        current_conviction=0.80,
    )
    registry = _BookRegistry([held, kept])
    intent = OrderIntentV1(
        intent_id="execution-1",
        user_id="u1",
        agent_id="agent-1",
        trading_mode="paper",
        context={"run_id": "run-1", "as_of": "2026-09-26T00:00:00Z"},
        operations=[
            {
                "operation_id": "exit-1",
                "kind": "exit",
                "position_id": "sim-held",
                "condition_id": "0xabc",
                "reason": "market_closed",
                "exit_price": 1.0,
            },
            {
                "operation_id": "enter-1",
                "kind": "enter",
                "position_id": "sim-new",
                "condition_id": "0xdef",
                "side": "NO",
                "stake_usd": 50.0,
                "entry_price": 0.25,
                "min_order_size": 5,
                "fee_rate": 0,
                "fee_exponent": 1,
            },
            {
                "operation_id": "adjust-1",
                "kind": "adjust",
                "position_id": "sim-kept",
                "condition_id": "0x777",
                "confidence": 0.72,
            },
        ],
    )

    first = book_paper_intent(registry, config, intent)
    writes = registry.writes
    replay = book_paper_intent(registry, config, intent)

    # 250 shares settle at $1: +$150, less the 50 bps entry leg on $100.
    assert [p.realized_pnl_usd for p in first.closed] == [149.5]
    assert [p.position_id for p in first.opened] == ["sim-new"]
    assert registry.rows["sim-kept"].current_conviction == 0.72
    assert replay.to_response() == {"opened": [], "closed": [], "adjusted": []}
    assert registry.writes == writes


def test_an_exit_naming_a_row_only_by_condition_id_still_books_the_close() -> None:
    """The veto layer names a row that has no position_id by its condition_id.

    A position_id-only lookup missed those rows, so a KEPT exit booked nothing
    while the run still reported ``exit_position``.
    """
    from agents.settlement import book_paper_intent
    from contracts.runtime.orders import OrderIntentV1

    config = type(
        "Cfg", (), {"user_id": "u1", "agent_id": "agent-1", "scoring_policy": None}
    )()
    held = SimulatedPosition(
        user_id="u1",
        agent_id="agent-1",
        condition_id="0xabc",
        side="yes",
        stake_usd=100.0,
        entry_price=0.40,
        position_id="sim-held",
    )
    registry = _BookRegistry([held])
    intent = OrderIntentV1(
        intent_id="execution-2",
        user_id="u1",
        agent_id="agent-1",
        trading_mode="paper",
        operations=[
            {
                "operation_id": "exit-1",
                "kind": "exit",
                "position_id": "0xabc",
                "condition_id": "0xabc",
                "reason": "thesis_invalidated",
                "exit_price": 0.40,
            }
        ],
    )

    booked = book_paper_intent(registry, config, intent)

    assert [p.position_id for p in booked.closed] == ["sim-held"]
    assert registry.rows["sim-held"].status == "closed"


def test_an_adjustment_without_a_thesis_falls_back_to_its_rationale() -> None:
    """A revision has to leave *something* the next wake can open on."""
    from agents.settlement import book_paper_intent
    from contracts.runtime.orders import OrderIntentV1

    config = type(
        "Cfg", (), {"user_id": "u1", "agent_id": "agent-1", "scoring_policy": None}
    )()
    held = SimulatedPosition(
        user_id="u1",
        agent_id="agent-1",
        condition_id="0x9",
        side="yes",
        stake_usd=100.0,
        entry_price=0.30,
        position_id="sim-1",
        entry_thesis="the strait closes",
    )
    registry = _BookRegistry([held])
    intent = OrderIntentV1(
        intent_id="execution-3",
        user_id="u1",
        agent_id="agent-1",
        trading_mode="paper",
        operations=[
            {
                "operation_id": "adjust-1",
                "kind": "adjust",
                "position_id": "sim-1",
                "condition_id": "0x9",
                "thesis": "",
                "rationale": "volatility picked up since entry [ev-2]",
            }
        ],
    )

    book_paper_intent(registry, config, intent)

    assert registry.rows["sim-1"].current_thesis == "volatility picked up since entry [ev-2]"


def _adjust_intent(run_id: str, **fields: object):
    from contracts.runtime.orders import OrderIntentV1

    return OrderIntentV1(
        intent_id=f"execution-{run_id}",
        user_id="u1",
        agent_id="agent-1",
        trading_mode="paper",
        context={"run_id": run_id, "as_of": f"2026-12-0{run_id[-1]}T00:00:00Z"},
        operations=[
            {
                "operation_id": f"adjust-{run_id}",
                "kind": "adjust",
                "position_id": "sim-1",
                "condition_id": "0x9",
                **fields,
            }
        ],
    )


def test_each_thesis_revision_adds_one_linked_reasoning_version() -> None:
    """v1 is the entry run; a book-worker revision is v2, the next is v3."""
    from agents.settlement import book_paper_intent

    config = type("Cfg", (), {"user_id": "u1", "agent_id": "agent-1", "scoring_policy": None})()
    held = SimulatedPosition(
        user_id="u1", agent_id="agent-1", condition_id="0x9", side="yes",
        stake_usd=100.0, entry_price=0.30, position_id="sim-1",
        entry_thesis="the strait closes", entry_run_id="run-entry", entry_confidence=0.6,
        current_conviction=0.6,
    )
    registry = _BookRegistry([held])

    book_paper_intent(registry, config, _adjust_intent("run-2", thesis="talks stalled", confidence=0.7))
    book_paper_intent(registry, config, _adjust_intent("run-3", thesis="talks collapsed"))
    # Same state again, and a restatement by another run: no new version.
    book_paper_intent(registry, config, _adjust_intent("run-4", thesis="talks collapsed"))

    versions = registry.rows["sim-1"].reasoning_versions()
    assert [(v["version"], v["run_id"], v["thesis"]) for v in versions] == [
        (1, "run-entry", "the strait closes"),
        (2, "run-2", "talks stalled"),
        (3, "run-3", "talks collapsed"),
    ]
    assert versions[2]["conviction"] == 0.7
    payload = registry.rows["sim-1"].to_market_panel_dict()["simulation"]
    assert [v["version"] for v in payload["thesis_revisions"]] == [1, 2, 3]


def test_a_position_never_revised_keeps_its_payload_unchanged() -> None:
    held = SimulatedPosition(
        user_id="u1", agent_id="agent-1", condition_id="0x9", entry_run_id="run-entry",
    )
    assert "thesis_revisions" not in held.to_market_panel_dict()["simulation"]


def test_a_row_revised_before_versions_were_stored_still_shows_v1_and_the_latest() -> None:
    held = SimulatedPosition(
        user_id="u1", agent_id="agent-1", condition_id="0x9", entry_run_id="run-entry",
        entry_thesis="old", current_thesis="new", conviction_run_id="run-late",
    )
    versions = held.to_market_panel_dict()["simulation"]["thesis_revisions"]
    assert [(v["version"], v["run_id"]) for v in versions] == [(1, "run-entry"), (2, "run-late")]


def test_a_confirmed_wallet_fill_does_not_keep_the_unfilled_requested_stake() -> None:
    from agents.wallet_reconcile import ReconcileDecision

    held = _pos(live='pending', side='no', shares=0)
    apply_decision(held, ReconcileDecision(action=ACTION_CONFIRM, shares=25, entry_price=0.6))
    assert (held.shares, held.stake_usd, held.live_order_status) == (25.0, 10.0, 'partial')
