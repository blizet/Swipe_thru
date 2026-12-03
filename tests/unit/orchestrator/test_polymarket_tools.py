"""Offline coverage for Predexon agent-tool composites and cache boundaries."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from vendors.predexon import client as predexon, wallet_tools
from orchestrator.loop import toolplan
from orchestrator.mcp.tool_observations import format_observation

from tests.unit.orchestrator.conftest import make_wake_state

from orchestrator.loop.state import MemoryContext

from orchestrator.loop.state import WakeTrails


def _run(coro):
    return asyncio.run(coro)


def _market(*, condition_id: str = "0x" + "a" * 64) -> dict:
    return {
        "condition_id": condition_id,
        "title": "Will the Fed cut rates in July?",
        "market_slug": "fed-cut-july",
        "status": "open",
        "liquidity_usd": 80_000,
        "total_volume_usd": 1_000_000,
        "rolling_metrics": {"volume_1d": 125_000, "oi_change_1d": 10_000},
        "outcomes": [
            {"label": "Yes", "price": 0.62},
            {"label": "No", "price": 0.38},
        ],
    }


def test_partition_background_calls_isolates_websearch() -> None:
    """Only websearch is detached from the blocking tool wave."""
    blocking, background = toolplan.partition_background_calls(
        [
            {"tool": "find_markets", "arguments": {"query": "hormuz"}},
            {"tool": "websearch", "arguments": {"query": "brent"}},
            {"tool": "get_market_snapshot", "arguments": {"condition_id": "0x1"}},
        ]
    )
    assert [c["tool"] for c in blocking] == ["find_markets", "get_market_snapshot"]
    assert [c["tool"] for c in background] == ["websearch"]


def test_smart_activity_cache_coalesces_identical_calls(monkeypatch) -> None:
    predexon.clear_predexon_response_cache()
    calls: list[tuple[str, dict]] = []

    async def fake_get(path: str, *, params=None):
        calls.append((path, dict(params or {})))
        await asyncio.sleep(0)
        return {"markets": []}

    monkeypatch.setattr(predexon, "_predexon_rest_get", fake_get)

    async def run_two():
        return await asyncio.gather(
            predexon.get_polymarket_smart_activity(
                window="7d", min_realized_pnl=10_000
            ),
            predexon.get_polymarket_smart_activity(
                window="7d", min_realized_pnl=10_000
            ),
        )

    first, second = _run(run_two())
    assert first == second == {"markets": []}
    assert len(calls) == 1
    assert calls[0][0] == "/v2/polymarket/markets/smart-activity"
    assert calls[0][1]["min_realized_pnl"] == 10_000


def test_event_bundle_client_uses_open_nested_event_request(monkeypatch) -> None:
    calls: list[tuple[str, dict]] = []

    async def fake_get(path: str, *, params=None):
        calls.append((path, dict(params or {})))
        return {"events": []}

    monkeypatch.setattr(predexon, "_predexon_rest_get", fake_get)
    payload = _run(
        predexon.get_polymarket_event_bundles(
            query="Fed decision",
            limit=3,
            markets_per_event=12,
        )
    )

    assert payload == {"events": []}
    assert calls == [
        (
            "/v2/polymarket/events/keyset",
            {
                "status": "open",
                "sort": "volume_1d",
                "limit": 3,
                "include_markets": "true",
                "markets_per_event": 12,
                "search": "Fed decision",
            },
        )
    ]


def test_wallet_cluster_does_not_cache_compute_pending_response(monkeypatch) -> None:
    predexon.clear_predexon_response_cache()
    address = "0x" + "2" * 40
    responses = [
        {"status": "compute_pending", "retry_after_seconds": 60},
        {"seed": address, "siblings": []},
    ]

    async def fake_get(path: str, *, params=None):
        assert path == f"/v2/polymarket/wallet/{address}/cluster"
        assert params == {"min_confidence": 70, "limit": 50}
        return responses.pop(0)

    monkeypatch.setattr(predexon, "_predexon_rest_get", fake_get)

    assert _run(predexon.get_polymarket_wallet_cluster(address))["status"] == "compute_pending"
    assert _run(predexon.get_polymarket_wallet_cluster(address)) == {
        "seed": address,
        "siblings": [],
    }


def test_snapshot_metrics_adds_price_and_open_interest_deltas(monkeypatch) -> None:
    async def fake_candles(*args, **kwargs):
        return {
            "candlesticks": [
                {"price": {"open": 0.40, "close": 0.42}},
                {"price": {"open": 0.42, "close": 0.46}},
            ]
        }

    monkeypatch.setattr(predexon, "get_polymarket_candlesticks", fake_candles)
    enriched = _run(
        predexon.enrich_market_snapshot_metrics(
            {
                "conditionId": "0x" + "b" * 64,
                "rollingMetrics": {"oi_change_1d": 15_000},
            },
            "0x" + "b" * 64,
        )
    )

    assert enriched["priceChange1d"] == pytest.approx(0.06)
    assert enriched["priceChange1dPct"] == pytest.approx(0.15)
    assert enriched["openInterestChange1d"] == 15_000


def test_event_observation_retains_child_market_ids() -> None:
    cid = "0x" + "c" * 64
    observation = format_observation(
        tool_name="get_event_bundle",
        success=True,
        data={
            "events": [
                {
                    "event_slug": "fed-decision-july",
                    "title": "Federal Reserve decision in July",
                    "markets": [
                        {
                            "conditionId": cid,
                            "question": "Will the Fed cut rates in July?",
                            "slug": "fed-cut-july",
                            "outcomes": ["Yes", "No"],
                            "outcomePrices": [0.62, 0.38],
                        }
                    ],
                }
            ]
        },
        arguments={"query": "Fed decision"},
    )

    assert observation["condition_ids"] == [cid]
    assert observation["salient"]["events"][0]["markets"][0]["condition_id"] == cid
    registry = {"condition_id": set(), "slug": set(), "tweet_id": set(), "graph_id": set()}
    toolplan.register_ids(registry, observation)
    assert registry["condition_id"] == {cid}


def test_event_slug_lookup_is_not_rewritten_as_a_keyword_query() -> None:
    assert toolplan.prepare_arguments(
        "get_event_bundle",
        {"event_slug": "fed-decision-july"},
        wake_text="A long unrelated headline that should not become a query",
    ) == {"event_slug": "fed-decision-july"}


def test_wallet_overview_can_include_compact_cluster_evidence(monkeypatch) -> None:
    address = "0x" + "f" * 40

    async def fake_profile(_address):
        return {"metrics": {}, "trading_styles": {"primary_style": "ACTIVE_TRADER"}}

    async def fake_positions(_address, **kwargs):
        return {"positions": []}

    async def fake_activity(_address, **kwargs):
        return {"activities": []}

    async def fake_identities(_addresses):
        return {"profiles": {}}

    async def fake_cluster(_address):
        return {
            "cluster_id": "cluster-1",
            "wallets": [{"address": address}, {"wallet": "0x" + "1" * 40}],
        }

    monkeypatch.setattr(wallet_tools, "get_polymarket_wallet_profile", fake_profile)
    monkeypatch.setattr(wallet_tools, "get_polymarket_all_positions_paginated", fake_positions)
    monkeypatch.setattr(wallet_tools, "get_polymarket_activity", fake_activity)
    monkeypatch.setattr(wallet_tools, "get_polymarket_wallet_identities", fake_identities)
    monkeypatch.setattr(wallet_tools, "get_polymarket_wallet_cluster", fake_cluster)

    payload = _run(
        wallet_tools.fetch_wallet_detail(
            address,
            include_cluster=True,
        )
    )

    assert payload["wallet_cluster"] == {
        "cluster_id": "cluster-1",
        "member_count": 2,
        "members": [{"address": address}, {"address": "0x" + "1" * 40}],
    }


def test_scan_smart_activity_provider_enforces_default_threshold(monkeypatch) -> None:
    from vendors.predexon import tools
    seen: dict = {}

    async def fake_scan(**kwargs):
        seen.update(kwargs)
        return {
            "smart_wallet_criteria": {"min_realized_pnl": kwargs["min_realized_pnl"]},
            "markets": [
                {
                    "condition_id": "0x" + "d" * 64,
                    "title": "Will the Fed cut rates in July?",
                    "market_slug": "fed-cut-july",
                    "smart_wallet_count": 8,
                    "smart_volume": 50_000,
                    "net_buyers_pct": 0.7,
                }
            ],
            "pagination": {"has_more": False},
        }

    monkeypatch.setattr(tools, "get_polymarket_smart_activity", fake_scan)
    result = _run(tools.scan_smart_activity())

    assert result["success"] is True
    assert seen["status"] == "open"
    assert seen["window"] == "7d"
    assert seen["min_realized_pnl"] == 10_000
    assert result["data"]["markets"][0]["condition_id"] == "0x" + "d" * 64


def test_event_bundle_provider_normalizes_child_markets(monkeypatch) -> None:
    from vendors.predexon import tools
    cid = "0x" + "e" * 64

    async def fake_events(**kwargs):
        assert kwargs["query"] == "Fed decision"
        return {
            "events": [
                {
                    "id": "event-1",
                    "slug": "fed-decision-july",
                    "title": "Federal Reserve decision in July",
                    "category": "Economy",
                    "status": "open",
                    "markets": [_market(condition_id=cid)],
                }
            ],
            "pagination": {"has_more": False},
        }

    monkeypatch.setattr(tools, "get_polymarket_event_bundles", fake_events)
    result = _run(tools.get_event_bundle(query="Fed decision"))

    assert result["success"] is True
    event = result["data"]["events"][0]
    assert event["event_slug"] == "fed-decision-july"
    assert event["markets"][0]["conditionId"] == cid


def _card(digit: str, question: str, volume_1d: float = 1_000) -> dict:
    return {
        "conditionId": "0x" + digit * 64,
        "question": question,
        "tagsList": [],
        "rollingMetrics": {"volume_1d": volume_1d},
    }


def test_find_markets_does_not_forward_relevance_sort_to_predexon(monkeypatch) -> None:
    """Every keyset request and the returned rows are ordered by 24h volume,
    whatever sort the caller names. ``relevance`` made Predexon take 4-5s per
    multi-word search, past every deadline, so 3-4 word queries came back empty."""
    from vendors.predexon import tools
    quiet = _card("1", "US x Iran ceasefire continues through October 31?", volume_1d=1_000)
    busy = _card("2", "US x Iran ceasefire continues through September 30?", volume_1d=90_000)
    sorts: list[str] = []

    async def keyset(**kwargs):
        sorts.append(kwargs["sort"])
        return [quiet, busy] if kwargs["search"] == "iran ceasefire" else []

    monkeypatch.setattr(tools, "fetch_normalized_polymarket_keyset", keyset)
    result = _run(tools.find_markets(query="iran ceasefire", sort="relevance"))

    assert set(sorts) == {"volume_1d"}
    assert [row["conditionId"] for row in result["data"]] == [
        busy["conditionId"],
        quiet["conditionId"],
    ]


def test_a_four_word_query_does_not_skip_its_last_word(monkeypatch) -> None:
    """All four candidates of a 4-word query reach Predexon, most specific first."""
    from vendors.predexon import tools
    hit = _card("3", "Will Zepbound be approved for sleep apnea?")
    searched: list[str] = []

    async def keyset(**kwargs):
        searched.append(kwargs["search"])
        return [hit] if kwargs["search"] == "zepbound" else []

    async def unified(*_args, **_kwargs):
        return {}

    monkeypatch.setattr(tools, "fetch_normalized_polymarket_keyset", keyset)
    monkeypatch.setattr(tools, "polymarket_unified_search", unified)
    result = _run(tools.find_markets(query="eli lilly weight zepbound"))

    assert searched == [
        "eli lilly weight zepbound",
        "eli lilly weight",
        "eli lilly",
        "zepbound",
    ]
    assert result["data"] == [hit]


def test_find_markets_does_not_wait_on_a_broader_candidate_once_a_specific_one_hits(
    monkeypatch,
) -> None:
    """The most specific non-empty candidate returns while a broader one is
    still in flight. The tool deadline is pushed out so only an early return
    can beat the harness guard."""
    from vendors.predexon import tools
    hit = _card("4", "US x Iran ceasefire continues through September 30?")

    async def keyset(**kwargs):
        if kwargs["search"] == "iran ceasefire":
            return [hit]
        await asyncio.Event().wait()

    monkeypatch.setattr(tools, "fetch_normalized_polymarket_keyset", keyset)
    monkeypatch.setattr(tools, "_FIND_MARKETS_DEADLINE_S", 3600.0)
    result = _run(asyncio.wait_for(tools.find_markets(query="iran ceasefire"), timeout=0.5))

    assert result["data"] == [hit]


def test_find_markets_does_not_drop_a_landed_candidate_at_the_deadline(monkeypatch) -> None:
    """When the most specific candidate outlives the deadline, the broader
    result already in hand travels as ``partial_data`` on a timeout failure:
    kept, but neither an empty success nor mistaken for a complete one."""
    from vendors.predexon import tools
    broader = _card("5", "Russia x Ukraine ceasefire agreement by December 31, 2026?")

    async def keyset(**kwargs):
        if kwargs["search"] == "ceasefire":
            return [broader]
        await asyncio.Event().wait()

    monkeypatch.setattr(tools, "fetch_normalized_polymarket_keyset", keyset)
    monkeypatch.setattr(tools, "_FIND_MARKETS_DEADLINE_S", 0.02)
    result = _run(tools.find_markets(query="iran ceasefire"))

    assert (result["success"], result["status"], result["code"], result["retryable"]) == (
        False,
        "timeout",
        "timeout",
        True,
    )
    assert result["data"] is None
    assert result["partial_data"] == [broader]
    assert result["reason"] == "narrower_pending"


def test_websearch_timeout_observation_is_partial_not_empty_success() -> None:
    observation = format_observation(
        tool_name="websearch",
        success=False,
        data=None,
        error="tool timeout",
        arguments={"query": "brent"},
        partial=True,
    )
    assert observation["success"] is False
    assert observation["evidence_class"] == "unavailable"
    assert observation["salient"]["status"] == "timeout"
    assert observation["salient"]["partial"] is True
    assert observation["salient"]["query"] == "brent"


def test_normalize_query_collapses_wording_but_not_intent() -> None:
    """Rewording is not a new question; a different noun is."""
    variants = [
        "Iceland EU referendum poll",
        "Iceland EU referendum polling",
        "Iceland EU referendum polls",
        "referendum POLLS iceland eu",
    ]
    assert {toolplan.normalize_query(v) for v in variants} == {
        "eu iceland poll referendum"
    }
    assert toolplan.normalize_query(
        "Iceland EU referendum turnout"
    ) != toolplan.normalize_query("Iceland EU referendum poll")


def test_call_key_treats_reworded_and_relimited_searches_as_one_fetch() -> None:
    """Wake-wide dedupe keys on the question asked, not the bytes sent."""
    assert toolplan.call_key("websearch", {"query": "Brent crude", "limit": 5}) == (
        toolplan.call_key("websearch", {"query": "brent  CRUDE", "limit": 20})
    )
    assert toolplan.call_key(
        "websearch", {"queries": ["Yemen strike", "Brent range"]}
    ) == toolplan.call_key("websearch", {"queries": ["brent  range", "yemen strikes"]})
    assert toolplan.call_key("websearch", {"query": "Brent crude"}) != (
        toolplan.call_key("websearch", {"query": "Brent supply"})
    )


def test_find_markets_call_key_keeps_word_order() -> None:
    """Predexon's search is a literal, in-order title match, so a reordered
    query is a different question upstream; only case and spacing are not."""
    assert toolplan.call_key("find_markets", {"query": "Iran  Ceasefire", "limit": 40}) == (
        'find_markets:{"query": "iran ceasefire"}'
    )
    assert toolplan.call_key("find_markets", {"query": "ceasefire iran"}) == (
        'find_markets:{"query": "ceasefire iran"}'
    )


def test_memory_search_depth_is_clamped_and_defaulted_before_dedupe() -> None:
    """A memory search keys on the depth it actually runs at: an omitted depth is
    the default, and a depth past the limit is the limit."""

    def key(**arguments) -> str:
        return toolplan.call_key("search_memory_graph", {"query": "tariff headlines", **arguments})

    assert key() == key(depth=2)
    assert key(depth=9) == key(depth=3)
    assert key(depth=0) == key(depth=1)
    assert key(depth=1) != key(depth=2)


def test_a_memory_search_without_graph_id_searched_the_personal_graph_not_the_bound_one() -> None:
    """With no graph_id the search went to the raw user id — a personal graph the
    agent never placed in its memory manifest, and empty on every audited
    contradiction check. It now searches the bound graph."""
    from orchestrator.mcp.memory_tools import call_memory_tool, resolve_memory_bindings
    from tests.unit.orchestrator.conftest import MEMORY_ZEP_USER, FakeZep, memory_config

    zep = FakeZep()
    config = memory_config()
    result = asyncio.run(
        call_memory_tool(
            "search_memory_graph",
            {"query": "tariff headlines"},
            zep=zep,
            config=config,
            bindings=resolve_memory_bindings(config),
        )
    )

    assert result["success"] is True
    assert result["data"]["graph_id"] == "g-1"
    assert {user for user, _scope, _query in zep.searched} == {MEMORY_ZEP_USER}


def test_memory_search_expands_two_hops_but_never_through_the_user_node(frozen_time_cap) -> None:
    """From a "tariff" match the search reaches one more fact per hop, out to its
    depth — and never the bitcoin fact, whose only link is the operator's own node."""
    from orchestrator.loop import memory
    from orchestrator.loop.state import WakeState
    from orchestrator.mcp.memory_tools import call_memory_tool, resolve_memory_bindings
    from tests.unit.orchestrator.conftest import FakeZep, memory_config

    zep = FakeZep()
    config = memory_config()
    bindings = resolve_memory_bindings(config)
    snapshot = asyncio.run(
        memory.load_operator_memory(
            WakeState(config=config, zep=zep, time_cap=frozen_time_cap, memory=MemoryContext(bindings=bindings))
        )
    )

    def search(depth: int) -> str:
        result = asyncio.run(
            call_memory_tool(
                "search_memory_graph",
                {"query": "tariff", "depth": depth},
                zep=zep,
                config=config,
                bindings=bindings,
                memory=snapshot,
            )
        )
        return result["data"]["block"]

    one, two = search(1), search(2)
    assert "[f-bbbb0002]" in one and "[f-bbbb0003]" not in one
    assert "[f-bbbb0003]" in two and "[f-bbbb0004]" not in two
    assert "[f-bbbb0005]" not in two


def _timed_out_find_markets(**extra) -> dict:
    """A find_markets deadline hit as Unified MCP now sends it."""
    return {
        "tool": "find_markets",
        "success": False,
        "status": "timeout",
        "data": None,
        "error": "tool deadline exceeded",
        "code": "timeout",
        "retryable": True,
        "_tool": "find_markets",
        "_arguments": {"query": "fed cut"},
        "_skip_reason": "",
        **extra,
    }


def test_a_timeout_envelope_is_ingested_as_partial_evidence_not_as_complete() -> None:
    """Rows that landed before the deadline are kept and groundable, but the
    call is a timeout and its evidence is partial — never a complete answer."""
    from orchestrator.loop.executor import _ingest
    from orchestrator.loop.state import PassRecord, WakeState

    cid = "0x" + "e" * 64
    state = WakeState()
    state.trails.id_registry = _registry()
    row = {"conditionId": cid, "question": "Will the Fed cut rates in July?", "slug": "fed-cut-july"}

    _ingest(
        state,
        PassRecord(round_no=1),
        [_timed_out_find_markets(partial_data=[row], reason="narrower_pending")],
    )

    item = state.evidence.items[-1]
    assert (item.success, item.status, item.condition_ids) == (False, "timeout", [cid])
    assert item.salient["partial"] is True
    assert cid in item.full_text
    assert state.trails.tool_trail[-1]["status"] == "timeout"
    assert cid in state.trails.id_registry["condition_id"]


def test_memory_search_hits_reach_the_trace_but_never_the_model_evidence() -> None:
    """The structured Zep hits ride beside ``data`` for the trace UI only; the
    model reads ``data``, whose block already holds every hit."""
    from orchestrator.loop.executor import _ingest
    from orchestrator.loop.state import PassRecord, WakeState

    state = WakeState()
    state.trails.id_registry = _registry()
    search = {"query": "reserve audit", "edges": [{"fact": "UI-ONLY-HIT"}], "nodes": []}

    _ingest(
        state,
        PassRecord(round_no=1),
        [
            {
                "_tool": "search_memory_graph",
                "_arguments": {"query": "reserve audit"},
                "tool": "search_memory_graph",
                "success": True,
                "data": {"query": "reserve audit", "block": "<focused_context/>", "edge_count": 1},
                "error": None,
                "memory_search": search,
            }
        ],
    )

    assert state.trails.tool_trail[-1]["memory_search"] == search
    assert "UI-ONLY-HIT" not in state.evidence.items[-1].full_text


def test_a_find_markets_timeout_does_not_disable_the_tool_for_the_wake() -> None:
    """The server's deadline text, "tool deadline exceeded", never matched the
    old timeout strings; ``code`` is what marks the failure transient."""
    from orchestrator.loop.executor import _ingest
    from orchestrator.loop.state import PassRecord, WakeState

    state = WakeState()
    state.trails.id_registry = _registry()

    _ingest(state, PassRecord(round_no=1), [_timed_out_find_markets()])

    assert state.trails.failures == {}


def test_two_different_empty_searches_are_not_duplicates() -> None:
    """Every empty find_markets answer was fingerprinted "find:", so each
    distinct empty search after the first was tagged duplicate_result — 26 of
    27 in one Outcome wake. Only a repeat of the same search is a duplicate."""
    from orchestrator.loop.executor import _ingest
    from orchestrator.loop.state import PassRecord, WakeState

    def empty(query: str) -> dict:
        return {
            "tool": "find_markets",
            "success": True,
            "status": "empty",
            "data": [],
            "error": None,
            "_tool": "find_markets",
            "_arguments": {"query": query, "venues": ["hyperliquid"]},
            "_skip_reason": "",
        }

    state = WakeState()
    state.trails.id_registry = _registry()
    _ingest(state, PassRecord(round_no=1), [empty("oil price"), empty("iran strike"), empty(" Oil  PRICE ")])

    assert [item.skip_reason for item in state.evidence.items] == ["", "", "duplicate_result"]


def test_an_empty_result_list_was_observed_as_one_blank_row() -> None:
    """An empty ``markets`` or ``results`` list read as falsy, so the envelope
    itself was observed as one row: a market with no id or question, a
    company with no name — on every tool that reads rows."""
    markets = format_observation(
        tool_name="find_markets", success=True, data={"markets": []}, arguments={"query": "hormuz"}
    )
    companies = format_observation(
        tool_name="search_companies", success=True, data={"results": []}, arguments={"keyword": "maersk"}
    )

    assert (markets["salient"]["markets"], companies["salient"]["rows_n"]) == ([], 0)


def test_batched_research_call_gets_no_invented_extra_question() -> None:
    """A ``queries`` batch carries no ``query``, so none may be fabricated."""
    assert toolplan.prepare_arguments(
        "websearch",
        {"queries": ["Yemen strike 2026", "yemen strike 2026", "   "]},
        wake_text="A long unrelated headline that should not become a query",
    ) == {"queries": ["Yemen strike 2026"]}


def test_queries_is_stripped_from_tools_whose_provider_rejects_it() -> None:
    """An unknown key fails the whole call, so it must not reach the provider."""
    assert toolplan.prepare_arguments(
        "find_markets",
        {"query": "iran hormuz tanker", "queries": ["a", "b"]},
    ) == {"query": "iran hormuz tanker"}


def test_batched_research_observation_is_labelled_by_its_questions() -> None:
    """A batch has no ``query``, so it must be labelled from ``queries``.

    Including a batch that per-question dedupe trimmed back down to one — the
    count is not what makes it a batch, the absent ``query`` key is.
    """
    for asked in (["Yemen strike", "Iceland referendum"], ["Yemen strike"]):
        observation = format_observation(
            tool_name="websearch",
            success=True,
            data={
                "query": "Yemen strike",
                "summary": "",
                "findings": [],
                "conflicts": [],
                "open_questions": [],
                "items": [
                    {
                        "title": "t",
                        "url": "https://idf.il/a",
                        "content": "strike confirmed overnight",
                        "source": "idf.il",
                        "published_date": "2026-07-01",
                    }
                ],
            },
            arguments={"queries": asked, "limit": 5},
        )
        salient = observation["salient"]
        assert salient["queries"] == asked
        assert "query" not in salient
        assert "findings" not in salient
        assert salient["items"][0]["content"] == "strike confirmed overnight"
        assert salient["items"][0]["published_date"] == "2026-07-01"


def test_websearch_observation_keeps_highlight_excerpt_and_published_date() -> None:
    """Exa excerpts must reach the orchestrator, not a synthesized summary."""
    observation = format_observation(
        tool_name="websearch",
        success=True,
        data={
            "query": "OPEC supply",
            "summary": "",
            "findings": [],
            "conflicts": [],
            "open_questions": [],
            "items": [
                {
                    "title": "OPEC held quota",
                    "url": "https://opec.org/press",
                    "content": "The conference kept output unchanged.",
                    "source": "opec.org",
                    "published_date": "2026-07-01T00:00:00.000Z",
                }
            ],
        },
        arguments={"query": "OPEC supply", "limit": 5},
    )
    assert observation["untrusted"] is True
    assert observation["evidence_class"] == "independent_corroboration"
    item = observation["salient"]["items"][0]
    assert item["content"] == "The conference kept output unchanged."
    assert item["published_date"] == "2026-07-01T00:00:00.000Z"
    assert observation["salient"]["query"] == "OPEC supply"
    assert "summary" not in observation["salient"]
    assert "findings" not in observation["salient"]


def _registry() -> dict[str, set[str]]:
    from orchestrator.loop.state import ID_BUCKETS

    return {bucket: set() for bucket in ID_BUCKETS}


def test_read_only_ingest_withholds_market_ids_and_keeps_wallets() -> None:
    """A stage that may look again must not be able to make a market enterable.

    Only the two market buckets are withheld: a wallet surfaced while verifying
    is still a legitimate handle for a later targeted request, and it cannot
    become a position on its own.
    """
    registry = _registry()
    observation = {
        "condition_ids": ["0xabc"],
        "salient": {
            "markets": [{"condition_id": "0xabc", "slug": "fed-cut"}],
            "holders": [{"address": "0xWALLET1"}],
        },
    }

    toolplan.register_ids(registry, observation, market_ids=False)

    assert registry["condition_id"] == set()
    assert registry["slug"] == set()
    assert registry["wallet"] == {"0xwallet1"}


def test_a_wallet_lookup_is_refused_until_a_tool_returned_that_address() -> None:
    """get_wallet_overview is a grounded follow-up whose address was checked
    against nothing, because no wallet bucket existed."""
    registry = _registry()

    assert toolplan.ungrounded_reason(
        "get_wallet_overview", {"address": "0x" + "9" * 40}, registry
    ).startswith("ungrounded_wallet")

    toolplan.register_ids(
        registry, {"salient": {"market_leaderboard": [{"address": "0x" + "9" * 40}]}}
    )

    assert (
        toolplan.ungrounded_reason(
            "get_wallet_overview", {"address": "0x" + "9" * 40}, registry
        )
        == ""
    )


def test_a_truncated_id_is_repaired_on_the_background_path_too(caplog) -> None:
    """The research launcher used its own copy of the prepare sequence, and that
    copy dropped the repair log — a repaired id on a websearch left no trace."""
    import logging

    from orchestrator.loop.executor import _prepare
    from orchestrator.loop.state import WakeState

    full = "0x" + "b" * 64
    state = WakeState()
    state.trails.id_registry = _registry()
    state.trails.id_registry["condition_id"].add(full)

    with caplog.at_level(logging.INFO, logger="orchestrator.loop.executor"):
        _tool, args, _key, skip = _prepare(
            state, {"tool": "get_market_snapshot", "arguments": {"condition_id": full[:24]}}
        )

    assert skip is None
    assert args["condition_id"] == full
    assert "repaired truncated id" in caplog.text


def test_force_dispatches_a_call_the_wake_wide_dedupe_would_reject() -> None:
    """Re-pricing is not a planner mistake. ``call_key`` is deterministic and
    ``seen_calls`` is wake-wide, so without force a second snapshot of the same
    market never leaves the process."""
    from orchestrator.loop.executor import _prepare
    from orchestrator.loop.state import WakeState

    cid = "0x" + "c" * 64
    state = WakeState()
    state.trails.id_registry = _registry()
    state.trails.id_registry["condition_id"].add(cid)
    call = {"tool": "get_market_snapshot", "arguments": {"condition_id": cid}}

    _tool, _args, key, first = _prepare(state, call)
    assert first is None
    state.trails.seen_calls.add(key)

    _tool, _args, _key, blocked = _prepare(state, call)
    assert blocked is not None and blocked["_skip_reason"] == "duplicate_call"

    _tool, _args, _key, forced = _prepare(state, call, force=True)
    assert forced is None


def test_force_does_not_waive_grounding() -> None:
    """A deliberate re-fetch may repeat a call; it may not invent a market."""
    from orchestrator.loop.executor import _prepare
    from orchestrator.loop.state import WakeState

    state = WakeState()
    state.trails.id_registry = _registry()

    _tool, _args, _key, skip = _prepare(
        state,
        {"tool": "get_market_snapshot", "arguments": {"condition_id": "0x" + "d" * 64}},
        force=True,
    )

    assert skip is not None and skip["_skip_reason"] == "ungrounded_id"


def test_market_context_view_flattens_smart_money_tool() -> None:
    """get_smart_money_context nests holders and the leaderboard; the modal reads lists."""
    from agents.predexon_mcp import market_context_view

    view = market_context_view(
        {
            "condition_id": "0xabc",
            "window": "all_time",
            "positioning": {"smart_wallet_count": 4, "net_buyers_pct": 0.75},
            "top_holders": {"holders": [{"address": "0x1", "display_name": "Ada"}]},
            "market_leaderboard": {"entries": [{"address": "0x2", "realized_pnl": 10}]},
        }
    )
    assert view["smart_money"]["smart_wallet_count"] == 4
    assert view["holders"][0]["display_name"] == "Ada"
    assert view["market_leaderboard"][0]["address"] == "0x2"


def test_desk_smart_money_is_fetched_with_the_control_plane_tool(monkeypatch) -> None:
    """The agent tool's 2s deadline returns tool timeout before Predexon answers.
    The desk calls cp_market_context and keeps the lists that tool already returns."""
    from agents import predexon_mcp

    seen: list[tuple[str, dict]] = []

    async def fake_tool(name: str, arguments: dict | None = None, *, timeout_s: float | None = None):
        del timeout_s
        seen.append((name, dict(arguments or {})))
        if (arguments or {}).get("window") == "7d":
            return {
                "success": True,
                "data": {
                    "holders": [{"address": "0x1"}],
                    "smart_money": {"smart_wallet_count": 2},
                    "market_leaderboard": [{"address": "0x2"}],
                },
            }
        return {
            "success": True,
            "data": {
                "positioning": {"smart_wallet_count": 9},
                "top_holders": {"holders": [{"address": "0x3"}]},
                "market_leaderboard": [{"address": "0x4"}],
            },
        }

    monkeypatch.setattr(predexon_mcp, "call_provider_tool", fake_tool)

    flat = _run(
        predexon_mcp.fetch_market_context(
            "0xabc", holders_limit=10, leaderboard_limit=10, window="7d"
        )
    )
    nested = _run(predexon_mcp.fetch_market_context("0xabc"))

    assert seen[0] == (
        "cp_market_context",
        {
            "condition_id": "0xabc",
            "holders_limit": 10,
            "leaderboard_limit": 10,
            "window": "7d",
        },
    )
    assert flat["holders"][0]["address"] == "0x1"
    assert flat["smart_money"]["smart_wallet_count"] == 2
    assert nested["smart_money"]["smart_wallet_count"] == 9
    assert nested["holders"][0]["address"] == "0x3"


def test_clob_history_becomes_yes_candles() -> None:
    """Public {t, p} rows become candle closes, and the Yes token is the one charted."""
    from agents.predexon_mcp import candlesticks_from_clob_history, yes_clob_token_id

    candles = candlesticks_from_clob_history(
        [{"t": 100, "p": 0.42}, {"t": 200, "p": 1.4}, {"t": "nope", "p": 0.1}]
    )
    assert candles == {"candlesticks": [{"end_period_ts": 100, "price": {"close": 0.42}}]}
    assert (
        yes_clob_token_id(
            {"outcomes": '["No", "Yes"]', "clobTokenIds": '["no-token", "yes-token"]'}
        )
        == "yes-token"
    )


def test_direct_open_interest_history_becomes_oldest_first_points_without_malformed_rows() -> None:
    from vendors.predexon.explore import normalize_open_interest

    points = normalize_open_interest(
        {
            "open_interest_over_time": [
                {"timestamp": 300, "open_interest_usd": 1500.5},
                {"timestamp": 100, "open_interest_usd": 1000},
                {"timestamp": 0, "open_interest_usd": 50},
                {"timestamp": 200, "open_interest_usd": -1},
                {"timestamp": 250, "open_interest_usd": "nan"},
                {"timestamp": "later", "open_interest_usd": 70},
                "not a row",
            ]
        }
    )

    assert points == [
        {"timestamp": 100, "open_interest_usd": 1000.0},
        {"timestamp": 300, "open_interest_usd": 1500.5},
    ]
    assert normalize_open_interest(None) == []


def test_direct_open_interest_client_calls_the_predexon_history_endpoint(monkeypatch) -> None:
    """Explore's direct client preserves the authenticated provider endpoint and row contract."""
    import httpx

    from vendors.predexon.explore import PredexonClient

    monkeypatch.setenv("PREDEXON_API_KEY", "test-predexon-key")

    def responder(request: httpx.Request) -> httpx.Response:
        assert request.headers["x-api-key"] == "test-predexon-key"
        assert request.url.path == f"/v2/polymarket/markets/{_CID_A}/open_interest"
        assert request.url.params["granularity"] == "week"
        return httpx.Response(
            200,
            json={
                "open_interest_over_time": [
                    {"timestamp": 100, "open_interest_usd": 900},
                ]
            },
        )

    async def fetch() -> dict:
        async with httpx.AsyncClient(transport=httpx.MockTransport(responder)) as http:
            return await PredexonClient(client=http, api_base="https://predexon.test").open_interest(
                _CID_A
            )

    assert _run(fetch()) == {
        "points": [{"timestamp": 100, "open_interest_usd": 900.0}]
    }


def test_a_predexon_failure_carries_its_class_and_status_but_not_the_vendor_body(monkeypatch) -> None:
    """Explore stores these errors beside its rows, so they classify the failure
    for backoff and telemetry without repeating what the vendor sent."""
    import httpx

    from vendors.predexon.explore import PredexonClient, PredexonError

    monkeypatch.setenv("PREDEXON_API_KEY", "test-predexon-key")
    statuses = iter([401, 429, 404, 503])

    def responder(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(next(statuses), text="internal vendor detail")

    async def failures() -> list[tuple[str, int | None, str]]:
        seen: list[tuple[str, int | None, str]] = []
        async with httpx.AsyncClient(transport=httpx.MockTransport(responder)) as http:
            client = PredexonClient(client=http, api_base="https://predexon.test")
            for _ in range(4):
                try:
                    await client.open_interest(_CID_A)
                except PredexonError as exc:
                    seen.append((exc.failure_class, exc.status_code, str(exc)))
        return seen

    assert _run(failures()) == [
        ("auth", 401, "Predexon returned HTTP 401"),
        ("rate_limited", 429, "Predexon returned HTTP 429"),
        ("invalid_input", 404, "Predexon returned HTTP 404"),
        ("upstream", 503, "Predexon returned HTTP 503"),
    ]


def test_predexon_breaker_refuses_calls_after_repeated_vendor_failures_until_its_cooldown(
    monkeypatch,
) -> None:
    import httpx

    from vendors import transport
    from vendors.predexon.explore import PredexonClient, PredexonError

    monkeypatch.setenv("PREDEXON_API_KEY", "test-predexon-key")
    clock = [100.0]
    healthy = [False]
    sent: list[str] = []

    def responder(request: httpx.Request) -> httpx.Response:
        sent.append(request.url.path)
        if healthy[0]:
            return httpx.Response(200, json={"open_interest_over_time": []})
        return httpx.Response(503)

    async def outcomes() -> list[str]:
        seen: list[str] = []
        async with httpx.AsyncClient(transport=httpx.MockTransport(responder)) as http:
            client = PredexonClient(client=http, api_base="https://predexon.test")
            for _ in range(3):
                try:
                    await client.open_interest(_CID_A)
                    seen.append("ok")
                except PredexonError as exc:
                    seen.append(exc.failure_class)
            clock[0] += 30.0
            healthy[0] = True
            await client.open_interest(_CID_A)
            seen.append("ok")
        return seen

    transport.configure(
        {"predexon": transport.ProcessLimits(breaker_failures=2, breaker_cooldown_s=30.0)},
        clock=lambda: clock[0],
    )
    try:
        seen = _run(outcomes())
    finally:
        transport.configure({})

    assert seen == ["upstream", "upstream", "circuit_open", "ok"]
    assert len(sent) == 3  # the refused call never reached the vendor


def test_open_interest_is_stored_when_price_history_upstream_fails(monkeypatch) -> None:
    """A CLOB failure cannot discard a valid Predexon open-interest series."""
    from vendors.predexon import cp_tools as predexon_cp_tools
    from agents import predexon_mcp

    async def broken_prices(*_args, **_kwargs):
        raise RuntimeError("CLOB unavailable")

    async def open_interest(*_args, **_kwargs):
        return {"open_interest_over_time": [{"timestamp": 100, "open_interest_usd": 900}]}

    monkeypatch.delenv("CONTROL_PLANE_MCP_PROVIDERS", raising=False)
    monkeypatch.setattr(predexon_cp_tools, "get_polymarket_candlesticks", broken_prices)
    monkeypatch.setattr(predexon_cp_tools, "get_polymarket_open_interest", open_interest)

    assert _run(predexon_mcp.fetch_open_interest_history("0x1")) == {
        "points": [{"timestamp": 100, "open_interest_usd": 900.0}]
    }


def test_failed_open_interest_is_not_stored_as_an_empty_chart(monkeypatch) -> None:
    """A provider error remains an error so the cache can retry the missing row."""
    from agents import predexon_mcp

    async def provider_call(_name, _args):
        return {"success": True, "data": {"open_interest": {"error": "upstream failed"}}}

    monkeypatch.setattr(predexon_mcp, "call_provider_tool", provider_call)

    assert _run(predexon_mcp.fetch_open_interest_history("0x1")) == {"error": "upstream failed"}


def test_price_series_drops_invalid_rows_and_thins_keeping_both_ends() -> None:
    from clients.polymarket_prices import price_points

    history = [
        {"t": 100, "p": 0.1},
        {"t": 0, "p": 0.5},
        {"t": 200, "p": 1.2},
        {"t": 300, "p": 0.3},
        "noise",
        {"t": 400, "p": 0.4},
        {"t": 500, "p": 0.5},
        {"t": 600, "p": 0.6},
    ]

    assert price_points(history, limit=3) == [
        {"t": 100, "p": 0.1},
        {"t": 400, "p": 0.4},
        {"t": 600, "p": 0.6},
    ]


# -- On-demand market panel data --------------------------------------------

_REFRESH_NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)
_CID_A = "0x" + "a" * 64
_CID_B = "0x" + "b" * 64
_CID_C = "0x" + "c" * 64


class _Upstream:
    def __init__(self):
        self.calls = []

    async def yes_tokens(self, condition_ids):
        self.calls.append("tokens:" + ",".join(sorted(condition_ids)))
        return {cid: "tok-b" for cid in condition_ids}

    async def series(self, token_id):
        self.calls.append(f"series:{token_id}")
        return {"points": [{"t": 100, "p": 0.4}]}

    async def open_interest(self, condition_id):
        self.calls.append(f"oi:{condition_id}")
        return {"points": [{"timestamp": 100, "open_interest_usd": 900.0}]}

    async def snapshot(self, condition_id, slug, title):
        self.calls.append(f"snapshot:{condition_id}")
        return {"question": title, "conditionId": condition_id}

    def sources(self):
        from agents.market_refresh import MarketSources
        return MarketSources(yes_tokens=self.yes_tokens, series=self.series,
                             open_interest=self.open_interest, snapshot=self.snapshot)


def _refresher(upstream, cache=None):
    from agents.market_refresh import MarketRefresher
    from storage.market_cache import MemoryMarketCacheStore
    return MarketRefresher(cache or MemoryMarketCacheStore(), upstream.sources())


def test_a_hundred_requests_for_one_chat_market_cause_one_fetch(frozen_clock):
    from agents.market_refresh import series_key
    from storage.market_cache import MemoryMarketCacheStore

    cache = MemoryMarketCacheStore()
    upstream = _Upstream()
    refresher = _refresher(upstream, cache)
    for _ in range(100):
        refresher.request(series_key(_CID_C))
    _run(refresher.drain_demand())
    refresher.request(series_key(_CID_C))
    _run(refresher.drain_demand())
    assert upstream.calls == [f"tokens:{_CID_C}", "series:tok-b"]
    assert cache.get(series_key(_CID_C)).payload == {"points": [{"t": 100, "p": 0.4}]}


def test_open_interest_for_a_market_outside_the_cycle_is_fetched_into_its_own_row(
    frozen_clock: object,
) -> None:
    """A chat-opened market's open interest is fetched by the demand worker,
    and a failing price series never blocks or overwrites it."""
    from agents.market_refresh import open_interest_key, series_key
    from storage.market_cache import MemoryMarketCacheStore

    class _NoPrices(_Upstream):
        async def yes_tokens(self, condition_ids: list[str]) -> None:
            self.calls.append("tokens:" + ",".join(sorted(condition_ids)))
            return None

    store = MemoryMarketCacheStore()
    upstream = _NoPrices()
    refresher = _refresher(upstream, cache=store)

    refresher.request(series_key(_CID_C))
    refresher.request(open_interest_key(_CID_C))
    _run(refresher.drain_demand())

    assert sorted(upstream.calls) == ["oi:" + _CID_C, "tokens:" + _CID_C]
    assert store.get(series_key(_CID_C)) is None
    assert store.get(open_interest_key(_CID_C)).payload == {
        "points": [{"timestamp": 100, "open_interest_usd": 900.0}]
    }



@pytest.mark.parametrize("kind", ["series", "oi", "detail"])
def test_market_panel_cache_misses_are_queued_then_served(monkeypatch, frozen_clock, kind):
    import json
    from starlette.requests import Request
    from agents.market_refresh import detail_key, open_interest_key, series_key
    from api.routers import markets
    from storage.market_cache import MemoryMarketCacheStore

    cache = MemoryMarketCacheStore()
    upstream = _Upstream()
    refresher = _refresher(upstream, cache)
    monkeypatch.setattr(markets, "get_market_cache_store", lambda: cache)
    monkeypatch.setattr(markets, "get_market_refresher", lambda: refresher)
    route, key_fn = {
        "series": (markets.market_charts, series_key),
        "oi": (markets.market_open_interest, open_interest_key),
        "detail": (markets.market_detail_lookup, detail_key),
    }[kind]
    request = Request({"type": "http", "query_string": f"condition_id={_CID_C}&title=Review".encode()})
    pending = _run(route(request))
    assert pending.status_code == 202
    assert upstream.calls == []  # no upstream work inside a panel request
    _run(refresher.drain_demand())
    assert cache.get(key_fn(_CID_C)) is not None
    hit = _run(route(request))
    assert hit.status_code == 200
    assert hit.headers["X-Market-Cache"] == "hit"
    payload = json.loads(hit.body)
    field = {"series": "candlesticks", "oi": "open_interest_over_time", "detail": "market"}[kind]
    assert payload[field]


def test_idle_demand_worker_prunes_expired_rows_every_six_hours(monkeypatch, frozen_clock):
    from agents import market_refresh
    from storage.market_cache import CachedPayload, MemoryMarketCacheStore

    cache = MemoryMarketCacheStore()
    old = _REFRESH_NOW - timedelta(days=2)
    cache.put("expired", CachedPayload({}, old, old))
    cache.put("recent", CachedPayload({}, _REFRESH_NOW, _REFRESH_NOW + timedelta(hours=1)))
    refresher = _refresher(_Upstream(), cache)
    waits = 0
    now = _REFRESH_NOW
    monkeypatch.setattr(market_refresh.utc_clock, "utc_now", lambda: now)

    async def wait_for(awaitable, timeout):
        nonlocal waits, now
        awaitable.close()
        assert timeout == timedelta(hours=6).total_seconds()
        waits += 1
        if waits == 1:
            assert cache.get("expired") is None
            assert cache.get("recent") is not None
            # The next timer tick must prune too, without any demand.
            cache.put("expired-again", CachedPayload({}, old, old))
            now += timedelta(hours=6)
            raise asyncio.TimeoutError
        assert cache.get("expired-again") is None
        raise asyncio.CancelledError

    monkeypatch.setattr(market_refresh.asyncio, "wait_for", wait_for)
    async def run():
        try:
            await refresher.serve_demand_forever()
        except asyncio.CancelledError:
            pass
    _run(run())
    assert waits == 2


def test_memory_search_was_refused_not_unlocked_although_memory_was_enabled() -> None:
    """Memory tools were allowlisted when memory was on, but in neither the
    normal set nor any unlock target, so every call was refused (357 blocked
    calls in production). With memory on they are normal tools."""
    from types import SimpleNamespace

    from orchestrator.loop import toolplan
    from orchestrator.loop.context import normal_tools_for

    call = [{"tool": "search_memory_graph", "arguments": {"query": "powell"}}]
    allowed = {"find_markets", "search_memory_graph"}

    runnable, rejected = toolplan.normalize_calls(
        call, allowed=allowed, unlocked=set(),
        normal=normal_tools_for(make_wake_state(memory=MemoryContext(memory_enabled=True))),
    )
    assert [c["tool"] for c in runnable] == ["search_memory_graph"]
    assert rejected == []

    _, refused = toolplan.normalize_calls(
        call, allowed=allowed, unlocked=set(),
        normal=normal_tools_for(make_wake_state(memory=MemoryContext(memory_enabled=False))),
    )
    assert [r["reason"] for r in refused] == ["not_unlocked"]


def test_the_tweet_that_woke_the_agent_was_refused_as_ungrounded() -> None:
    """A NewsLiquid wake carries its tweet id; reading that tweet was refused
    because only tool results filled the grounding registry."""
    from orchestrator.loop.executor import _prepare
    from orchestrator.loop.run import _seed_wake_ids
    from orchestrator.loop.state import WakeState

    state = WakeState()
    state.wake_facts = {
        "tweet_id": "2108531367411859700",
        "source_url": "https://x.com/FirstSquawk/status/2108531367411859700",
    }
    _seed_wake_ids(state)

    _tool, _args, _key, wake_tweet = _prepare(
        state, {"tool": "get_twitter_tweet_by_id", "arguments": {"tweet_id": "2108531367411859700"}}
    )
    _tool, _args, _key, invented = _prepare(
        state, {"tool": "get_twitter_tweet_by_id", "arguments": {"tweet_id": "1999999999999999999"}}
    )
    assert wake_tweet is None
    assert invented is not None and invented["_skip_reason"] == "ungrounded_id"


def test_a_rate_limit_on_three_snapshots_benched_every_market_snapshot_for_the_wake() -> None:
    """Three 429s on three snapshots disabled get_market_snapshot, so the wake
    could not price any other market either."""
    from orchestrator.loop.executor import record_call_failure
    from orchestrator.loop.state import WakeState

    state = WakeState()
    for n in range(3):
        record_call_failure(
            state,
            "get_market_snapshot",
            {"condition_id": f"0x{'ab' * 31}{n:02d}"},
            error='market HTTP 429: {"code":429,"message":"[API Gateway] Too many requests"}',
            code="rate_limited",
        )
    assert "get_market_snapshot" not in state.trails.failures

    for n in range(3):
        record_call_failure(
            state, "get_market_snapshot", {"condition_id": f"0x{n}"}, error="upstream 502", code="upstream"
        )
    assert "get_market_snapshot" in state.trails.failures


def test_news_search_modes_that_need_no_query_are_not_given_one() -> None:
    """``search_news_advanced`` documents a latest feed, a coins read and
    source/score filters; the harness used to turn each into a search for the
    wake's headline."""
    wake = "Tanker seized in the Strait of Hormuz by IRGC forces"
    for arguments in ({}, {"coins": ["BTC"]}, {"min_score": 80, "engine_types": {"listing": ["upbit"]}}):
        assert toolplan.prepare_arguments("search_news_advanced", arguments, wake_text=wake) == arguments
    assert toolplan.prepare_arguments(
        "search_news_advanced", {"query": "https://x.example/a"}, wake_text=wake
    )["query"] != "https://x.example/a"
    assert toolplan.prepare_arguments("twitter_websearch", {}, wake_text=wake)["query"]


def test_a_call_the_tool_would_refuse_is_skipped_before_dispatch_with_the_reason() -> None:
    from types import SimpleNamespace

    from orchestrator.loop import executor

    state = make_wake_state(wake_facts={"headline": "Tanker seized"}, goal="", config=SimpleNamespace(agent_id="a1"), trails=WakeTrails(id_registry={"condition_id": set(), "slug": set(), "wallet": set(), "tweet_id": set()}, seen_query_keys=set(), seen_calls=set(), failures={}))

    _tool, _args, _key, skip = executor._prepare(
        state, {"tool": "find_markets", "arguments": {"query": "iran ceasefire", "venues": ["polymarket"]}}
    )

    assert skip is not None and skip["_skip_reason"] == "invalid_input"
    assert "unknown parameter 'venues'" in skip["error"]
    assert "invalid_input" in executor._NON_DISPATCHED_SKIPS
