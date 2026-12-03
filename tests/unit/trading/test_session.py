"""Pooled Polymarket sessions held off the API event loop.

Tier 3: real control flow, scripted fakes at the one I/O boundary. The "client"
here is a plain object because ``session`` never inspects it — it only builds
it, hands it to an action, and closes it. No socket opens.

The load-bearing claim is the last class: two owners' orders sign at the same
time. Everything else in this module is bookkeeping in service of that.
"""
from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace

import pytest

from trading import session


@pytest.fixture(autouse=True)
def _fresh_pool(monkeypatch: pytest.MonkeyPatch):
    """Shards are built once per process, so each test starts from none."""
    monkeypatch.setenv("TRADING_SESSION_SHARDS", "4")
    session.shutdown()
    yield
    session.shutdown()


class _Client:
    def __init__(self) -> None:
        self.closed = False

    async def aclose(self) -> None:
        self.closed = True


class _Factory:
    """Counts builds, so pooling is observable."""

    def __init__(self) -> None:
        self.built: list[_Client] = []

    async def __call__(self) -> _Client:
        client = _Client()
        self.built.append(client)
        return client


def _keys_on_distinct_shards(count: int = 4) -> tuple[str, str]:
    """Two wallet ids the hash sends to different shards.

    Searched rather than hardcoded so the pair stays valid if the hash changes;
    ``shard_index_for`` is deterministic, so this does not make the test flaky.
    """
    first = "wallet-0"
    home = session.shard_index_for(first, count)
    for index in range(1, 200):
        candidate = f"wallet-{index}"
        if session.shard_index_for(candidate, count) != home:
            return first, candidate
    raise AssertionError("no two wallet ids landed on different shards")


class TestShardAssignment:
    def test_a_wallet_maps_to_one_shard_for_the_life_of_the_process(self) -> None:
        # The SDK's httpx clients are loop-bound, so a pooled client cannot
        # migrate. A wallet whose shard moved would be handed a client built on
        # another loop.
        assert session.shard_index_for("priv-wallet-1", 4) == session.shard_index_for(
            "priv-wallet-1", 4
        )

    def test_a_single_shard_takes_every_wallet(self) -> None:
        assert session.shard_index_for("anything", 1) == 0

    def test_the_index_is_always_inside_the_shard_range(self) -> None:
        assert all(0 <= session.shard_index_for(f"w{n}", 4) < 4 for n in range(50))


class TestPooling:
    @pytest.mark.asyncio
    async def test_concurrent_cold_calls_do_not_build_duplicate_clients(self) -> None:
        shard = SimpleNamespace(index=0, clients={}, build_locks={})
        factory = _Factory()
        both_running = asyncio.Event()
        actions = []

        async def build():
            client = await factory()
            await asyncio.sleep(0)  # model SDK construction yielding to I/O
            return client

        async def use(client):
            actions.append(client)
            if len(actions) == 2:
                both_running.set()
            await both_running.wait()
            return client

        results = await asyncio.wait_for(asyncio.gather(
            session._on_shard(shard, "w1", build, use, 1000, False),
            session._on_shard(shard, "w1", build, use, 1000, False),
        ), timeout=0.5)
        assert len(factory.built) == 1
        assert results == [factory.built[0], factory.built[0]]
        await session._invalidate(shard, "w1")
        assert factory.built[0].closed is True

    @pytest.mark.asyncio
    @pytest.mark.parametrize("old_fails", [False, True])
    async def test_expiry_does_not_close_an_in_use_client_or_evict_its_replacement(
        self, old_fails: bool
    ) -> None:
        shard = SimpleNamespace(index=0, clients={}, build_locks={})
        factory = _Factory()
        entered, finish = asyncio.Event(), asyncio.Event()

        async def held(client):
            entered.set()
            await finish.wait()
            if old_fails:
                raise RuntimeError("old request failed")
            return client

        async def use(client):
            return client

        first = asyncio.create_task(session._on_shard(
            shard, "w1", factory, held, 1000, False
        ))
        await entered.wait()
        replacement = await session._on_shard(shard, "w1", factory, use, 0, False)
        old = factory.built[0]
        assert old is not replacement
        assert old.closed is False
        finish.set()
        if old_fails:
            with pytest.raises(RuntimeError, match="old request failed"):
                await first
        else:
            assert await first is old
        assert old.closed is True
        assert await session._on_shard(shard, "w1", factory, use, 1000, False) is replacement
        assert len(factory.built) == 2
        assert replacement.closed is False
        await session._invalidate(shard, "w1")

    @pytest.mark.asyncio
    async def test_one_failed_request_does_not_close_a_peers_active_client(self) -> None:
        shard = SimpleNamespace(index=0, clients={}, build_locks={})
        factory = _Factory()
        entered, finish = asyncio.Event(), asyncio.Event()

        async def held(client):
            entered.set()
            await finish.wait()
            return client.closed

        async def fail(_client):
            raise RuntimeError("request failed")

        first = asyncio.create_task(session._on_shard(
            shard, "w1", factory, held, 1000, False
        ))
        await entered.wait()
        with pytest.raises(RuntimeError, match="request failed"):
            await session._on_shard(shard, "w1", factory, fail, 1000, False)
        assert shard.clients == {}
        assert factory.built[0].closed is False
        finish.set()
        assert await first is False
        assert factory.built[0].closed is True

    @pytest.mark.asyncio
    @pytest.mark.parametrize("error", [RuntimeError, asyncio.CancelledError])
    async def test_a_failed_build_does_not_poison_subsequent_acquisition(self, error) -> None:
        shard = SimpleNamespace(index=0, clients={}, build_locks={})
        factory = _Factory()

        async def fail():
            raise error()

        async def use(client):
            return client

        with pytest.raises(error):
            await session._on_shard(shard, "w1", fail, use, 1000, False)
        assert await session._on_shard(shard, "w1", factory, use, 1000, False) is factory.built[0]
        await session._invalidate(shard, "w1")

    @pytest.mark.asyncio
    async def test_a_second_call_reuses_the_first_call_s_client(self) -> None:
        # This is the whole point: building one costs four round trips and a
        # Privy signature, and that used to happen on every single order.
        factory = _Factory()

        async def _use(client):
            return id(client)

        first = await session.run_with_trader(
            "w1", factory=factory, action=_use, ttl_s=1000
        )
        second = await session.run_with_trader(
            "w1", factory=factory, action=_use, ttl_s=1000
        )
        assert first == second
        assert len(factory.built) == 1

    @pytest.mark.asyncio
    async def test_an_expired_client_is_replaced_and_the_old_one_closed(self) -> None:
        factory = _Factory()

        async def _use(client):
            return id(client)

        first = await session.run_with_trader("w1", factory=factory, action=_use, ttl_s=0)
        second = await session.run_with_trader("w1", factory=factory, action=_use, ttl_s=0)
        assert first != second
        assert len(factory.built) == 2
        assert factory.built[0].closed is True

    @pytest.mark.asyncio
    async def test_a_failed_action_discards_the_client_it_failed_on(self) -> None:
        # There is no way to tell a venue rejection from a half-consumed
        # connection at this layer, so the client is dropped either way.
        factory = _Factory()

        async def _boom(_client):
            raise RuntimeError("transport died mid-order")

        async def _ok(client):
            return id(client)

        with pytest.raises(RuntimeError, match="transport died"):
            await session.run_with_trader("w1", factory=factory, action=_boom, ttl_s=1000)
        assert factory.built[0].closed is True
        await session.run_with_trader("w1", factory=factory, action=_ok, ttl_s=1000)
        assert len(factory.built) == 2

    @pytest.mark.asyncio
    async def test_shutdown_closes_every_pooled_client(self) -> None:
        factory = _Factory()

        async def _use(_client):
            return None

        await session.run_with_trader("w1", factory=factory, action=_use, ttl_s=1000)
        assert session.pooled_wallet_count() == 1
        session.shutdown()
        assert session.pooled_wallet_count() == 0
        assert factory.built[0].closed is True


class TestOffLoop:
    @pytest.mark.asyncio
    async def test_the_action_runs_on_another_thread_than_the_caller(self) -> None:
        # The reason this module exists. ``PrivySigner`` signs with a blocking
        # synchronous request, so running it on the API loop stalls every other
        # request in the process for the duration.
        factory = _Factory()
        caller = threading.get_ident()

        async def _where(_client):
            return threading.get_ident()

        ran_on = await session.run_with_trader(
            "w1", factory=factory, action=_where, ttl_s=1000
        )
        assert ran_on != caller

    @pytest.mark.asyncio
    async def test_an_exception_crosses_the_loop_boundary_intact(self) -> None:
        factory = _Factory()

        class _Refused(Exception):
            pass

        async def _refuse(_client):
            raise _Refused("the venue said no")

        with pytest.raises(_Refused, match="the venue said no"):
            await session.run_with_trader(
                "w1", factory=factory, action=_refuse, ttl_s=1000
            )


class TestConcurrency:
    """The claim the optimization is for: owners no longer queue behind each other."""

    @pytest.mark.asyncio
    async def test_two_owners_orders_are_in_flight_at_the_same_time(self) -> None:
        # Each action blocks its own thread until the other arrives. If the two
        # wallets shared a loop — or if dispatch went through the caller's loop
        # — the first would block and the second would never start, and the
        # barrier would break instead of releasing.
        left, right = _keys_on_distinct_shards()
        factory = _Factory()
        barrier = threading.Barrier(2)

        async def _rendezvous(_client):
            return barrier.wait(timeout=2.0)

        results = await asyncio.gather(
            session.run_with_trader(left, factory=factory, action=_rendezvous, ttl_s=1000),
            session.run_with_trader(right, factory=factory, action=_rendezvous, ttl_s=1000),
        )
        assert sorted(results) == [0, 1]

    @pytest.mark.asyncio
    async def test_exclusive_work_on_one_wallet_never_interleaves(self) -> None:
        # Gasless relayer batches carry a nonce, so two of an owner's agents
        # must not have one open at once. Same wallet, exclusive: the second
        # waits, so the observed order is strictly paired.
        factory = _Factory()
        trace: list[str] = []

        async def _slow(_client):
            trace.append("enter")
            await asyncio.sleep(0)
            trace.append("exit")

        await asyncio.gather(
            session.run_with_trader(
                "w1", factory=factory, action=_slow, exclusive=True, ttl_s=1000
            ),
            session.run_with_trader(
                "w1", factory=factory, action=_slow, exclusive=True, ttl_s=1000
            ),
        )
        assert trace == ["enter", "exit", "enter", "exit"]


class TestInvalidate:
    @pytest.mark.asyncio
    async def test_invalidating_an_unpooled_wallet_is_harmless(self) -> None:
        # Called from paths that do not know whether a client was ever built.
        assert session.invalidate("never-pooled") is None
