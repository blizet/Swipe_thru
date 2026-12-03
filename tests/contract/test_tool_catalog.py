"""The tool catalog is a contract between three files that cannot disagree.

``services/unified-mcp/src/unified_mcp/manifest.py`` is what the planning LLM
reads before it chooses a call. ``services/unified-mcp/src/registry.py`` is
what executes the call. The provider functions are what actually accept the
arguments. A description that promises a parameter the provider does not take
is not a documentation bug — ``contracts.tool_params`` rejects an unknown name
before ``fn(**arguments)`` runs against the keyword-only functions, so it is a
hard call failure (``invalid_input``).

These tests are cheap and offline. They exist because all three drifted before:
the manifest had lost every ``(search_advanced)`` mode annotation the registry
carried, and the registry described ``get_smart_money_context`` without the
market leaderboard it returns.
"""
from __future__ import annotations

import inspect

import pytest

import main as mcp_server
from unified_mcp.client import mcp_tool_timeout_s
from unified_mcp.manifest import (
    CATALOG_PREAMBLE,
    TOOL_MANIFEST,
    TOOL_NAMES,
    TOOL_TIMEOUT_BANDS,
    agent_tool_catalog,
    tool_timeout_band,
)

import registry


def test_manifest_and_registry_agree_on_every_tool() -> None:
    """One source of truth for prose. The registry adopts it at import."""
    assert set(registry.UNIFIED_MCP_TOOLS) == set(TOOL_NAMES)
    for row in TOOL_MANIFEST:
        tool = registry.UNIFIED_MCP_TOOLS[row["name"]]
        assert tool.description == row["description"], row["name"]
        assert tool.parameters == row["parameters"], row["name"]


def test_registry_and_vendor_catalog_run_the_same_function_for_every_tool() -> None:
    """Unified MCP and the control plane execute one function per tool, so an
    agent and Brainstorm get the same envelope for the same call."""
    from vendors.catalog import VENDOR_TOOLS

    assert set(VENDOR_TOOLS) == set(registry.UNIFIED_MCP_TOOLS), (
        "services/unified-mcp/src/registry.py and packages/vendors/src/vendors/catalog.py "
        f"list different tools: registry only {sorted(set(registry.UNIFIED_MCP_TOOLS) - set(VENDOR_TOOLS))}, "
        f"catalog only {sorted(set(VENDOR_TOOLS) - set(registry.UNIFIED_MCP_TOOLS))}"
    )
    drifted = sorted(
        name
        for name, tool in registry.UNIFIED_MCP_TOOLS.items()
        if VENDOR_TOOLS[name].fn is not tool.fn
    )
    assert not drifted, (
        "services/unified-mcp/src/registry.py and packages/vendors/src/vendors/catalog.py "
        f"run different functions for: {drifted}"
    )


def test_every_brainstorm_tool_is_one_the_control_plane_may_run() -> None:
    """app/clients/vendor_tools.py refuses a tool vendors/ownership.py does not
    grant the control plane, which would silently empty a Brainstorm family."""
    from chat.brainstorm.tool_policy import BRAINSTORM_TOOL_ALLOWLIST
    from vendors.ownership import CONTROL_PLANE, allowed_tools

    refused = sorted(set(BRAINSTORM_TOOL_ALLOWLIST) - allowed_tools(CONTROL_PLANE))
    assert not refused, (
        "app/chat/brainstorm/tool_policy.py allows tools that "
        f"packages/vendors/src/vendors/ownership.py does not grant the control plane: {refused}"
    )


def test_every_market_lookup_tool_is_one_the_control_plane_may_run() -> None:
    """app/clients/vendor_tools.py refuses an ungranted tool with an envelope,
    and the lookup reads a refusal as "no markets": the geopolitics chips would
    silently fall back to a title search that finds nothing."""
    from vendors.catalog import PREDEXON, VENDOR_TOOLS
    from vendors.ownership import CONTROL_PLANE, allowed_tools

    lookup_tools = {"cp_markets_keyset", "get_wallet_overview"}
    refused = sorted(lookup_tools - allowed_tools(CONTROL_PLANE))
    assert not refused, (
        "app/chat/brainstorm/market_lookup_flow.py calls tools that "
        f"packages/vendors/src/vendors/ownership.py does not grant the control plane: {refused}"
    )
    assert {VENDOR_TOOLS[name].provider for name in lookup_tools} == {PREDEXON}
    assert registry.UNIFIED_MCP_TOOLS["cp_markets_keyset"].server_only is True


def test_tool_timeout_bands_keep_the_server_before_the_client(monkeypatch) -> None:
    """Every heavy tool's server deadline fires strictly before the worker
    client gives up, and find_markets' own inner deadline before both — so the
    worker reads a structured answer (rows, or a timeout carrying what landed)
    instead of cutting the call to nothing itself. Shipped defaults, no env."""
    from vendors.predexon import tools as predexon_tools

    for band in TOOL_TIMEOUT_BANDS:
        monkeypatch.delenv(f"MCP_TIMEOUT_{band.upper()}_S", raising=False)
        monkeypatch.delenv(f"MCP_SERVER_TIMEOUT_{band.upper()}_S", raising=False)

    heavy: list[str] = []
    for row in TOOL_MANIFEST:
        name = row["name"]
        band = row.get("timeout_band")
        assert band in TOOL_TIMEOUT_BANDS, name
        assert tool_timeout_band(name) == band, name
        if band == "heavy":
            heavy.append(name)
    assert "find_markets" in heavy
    for name in heavy:
        server, client = mcp_server._deadline_for(name), mcp_tool_timeout_s(name)
        assert (server, client) == (11.0, 12.0), (
            f"{name}: services/unified-mcp/src/main.py::_deadline_for ({server}s) must "
            "fire strictly before services/unified-mcp/src/unified_mcp/client.py::"
            f"mcp_tool_timeout_s ({client}s) for the heavy band"
        )
    assert predexon_tools._FIND_MARKETS_DEADLINE_S < mcp_server._deadline_for("find_markets"), (
        "packages/vendors/src/vendors/predexon/tools.py::_FIND_MARKETS_DEADLINE_S must "
        "fire before services/unified-mcp/src/main.py::_deadline_for('find_markets'), "
        "or the server cancels the search and every row that landed is lost"
    )


def test_client_and_server_timeouts_are_one_failure_shape() -> None:
    """unified_mcp/client.py mirrors vendors.envelope.timed_out (the worker
    image carries no packages/vendors), and the worker reads ``status``/``code``
    from whichever side gave up — so the two must not drift apart."""
    from unified_mcp.client import _client_timeout

    def shape(envelope: dict) -> tuple:
        return tuple(envelope.get(k) for k in ("success", "status", "code", "retryable", "partial"))

    for name in ("find_markets", "websearch"):
        server = mcp_server._deadline_result(name)
        client = _client_timeout(name)
        assert shape(server) == shape(client), (
            f"{name}: services/unified-mcp/src/main.py::_deadline_result and "
            "services/unified-mcp/src/unified_mcp/client.py::_client_timeout disagree: "
            f"{shape(server)} != {shape(client)}"
        )
    assert shape(_client_timeout("find_markets")) == (False, "timeout", "timeout", True, None)


def test_find_markets_band_outlives_its_multi_wave_vendor_search() -> None:
    """find_markets fans out up to 3 parallel Predexon keyset candidates that
    take 2-5s for niche queries; a fast-band deadline cuts a slow wave into a
    soft-empty success, which Brainstorm reads as "no such market exists"."""
    row = next(r for r in TOOL_MANIFEST if r["name"] == "find_markets")
    assert row["timeout_band"] != "fast", (
        "unified_mcp/manifest.py gives find_markets the fast band, but its "
        "multi-candidate Predexon search outlasts it; slow queries then return "
        "an empty 'success' instead of the markets the vendor has"
    )


def test_cp_market_context_band_outlives_two_predexon_waves() -> None:
    """Three market endpoints, then wallet identities. A 3s standard deadline
    ends before the second wave, and the desk answers tool timeout."""
    row = next(r for r in TOOL_MANIFEST if r["name"] == "cp_market_context")
    assert row["timeout_band"] == "heavy", (
        "unified_mcp/manifest.py gives cp_market_context a band shorter than "
        "Predexon's market endpoints plus the wallet-identity follow-up"
    )


def test_every_documented_parameter_is_one_the_provider_accepts() -> None:
    """A documented name the provider does not take is a guaranteed failure.

    ``call_unified_tool`` does ``await tool.fn(**args)``; every provider is
    keyword-only, so an unknown key raises TypeError and the whole call is
    returned as ``bad arguments for <tool>``.
    """
    offenders: list[str] = []
    for row in TOOL_MANIFEST:
        tool = registry.UNIFIED_MCP_TOOLS[row["name"]]
        accepted = set(inspect.signature(tool.fn).parameters)
        for name in row["parameters"]:
            if name not in accepted:
                offenders.append(f"{row['name']}.{name}")
    assert not offenders, f"documented but not accepted by the provider: {offenders}"


def test_provider_required_parameters_are_documented_as_required() -> None:
    """A param with no default errors when omitted, so it must say "required"."""
    offenders: list[str] = []
    for row in TOOL_MANIFEST:
        tool = registry.UNIFIED_MCP_TOOLS[row["name"]]
        for name, param in inspect.signature(tool.fn).parameters.items():
            if param.default is not inspect.Parameter.empty:
                continue
            spec = str(row["parameters"].get(name) or "")
            if "required" not in spec.lower():
                offenders.append(f"{row['name']}.{name}")
    assert not offenders, f"hard-required but not documented as required: {offenders}"


def test_tool_names_are_frozen_against_the_registry() -> None:
    """Names are the one thing neither side may rename unilaterally."""
    assert TOOL_NAMES == frozenset(registry.UNIFIED_MCP_TOOLS)


def test_catalog_leads_with_the_calling_convention() -> None:
    """The search-term vocabulary is not learnable from any single row.

    ``query`` / ``keyword`` / ``keywords`` are not interchangeable and crossing
    them is a hard failure, so the preamble has to reach the planner.
    """
    catalog = agent_tool_catalog(sorted(TOOL_NAMES))
    assert catalog.startswith(CATALOG_PREAMBLE)
    for token in ("query", "keyword", "keywords"):
        assert f"`{token}`" in CATALOG_PREAMBLE


def test_search_term_parameter_names_match_the_preamble_claim() -> None:
    """If a provider is renamed, the preamble must stop being true loudly."""
    expected = {
        "find_markets": "query",
        "websearch": "query",
        "twitter_websearch": "query",
        "search_companies": "keyword",
        "get_twitter_user": "keywords",
    }
    for tool_name, param in expected.items():
        accepted = set(
            inspect.signature(registry.UNIFIED_MCP_TOOLS[tool_name].fn).parameters
        )
        assert param in accepted, f"{tool_name} no longer accepts {param}"


def test_websearch_is_web_research_not_tavily() -> None:
    """The planner-facing name stayed ``websearch``; the capability did not."""
    row = next(item for item in TOOL_MANIFEST if item["name"] == "websearch")
    tool = registry.UNIFIED_MCP_TOOLS["websearch"]
    assert row["capability"] == "web_research"
    assert tool.capability == "web_research"
    assert "Exa" in row["description"]
    assert "Luna" not in row["description"]
    accepted = set(inspect.signature(tool.fn).parameters)
    assert {"query", "q", "keywords", "limit"} <= accepted


def test_empty_tool_subset_renders_no_preamble() -> None:
    """An agent with no tools should get an empty catalog, not a lone preamble."""
    assert agent_tool_catalog([]) == ""


def test_websearch_documents_the_batched_queries_parameter() -> None:
    """The planner only batches if the manifest says ``queries`` exists.

    Both halves matter and they ship separately: the description is the only
    place the planner learns the parameter, and the provider is a separately
    deployed service where an undocumented-but-sent key fails the whole call.
    """
    row = next(item for item in TOOL_MANIFEST if item["name"] == "websearch")
    assert "queries" in row["parameters"]
    assert "queries" in inspect.signature(
        registry.UNIFIED_MCP_TOOLS["websearch"].fn
    ).parameters


def test_every_tool_declares_a_class_and_the_two_sets_partition_the_manifest() -> None:
    """Agrees: unified_mcp.manifest.NORMAL_TOOLS / ON_DEMAND_TOOLS and
    orchestrator.loop.toolplan.normalize_calls, which gates on their union.

    A tool in neither set is unreachable on every pass; a tool in both makes the
    gate meaningless."""
    from unified_mcp.manifest import AGENT_FACING_TOOLS, NORMAL_TOOLS, ON_DEMAND_TOOLS

    assert NORMAL_TOOLS | ON_DEMAND_TOOLS == set(AGENT_FACING_TOOLS), (
        "manifest.NORMAL_TOOLS | ON_DEMAND_TOOLS must cover every agent-facing "
        "tool — one in neither can never be planned"
    )
    assert not (NORMAL_TOOLS & ON_DEMAND_TOOLS)


def test_every_on_demand_tool_is_reachable_through_some_target_kind() -> None:
    """Agrees: manifest.ON_DEMAND_BY_TARGET and state.ContextRequest.targets.

    An on-demand tool no target kind unlocks is documented in the catalog and
    permanently uncallable."""
    from unified_mcp.manifest import ON_DEMAND_BY_TARGET, ON_DEMAND_TOOLS

    reachable: set[str] = set()
    for tools in ON_DEMAND_BY_TARGET.values():
        reachable |= set(tools)

    unreachable = sorted(ON_DEMAND_TOOLS - reachable)
    assert not unreachable, (
        "on-demand tool(s) no ContextRequest target can unlock: " f"{unreachable}"
    )


def test_every_tool_the_worker_can_allowlist_is_reachable_by_the_planner() -> None:
    """Agrees: manifest.NORMAL_TOOLS/ON_DEMAND_BY_TARGET and the worker's
    memory_tools.MEMORY_TOOL_NAMES via context.normal_tools_for.

    The worker adds the memory tools to the allowlist when memory is enabled;
    a tool that is allowlisted but neither normal nor unlockable is refused on
    every call (357 such refusals of search_memory_graph in production)."""
    from tests.unit.orchestrator.conftest import make_wake_state
    from orchestrator.loop.state import MemoryContext

    from orchestrator.loop.context import normal_tools_for
    from orchestrator.mcp.memory_tools import MEMORY_TOOL_NAMES
    from unified_mcp.manifest import AGENT_FACING_TOOLS, ON_DEMAND_BY_TARGET

    reachable = normal_tools_for(make_wake_state(memory=MemoryContext(memory_enabled=True)))
    for tools in ON_DEMAND_BY_TARGET.values():
        reachable |= set(tools)

    unreachable = sorted((set(AGENT_FACING_TOOLS) | set(MEMORY_TOOL_NAMES)) - reachable)
    assert not unreachable, (
        "allowlistable tool(s) neither manifest.NORMAL_TOOLS, an "
        f"ON_DEMAND_BY_TARGET unlock, nor context.normal_tools_for: {unreachable}"
    )


def test_memory_tool_catalog_documents_exactly_the_parameters_the_dispatcher_reads() -> None:
    """Agrees: memory_tools.MEMORY_TOOL_CATALOG (what the planner reads) and
    memory_tools.MEMORY_TOOL_PARAMETERS (all that _dispatch_memory_tool reads).

    A parameter the catalog promises and the dispatcher drops is silently
    ignored; one the dispatcher reads and the catalog omits is never sent."""
    from orchestrator.mcp.memory_tools import (
        MEMORY_TOOL_CATALOG,
        MEMORY_TOOL_NAMES,
        MEMORY_TOOL_PARAMETERS,
    )

    documented: dict[str, list[str]] = {}
    for entry in MEMORY_TOOL_CATALOG.split("\n- "):
        name, _, body = entry.removeprefix("- ").partition(":")
        params = body.split("Parameters:", 1)[1]
        documented[name.strip()] = [p.split(":", 1)[0].strip() for p in params.split(";")]

    assert set(documented) == set(MEMORY_TOOL_NAMES), (
        f"memory_tools.MEMORY_TOOL_CATALOG documents {sorted(documented)}, "
        f"memory_tools.MEMORY_TOOL_NAMES allowlists {sorted(MEMORY_TOOL_NAMES)}"
    )
    for name, params in documented.items():
        assert params == list(MEMORY_TOOL_PARAMETERS), (
            f"memory_tools.MEMORY_TOOL_CATALOG documents {params} for {name}; "
            f"memory_tools._dispatch_memory_tool reads {list(MEMORY_TOOL_PARAMETERS)}"
        )


def test_the_target_kinds_agree_between_the_manifest_and_the_request_type() -> None:
    """Agrees: manifest.ON_DEMAND_BY_TARGET and state.TARGET_KINDS."""
    from orchestrator.loop.state import TARGET_KINDS
    from unified_mcp.manifest import ON_DEMAND_BY_TARGET

    assert set(ON_DEMAND_BY_TARGET) == set(TARGET_KINDS)


def test_brainstorm_offers_every_agent_facing_tool_under_its_manifest_parameter_names() -> None:
    """app/chat/brainstorm/tool_registry.py and unified_mcp.manifest agree.

    Brainstorm may use any agent-facing tool. Its catalog carries its own
    one-line returns, but parameter names must be the manifest's: the server
    runs ``fn(**arguments)``, so a name the manifest does not list is a hard
    call failure.
    """
    from chat.brainstorm.tool_policy import BRAINSTORM_TOOL_ALLOWLIST
    from chat.brainstorm.tool_registry import BRAINSTORM_TOOLS, brainstorm_tool_catalog
    from unified_mcp.manifest import AGENT_FACING_TOOLS

    registered = [tool.name for tool in BRAINSTORM_TOOLS]
    assert len(registered) == len(set(registered)), "tool_registry lists a tool twice"
    assert set(registered) == set(AGENT_FACING_TOOLS), (
        "tool_registry and unified_mcp.manifest disagree on the agent-facing tools: "
        f"{sorted(set(registered) ^ set(AGENT_FACING_TOOLS))}"
    )
    assert BRAINSTORM_TOOL_ALLOWLIST == frozenset(registered), (
        "tool_policy allowlist drifted from tool_registry"
    )

    catalog = brainstorm_tool_catalog(registered)
    assert catalog.startswith(CATALOG_PREAMBLE), (
        "tool_registry catalog dropped unified_mcp.manifest's calling convention"
    )
    rows = {line.split(":", 1)[0][2:]: line for line in catalog.splitlines() if line.startswith("- ")}
    for row in TOOL_MANIFEST:
        if row["name"] not in AGENT_FACING_TOOLS:
            continue
        line = rows[row["name"]]
        for param in row.get("parameters") or {}:
            assert f"{param}: " in line, (
                f"tool_registry catalog omits unified_mcp.manifest parameter "
                f"{row['name']}.{param}"
            )
    assert "[ON DEMAND]" not in catalog, (
        "tool_registry catalog carries the orchestrator's unlock gate"
    )


def test_the_agent_catalog_is_exactly_the_eighteen_polymarket_tools() -> None:
    """Agrees: unified_mcp.manifest, registry.UNIFIED_MCP_TOOLS and
    vendors.catalog.VENDOR_TOOLS on the removal of the cross-venue and the
    news-tree tools."""
    from unified_mcp.manifest import AGENT_FACING_TOOLS, ON_DEMAND_BY_TARGET

    assert len(AGENT_FACING_TOOLS) == 18
    for removed in ("find_equivalent_markets", "get_news_sources"):
        assert removed not in TOOL_NAMES
        assert removed not in registry.UNIFIED_MCP_TOOLS
        assert not any(removed in tools for tools in ON_DEMAND_BY_TARGET.values())


def test_the_catalog_names_no_venue_but_polymarket() -> None:
    """Agrees: the manifest rows and the single venue the product trades."""
    catalog = agent_tool_catalog(sorted(TOOL_NAMES)).lower()
    for word in (
        "jupiter",
        "hyperliquid",
        "limitless",
        "kalshi",
        "venue",
        "payoff_kind",
        "cross_venue",
        "settlement_source",
        "only to agents that trade",
        "polymarket only",
        "polymarket-only",
    ):
        assert word not in catalog, f"unified_mcp/manifest.py still says {word!r}"
    assert "venues" not in next(r for r in TOOL_MANIFEST if r["name"] == "find_markets")["parameters"]


def test_every_agent_tool_has_one_parameter_list_in_manifest_spec_and_provider() -> None:
    """Agrees: manifest parameters, contracts.tool_params.TOOL_SPECS and the
    provider function's keyword names. The only provider names the catalog does
    not show are the documented hidden aliases, and the validator rejects them."""
    from contracts.tool_params import HIDDEN_ALIASES, TOOL_SPECS, tool_parameter_names
    from unified_mcp.manifest import AGENT_FACING_TOOLS

    rows = {row["name"]: row for row in TOOL_MANIFEST}
    expected = set(AGENT_FACING_TOOLS) | {"get_market_snapshots"}
    assert set(TOOL_SPECS) == expected, (
        "contracts/tool_params.py TOOL_SPECS and unified_mcp/manifest.py disagree on the tools: "
        f"{sorted(set(TOOL_SPECS) ^ expected)}"
    )
    for name in sorted(expected):
        visible = tool_parameter_names(name)
        assert visible is not None
        assert list(rows[name]["parameters"]) == list(visible), (
            f"{name}: unified_mcp/manifest.py parameters {list(rows[name]['parameters'])} "
            f"!= contracts/tool_params.py {list(visible)}"
        )
        signature = set(inspect.signature(registry.UNIFIED_MCP_TOOLS[name].fn).parameters)
        hidden = set(HIDDEN_ALIASES.get(name, ()))
        assert signature - hidden == set(visible), (
            f"{name}: provider accepts {sorted(signature)}; catalog shows {sorted(visible)}; "
            f"documented hidden aliases {sorted(hidden)}"
        )
        assert hidden <= signature, f"{name}: a documented hidden alias the provider no longer takes"


def test_spec_defaults_are_the_providers_defaults() -> None:
    """Agrees: contracts.tool_params.TOOL_SPECS defaults and the provider
    signatures (find_markets 25, get_event_bundle 3 x 8, get_company_info 30 / 0,
    on-chain 25). The row counts the catalog quotes are only true if they match."""
    from contracts.tool_params import TOOL_SPECS

    drifted: list[str] = []
    for name, spec in TOOL_SPECS.items():
        parameters = inspect.signature(registry.UNIFIED_MCP_TOOLS[name].fn).parameters
        for key, param in spec.params.items():
            if param.default is None or key not in parameters:
                continue
            if parameters[key].default != param.default:
                drifted.append(f"{name}.{key}: spec {param.default!r} provider {parameters[key].default!r}")
    assert not drifted, f"spec default differs from the provider's: {drifted}"


def test_catalog_text_carries_the_improvements_the_agent_test_asked_for() -> None:
    """Agrees: docs/TOOL_CATALOG_AGENT_TEST.md section 5 and the manifest rows."""
    rows = {row["name"]: row for row in TOOL_MANIFEST}
    news = rows["search_news_advanced"]["description"]
    for engine in ("`news`", "`listing`", "`market`", "`meme`"):
        assert engine in news
    assert "funding_rate" in news and "upbit" in news
    assert "any case" in news
    assert "known issue" not in agent_tool_catalog(sorted(TOOL_NAMES)).lower()
    for tool in ("get_crypto_holdings", "get_crypto_holding_changes"):
        chain = rows[tool]["parameters"]["chain"]
        for value in ("ethereum", "optimism", "base", "gnosis"):
            assert value in chain
        assert "curated registry" in rows[tool]["description"]
    assert "not_found" in rows["get_crypto_holding_changes"]["description"]
    assert "omit start_date and end_date" in rows["get_crypto_holding_changes"]["description"]
    assert "part_i_item_1a" in rows["get_company_report_text"]["parameters"]["section_key"]
    assert "text_search" in rows["get_company_report_text"]["parameters"]["section_key"]
    assert "default 30" in rows["get_company_info"]["parameters"]["filing_limit"]
    assert "default 0" in rows["get_company_info"]["parameters"]["fact_limit"]
    assert "default 3" in rows["get_event_bundle"]["parameters"]["limit"]
    assert "default 8" in rows["get_event_bundle"]["parameters"]["markets_per_event"]
    assert "10–25" in rows["find_markets"]["parameters"]["limit"]
    for phrase in ("`status`", "`code`", "context window", "invalid_input"):
        assert phrase in CATALOG_PREAMBLE


@pytest.mark.asyncio
async def test_both_dispatchers_reject_a_bad_call_with_the_same_envelope() -> None:
    """Agrees: registry.call_unified_tool and vendors.catalog.call_vendor_tool.
    An unknown or hidden parameter never reaches the provider and never shows
    Python's own wording."""
    from vendors.catalog import call_vendor_tool

    calls = [
        ("find_markets", {"query": "iran ceasefire", "venues": ["polymarket"]}),
        ("find_markets", {"query": "iran ceasefire", "tags": ["x"]}),
        ("find_markets", {"query": "iran", "limit": "lots"}),
        ("get_news_by_signal", {"signal": "bullish"}),
        ("get_crypto_holdings", {"chain": "polygon", "address": "0x" + "a" * 40}),
        ("cp_market_detail", {"nonsense": 1}),
    ]
    for tool, arguments in calls:
        unified = await registry.call_unified_tool(tool, arguments)
        vendor = await call_vendor_tool(tool, arguments)
        assert unified == vendor, tool
        assert unified["success"] is False
        assert unified["status"] == "error"
        assert unified["code"] == "invalid_input"
        assert "unexpected keyword" not in unified["error"]
        assert "invalid literal" not in unified["error"]
    unknown = await registry.call_unified_tool("find_markets", {"query": "iran ceasefire", "venues": []})
    assert unknown["error"] == "unknown parameter 'venues' for find_markets; valid: query, limit"


@pytest.mark.asyncio
async def test_an_unexpected_provider_exception_is_never_shown_to_the_agent(monkeypatch) -> None:
    """Agrees: both dispatchers. The real exception goes to the operator log;
    the agent gets a bounded sentence and a code, identical on both paths."""
    from vendors.catalog import VENDOR_TOOLS, VendorTool, call_vendor_tool

    async def boom(**_kwargs):
        raise ValueError("invalid literal for int() with base 10: 'sk-secret'")

    monkeypatch.setitem(VENDOR_TOOLS, "find_markets", VendorTool("find_markets", "predexon", boom))
    arguments = {"query": "iran ceasefire"}
    unified = await registry.call_unified_tool("find_markets", arguments)
    vendor = await call_vendor_tool("find_markets", arguments)
    assert unified == vendor
    assert unified["success"] is False
    assert unified["code"] == "upstream"
    assert "secret" not in unified["error"] and "invalid literal" not in unified["error"]


@pytest.mark.asyncio
async def test_the_dispatchers_pass_clean_arguments_to_the_provider(monkeypatch) -> None:
    """Agrees: contracts.tool_params and both dispatchers. The provider sees
    coerced, clamped, normalised arguments, not what the model typed."""
    from vendors.catalog import VENDOR_TOOLS, VendorTool

    seen: list[dict] = []

    async def spy(**kwargs):
        seen.append(kwargs)
        return {"tool": "find_markets", "success": True, "status": "complete", "data": [], "error": None}

    monkeypatch.setitem(VENDOR_TOOLS, "find_markets", VendorTool("find_markets", "predexon", spy))
    await registry.call_unified_tool("find_markets", {"query": " iran ceasefire ", "limit": "999"})
    assert seen == [{"query": "iran ceasefire", "limit": 50}]


def test_removed_tools_are_retired_names_not_unknown_ones() -> None:
    """Agrees: the manifest's retired names and the stored agents that still list them.

    An agent saved before a tool was removed must stay editable, so edits and
    deploys drop these names instead of rejecting them as unknown."""
    from unified_mcp.manifest import RETIRED_TOOLS

    assert RETIRED_TOOLS == {"find_equivalent_markets", "get_news_sources"}
    assert not RETIRED_TOOLS & set(TOOL_NAMES)
