"""find_markets retrieval, driven against a scripted Predexon.

The one fake is the REST getter every Predexon read goes through
(``vendors.predexon.client._predexon_rest_get``), so the candidate race, the
umbrella refinement, the unified-search fallback, the discovery cache and the
envelope are all production code. Time is a virtual event-loop clock:
deadlines fire in order and at once, and no test sleeps or reads a clock.
"""
from __future__ import annotations

import asyncio
from typing import Any

import pytest

from vendors.predexon import client as predexon
from vendors.predexon import tools
from vendors.predexon.client import PredexonAPIError

KEYSET = "/v2/polymarket/markets/keyset"
UNIFIED = "/v2/polymarket/search"
# A scripted request that never answers until it is cancelled.
HANG = object()


class _VirtualClockLoop(asyncio.SelectorEventLoop):
    """Event-loop time that moves only when every task is blocked.

    The loop asks its selector to wait until the next timer is due; instead of
    waiting, the clock jumps there. A 6 s deadline costs nothing real, and the
    time a coroutine returns at is exact.
    """

    def __init__(self) -> None:
        super().__init__()
        self._virtual_now = 0.0
        poll = self._selector.select

        def select(timeout: float | None = None) -> Any:
            if timeout is None:
                raise RuntimeError("virtual clock: every task is blocked and no timer is due")
            self._virtual_now += timeout
            return poll(0)

        self._selector.select = select  # type: ignore[method-assign]

    def time(self) -> float:
        return self._virtual_now


def _run(coro: Any) -> Any:
    with asyncio.Runner(loop_factory=_VirtualClockLoop) as runner:
        return runner.run(coro)


async def _timed(coro: Any) -> tuple[Any, float]:
    """The coroutine's result and the virtual time it returned at."""
    result = await coro
    return result, asyncio.get_running_loop().time()


class _Predexon:
    """Scripted ``_predexon_rest_get``: one answer per (path, search, tags).

    An unscripted request finds nothing. Every request is recorded, so a test
    can count what actually reached the vendor.
    """

    def __init__(self) -> None:
        self.requests: list[tuple[str, str, tuple[str, ...]]] = []
        self._answers: dict[tuple[str, str, tuple[str, ...]], Any] = {}

    def on(self, path: str, search: str, answer: Any, *, tags: tuple[str, ...] = ()) -> None:
        self._answers[(path, search, tags)] = answer

    async def get(self, path: str, *, params: dict[str, Any] | None = None) -> Any:
        params = params or {}
        key = (path, str(params.get("search") or params.get("q") or ""), tuple(params.get("tags") or ()))
        self.requests.append(key)
        answer = self._answers.get(key, {"markets": []})
        if answer is HANG:
            await asyncio.Event().wait()
        if isinstance(answer, BaseException):
            raise answer
        return answer


def _raw(digit: str, title: str, *, tags: tuple[str, ...] = ()) -> dict[str, Any]:
    """One market as Predexon's keyset endpoint returns it."""
    return {
        "condition_id": "0x" + digit * 64,
        "title": title,
        "status": "open",
        "tags": list(tags),
        "rolling_metrics": {"volume_1d": 1_000.0},
    }


def _cid(digit: str) -> str:
    return "0x" + digit * 64


def _cids(rows: list[dict[str, Any]]) -> list[str]:
    return [row["conditionId"] for row in rows]


def _upstream_503() -> PredexonAPIError:
    return PredexonAPIError(
        "Predexon REST /v2/polymarket/markets/keyset failed (503)",
        failure_class="upstream",
        status_code=503,
    )


@pytest.fixture
def vendor(monkeypatch: pytest.MonkeyPatch) -> _Predexon:
    scripted = _Predexon()
    monkeypatch.setattr(predexon, "_predexon_rest_get", scripted.get)
    predexon.clear_predexon_response_cache()
    tools._find_markets_inflight.clear()
    yield scripted
    predexon.clear_predexon_response_cache()
    tools._find_markets_inflight.clear()


@pytest.mark.parametrize(
    ("refinement", "reason"),
    [(_upstream_503(), "refinement_failed"), (HANG, "refinement_timeout")],
    ids=["refinement_raises", "refinement_overruns"],
)
def test_a_failed_or_overrun_refinement_keeps_the_initial_sample_marked_partial(
    vendor: _Predexon, refinement: Any, reason: str
) -> None:
    """The umbrella-scoped retry only sharpens an answer already in hand; it
    used to take the literal sample down with it and return nothing."""
    sample = [_raw(d, f"Zepbound approval {d}?", tags=("Economy",)) for d in "123"]
    vendor.on(KEYSET, "zepbound", {"markets": sample})
    vendor.on(KEYSET, "zepbound", refinement, tags=("Economy",))

    result = _run(tools.find_markets(query="zepbound"))

    assert (result["success"], result["status"], result["reason"]) == (True, "partial", reason)
    assert _cids(result["data"]) == [_cid("1"), _cid("2"), _cid("3")]


def test_every_candidate_failing_is_an_error_with_its_class_not_an_empty_success(
    vendor: _Predexon,
) -> None:
    """Each keyset candidate answers 503. An empty fallback cannot stand in for
    a primary search that never answered."""
    for candidate in ("fed rate cut", "fed rate", "cut"):
        vendor.on(KEYSET, candidate, _upstream_503())

    result = _run(tools.find_markets(query="fed rate cut"))

    assert (
        result["success"],
        result["status"],
        result["code"],
        result["retryable"],
        result["data"],
    ) == (False, "error", "upstream", True, None)


def test_the_soft_deadline_returns_the_most_specific_landed_result(vendor: _Predexon) -> None:
    """At 3 s the narrowest candidate still running is cut, and the narrowest
    one that landed wins over a broader one — not the hard deadline at 6 s."""
    vendor.on(KEYSET, "fed rate cut", HANG)
    vendor.on(KEYSET, "fed rate", {"markets": [_raw("b", "Fed rate decision in July?")]})
    vendor.on(KEYSET, "cut", {"markets": [_raw("c", "Will OPEC cut output?")]})

    result, returned_at = _run(_timed(tools.find_markets(query="fed rate cut")))

    assert returned_at == 3.0
    assert (result["success"], result["status"], result["reason"]) == (
        True,
        "partial",
        "narrower_pending",
    )
    assert _cids(result["data"]) == [_cid("b")]


def test_identical_concurrent_calls_make_one_upstream_request(vendor: _Predexon) -> None:
    """A wake burst asks the same question from many agents at once."""
    vendor.on(KEYSET, "zepbound", {"markets": [_raw("1", "Zepbound approval?")]})

    async def burst() -> list[dict[str, Any]]:
        return list(
            await asyncio.gather(
                tools.find_markets(query="zepbound"),
                tools.find_markets(query="  Zepbound "),
            )
        )

    first, second = _run(burst())

    assert vendor.requests == [(KEYSET, "zepbound", ())]
    assert _cids(first["data"]) == _cids(second["data"]) == [_cid("1")]


def test_a_repeat_search_within_the_discovery_ttl_reuses_the_response(vendor: _Predexon) -> None:
    """Discovery reads are cached for 30 s, so the next agent's identical
    search after the first one finished does not reach the vendor again."""
    vendor.on(KEYSET, "zepbound", {"markets": [_raw("1", "Zepbound approval?")]})

    async def twice() -> tuple[dict[str, Any], dict[str, Any]]:
        first = await tools.find_markets(query="zepbound")
        return first, await tools.find_markets(query="zepbound")

    first, second = _run(twice())

    assert vendor.requests == [(KEYSET, "zepbound", ())]
    assert first["data"] == second["data"]


def test_the_response_cache_drops_the_least_recently_used_entry_past_its_cap(
    vendor: _Predexon, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(predexon, "_RESPONSE_CACHE_MAX_ENTRIES", 2)

    async def reads() -> None:
        for search in ("alpha", "beta", "gamma", "alpha"):
            await predexon.polymarket_markets_keyset(search=search, cache_ttl_s=30.0)

    _run(reads())

    assert [search for _path, search, _tags in vendor.requests] == [
        "alpha",
        "beta",
        "gamma",
        "alpha",
    ]
    assert len(predexon._predexon_response_cache) == 2


def test_an_empty_keyset_wave_then_a_stalled_fallback_is_a_timeout_not_an_empty_success(
    vendor: _Predexon,
) -> None:
    """Every keyset candidate came back empty, so the fallback started at once;
    it never answered. The old path returned ``success: true, data: []`` —
    read downstream as "no such market"."""
    vendor.on(UNIFIED, "zepbound", HANG)

    result, returned_at = _run(_timed(tools.find_markets(query="zepbound")))

    # At the search deadline (10s: one under the server's 11s heavy band).
    assert returned_at == 10.0
    assert (
        result["success"],
        result["status"],
        result["code"],
        result["retryable"],
        result["reason"],
    ) == (False, "timeout", "timeout", True, "fallback_timeout")
    assert "partial_data" not in result


def test_a_search_deadline_past_the_servers_was_cut_to_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    # FIND_MARKETS_DEADLINE_S=12 shipped to Unified MCP, whose heavy band cut at
    # 7 s (now 11 s): every search that ran long came back as an empty timeout.
    # Whatever the env says, the search stops one second under the server.
    monkeypatch.setenv("FIND_MARKETS_DEADLINE_S", "12")
    monkeypatch.delenv("MCP_SERVER_TIMEOUT_HEAVY_S", raising=False)
    assert tools.find_markets_deadline_s() == 10.0
    monkeypatch.setenv("FIND_MARKETS_DEADLINE_S", "4")
    assert tools.find_markets_deadline_s() == 4.0


def test_an_endpoint_the_plan_refuses_kept_spending_the_keys_rate_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import httpx  # inside the test: module-scope network imports are banned

    sent: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request.url.path)
        return httpx.Response(403, json={"error": "access_denied", "message": "API key tier does not allow this endpoint"})

    async def scripted_client() -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(handler))

    monkeypatch.setenv("PREDEXON_API_KEY", "test-key")
    monkeypatch.setattr(predexon, "_shared_predexon_client", scripted_client)
    predexon.clear_predexon_response_cache()

    async def twice() -> list[str]:
        failures = []
        for cid in ("0x" + "1" * 64, "0x" + "2" * 64):
            with pytest.raises(PredexonAPIError) as caught:
                await predexon.get_polymarket_smart_money(cid)
            failures.append(caught.value.failure_class)
        return failures

    try:
        assert _run(twice()) == ["auth", "auth"]
    finally:
        predexon.clear_predexon_response_cache()
    assert len(sent) == 1


def test_slow_smart_activity_feed_returned_an_error_not_public_holdings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Predexon timeout falls back to what the month's top wallets hold on
    Polymarket, the same as a plan refusal does."""
    from vendors.polymarket import smart as polymarket_smart

    async def overran(**_kwargs: Any) -> dict[str, Any]:
        raise PredexonAPIError(
            "Predexon REST /v2/polymarket/markets/smart-activity failed",
            failure_class="timeout",
        )

    async def public(*, limit: int) -> list[dict[str, Any]]:
        return [{"condition_id": _cid("e"), "title": "Fed cut in July?", "smart_wallet_count": 3}]

    monkeypatch.setattr(tools, "get_polymarket_smart_activity", overran)
    monkeypatch.setattr(polymarket_smart, "smart_activity", public)

    result = _run(tools.scan_smart_activity())

    assert result["success"] is True
    assert result["data"]["source"] == "polymarket_public"
    assert [row["condition_id"] for row in result["data"]["markets"]] == [_cid("e")]


def test_an_unreadable_public_leaderboard_is_an_error_not_an_empty_scan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Predexon timed out and every public leaderboard page failed (HTTP 410):
    the scan said ``complete`` with zero markets, read as "no smart money"."""
    from vendors.polymarket import smart as polymarket_smart

    async def overran(**_kwargs: Any) -> dict[str, Any]:
        raise PredexonAPIError(
            "Predexon REST /v2/polymarket/markets/smart-activity failed",
            failure_class="timeout",
        )

    async def no_board() -> dict[str, Any]:
        return {}

    polymarket_smart.clear_cache()
    monkeypatch.setattr(tools, "get_polymarket_smart_activity", overran)
    monkeypatch.setattr(polymarket_smart, "leaderboard", no_board)

    result = _run(tools.scan_smart_activity(window="7d"))

    assert (result["success"], result["status"]) == (False, "timeout")


def test_a_public_fallback_scan_names_the_window_it_actually_served(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vendors.polymarket import smart as polymarket_smart

    async def overran(**_kwargs: Any) -> dict[str, Any]:
        raise PredexonAPIError("slow", failure_class="timeout")

    async def public(*, limit: int) -> list[dict[str, Any]]:
        return [{"condition_id": _cid("e"), "title": "Fed cut in July?", "smart_wallet_count": 3}]

    monkeypatch.setattr(tools, "get_polymarket_smart_activity", overran)
    monkeypatch.setattr(polymarket_smart, "smart_activity", public)

    data = _run(tools.scan_smart_activity(window="7d"))["data"]

    assert (data["window"], data["requested_window"]) == ("month", "7d")
    assert "month window" in data["note"]


def test_a_wallet_overview_with_a_failed_sub_fetch_is_partial_and_names_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def detail(wallet: str, **_kwargs: Any) -> dict[str, Any]:
        return {
            "identity": {"address": wallet},
            "wallet_cluster": None,
            "partial_errors": ["positions unavailable", "wallet cluster unavailable"],
        }

    monkeypatch.setattr(tools, "fetch_wallet_detail", detail)

    result = _run(tools.get_wallet_overview(address="0x" + "ab" * 20, include_cluster=True))

    assert (result["success"], result["status"], result["code"]) == (True, "partial", "partial_data")
    assert "wallet cluster unavailable" in result["reason"]
    assert result["data"]["wallet_cluster"] is None
