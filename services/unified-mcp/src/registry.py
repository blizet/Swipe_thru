"""Unified MCP tool registry and dispatch.

Capabilities: ``predexon.markets``, ``opennews``, ``opentwitter``, ``web_research``.
Agents declare the subset of tool names they need; ``tools_for`` resolves that
subset and ``call_unified_tool`` executes a call with a uniform error envelope.
This module never decides who may call what — access scoping lives with each
agent's tool_catalog list.

Market tools cover Polymarket discovery and market detail
(``vendors.polymarket.tools``), plus smart-money research, event ladders, and
wallet due diligence.

Every call is checked by ``contracts.tool_params`` and run by
``vendors.catalog.call_vendor_tool``, the same dispatcher the control plane uses,
so an agent and a control-plane caller get identical envelopes and codes.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from typing import Any, Awaitable, Callable

from vendors.catalog import call_vendor_tool
from vendors.envelope import err
from vendors.opennews import (
    get_company_info,
    get_company_report_text,
    get_crypto_holding_changes,
    get_crypto_holdings,
    get_news_by_signal,
    list_news_types,
    search_companies,
    search_news_advanced,
)
from vendors.opentwitter import (
    get_twitter_tweet_by_id,
    get_twitter_user,
    twitter_websearch,
)
from vendors.predexon.cp_tools import (
    cp_cohort_stats,
    cp_market_charts,
    cp_market_context,
    cp_market_detail,
    cp_markets_keyset,
    cp_similar_wallets,
    cp_smart_money_feed,
    cp_wallet_cluster,
    cp_wallet_detail,
    cp_wallet_leaderboard,
    cp_wallet_positions,
    cp_wallets_filter,
)
from vendors.predexon.tools import (
    get_event_bundle,
    scan_smart_activity,
    get_smart_money_context,
    get_wallet_overview,
)
from vendors.polymarket.tools import (
    find_markets,
    get_market_snapshot,
    get_market_snapshots,
)
from vendors.exa import websearch

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class UnifiedTool:
    name: str
    capability: str  # predexon.markets | opennews | opentwitter | web_research
    description: str
    parameters: dict[str, str]  # param name -> plain-language spec for the planner
    fn: Callable[..., Awaitable[dict[str, Any]]]
    # True for tools that must never reach an agent's own catalog/prompt or the
    # deploy-form tool picker — callable only via a capability token minted
    # outside the tool_catalog (see security.capability_tokens and
    # runtime.settlement._ensure_capability_token-style minting). Dispatch
    # (call_unified_tool) and the parity tests still see it normally; only the
    # agent- and human-facing catalogs filter it out.
    server_only: bool = False

    def catalog_entry(self) -> str:
        """One tool as a prompt-ready catalog block for the planning LLM."""
        params = "; ".join(f"{name}: {spec}" for name, spec in self.parameters.items())
        return f"- {self.name}: {self.description} Parameters: {params}"


UNIFIED_MCP_TOOLS: dict[str, UnifiedTool] = {
    tool.name: tool
    for tool in (
        UnifiedTool(
            name="find_markets",
            capability="predexon.markets",
            description=(
                "Discover open Polymarket market cards from a concise event/topic "
                "query. The tool removes request noise, infers a category only from "
                "literal market matches, and retries bounded broader queries. Never "
                "use a full headline, URL, agent name, or trigger name."
            ),
            parameters={
                "query": (
                    "required — topic keywords, ≥3 chars, matched literally against "
                    "market titles; only the first 4 words are used (e.g. 'iran ceasefire')"
                ),
                "limit": (
                    "optional int — default 25, max 50; stay high on an opening "
                    "sweep, the point is breadth"
                ),
            },
            fn=find_markets,
        ),
        UnifiedTool(
            name="get_market_snapshot",
            capability="predexon.markets",
            description=(
                "Live numbers for one market: card, YES/NO prices, open interest, "
                "liquidity, volume and resolution timing. Market data only — for who "
                "is in the trade use get_smart_money_context. Use the condition_id "
                "returned by find_markets; never invent or truncate slugs."
            ),
            parameters={
                "condition_id": "preferred — full 0x market id returned by find_markets",
                "slug": "fallback only — exact market slug when condition_id is unavailable",
                "title": "last-resort fallback — market title, not a news headline",
            },
            fn=get_market_snapshot,
        ),
        UnifiedTool(
            name="get_market_snapshots",
            capability="predexon.markets",
            description=(
                "Server-only bulk market snapshots for settlement. Not available "
                "to any agent's own tool catalog — use get_market_snapshot for "
                "one market at a time instead."
            ),
            parameters={
                "condition_ids": "required — list of full 0x market ids",
            },
            fn=get_market_snapshots,
            server_only=True,
        ),
        UnifiedTool(
            name="get_smart_money_context",
            capability="predexon.markets",
            description=(
                "Lightweight smart-money positioning plus top holders for one "
                "Polymarket market (not a wallet address lookup). Requires a "
                "condition_id from find_markets. This is the only tool that "
                "answers who is positioned in a market; get_market_snapshot "
                "returns the market's own numbers and nothing about traders."
            ),
            parameters={
                "condition_id": "required — 0x market id",
                "window": "optional — 1d | 7d | 30d | all_time (default)",
            },
            fn=get_smart_money_context,
        ),
        UnifiedTool(
            name="scan_smart_activity",
            capability="predexon.markets",
            description=(
                "Rank open Polymarket markets by strongly profitable-wallet activity. "
                "Use this as a bounded radar, then inspect only the most relevant "
                "condition IDs with market detail or smart-money context."
            ),
            parameters={
                "window": "optional — 1d | 7d (default) | 30d | all_time",
                "min_realized_pnl": "optional USD threshold; default 10000, minimum 5000",
                "sort_by": (
                    "optional — smart_volume (default) | smart_wallet_count | "
                    "smart_realized_pnl | smart_total_pnl | avg_smart_roi"
                ),
                "limit": "optional int — default 25, max 50",
            },
            fn=scan_smart_activity,
        ),
        UnifiedTool(
            name="get_event_bundle",
            capability="predexon.markets",
            description=(
                "Resolve an open Polymarket event and its liquid child-market "
                "ladder. Use for related date, threshold, or mutually exclusive "
                "markets instead of treating one child market as the entire event."
            ),
            parameters={
                "query": "one of query, event_slug, or tag is required — concise topic keywords, >=3 chars",
                "event_slug": "one of query, event_slug, or tag is required — exact Predexon event slug",
                "tag": "one of query, event_slug, or tag is required — exact Predexon tag slug",
                "limit": "optional int — events to return, default 3, max 20",
                "markets_per_event": "optional int — nested markets per event, default 8, max 50",
            },
            fn=get_event_bundle,
        ),
        UnifiedTool(
            name="get_wallet_overview",
            capability="predexon.markets",
            description=(
                "Full Explore-style profile for one specific Polymarket wallet "
                "(EVM 0x address only): identity, PnL windows, positions, activity, "
                "trading insights, and similar wallets. Do not use for Bitcoin/bc1 "
                "addresses, leaderboards, or market queries."
            ),
            parameters={
                "address": "required — Polymarket/EVM 0x wallet address",
                "include_cluster": (
                    "optional bool, default false — include connected-wallet "
                    "evidence for copy-trade risk review"
                ),
            },
            fn=get_wallet_overview,
        ),
        UnifiedTool(
            name="cp_market_detail",
            capability="predexon.markets",
            description="Server-only market card + chart enrichment for the control-plane desk.",
            parameters={
                "condition_id": "required — full 0x market id",
                "slug": "optional — exact market slug fallback",
                "title": "optional — exact market title fallback",
            },
            fn=cp_market_detail,
            server_only=True,
        ),
        UnifiedTool(
            name="cp_markets_keyset",
            capability="predexon.markets",
            description="Server-only open, tradeable markets by 24-hour volume, by tag and/or title search, for Brainstorm's market lookup.",
            parameters={
                "tags": "optional list — market tags, e.g. [\"Geopolitics\"]",
                "search": "optional — literal title search",
                "limit": "optional int, default 50, max 100",
                "trending": "optional bool — only actively traded markets priced 3-97%",
            },
            fn=cp_markets_keyset,
            server_only=True,
        ),
        UnifiedTool(
            name="cp_market_charts",
            capability="predexon.markets",
            description="Server-only candlesticks and open-interest series for one market.",
            parameters={
                "condition_id": "required — full 0x market id",
                "interval": "optional int candlestick interval, default 1440",
                "granularity": "optional open-interest granularity, default week",
            },
            fn=cp_market_charts,
            server_only=True,
        ),
        UnifiedTool(
            name="cp_market_context",
            capability="predexon.markets",
            description="Server-only holders, smart-money, and leaderboard for one market.",
            parameters={
                "condition_id": "required — full 0x market id",
                "holders_limit": "optional int, default 20",
                "leaderboard_limit": "optional int, default 20",
                "window": "optional — 1d | 7d | 30d | all_time",
            },
            fn=cp_market_context,
            server_only=True,
        ),
        UnifiedTool(
            name="cp_smart_money_feed",
            capability="predexon.markets",
            description="Server-only global smart-wallet activity feed.",
            parameters={
                "status": "optional — open (default) or closed",
                "sort_by": "optional — smart_volume (default)",
                "window": "optional — 1d | 7d | 30d | all_time",
                "limit": "optional int, default 20",
                "pagination_key": "optional pagination cursor",
            },
            fn=cp_smart_money_feed,
            server_only=True,
        ),
        UnifiedTool(
            name="cp_wallet_leaderboard",
            capability="predexon.markets",
            description="Server-only global smart-wallet leaderboard.",
            parameters={
                "sort_by": "optional — total_pnl (default)",
                "window": "optional — 1d | 7d | 30d | all_time",
                "style": "optional trading style filter",
                "exclude_style": "optional trading style to exclude",
                "limit": "optional int, default 20",
                "pagination_key": "optional pagination cursor",
            },
            fn=cp_wallet_leaderboard,
            server_only=True,
        ),
        UnifiedTool(
            name="cp_wallets_filter",
            capability="predexon.markets",
            description="Server-only wallets sharing listed markets.",
            parameters={
                "markets": "required — comma-separated condition ids",
                "market_logic": "optional OR (default) or AND",
                "sort_by": "optional — total_pnl (default)",
                "window": "optional — 1d | 7d | 30d | all_time",
                "limit": "optional int, default 20",
                "pagination_key": "optional pagination cursor",
            },
            fn=cp_wallets_filter,
            server_only=True,
        ),
        UnifiedTool(
            name="cp_cohort_stats",
            capability="predexon.markets",
            description="Server-only trading-style cohort performance stats.",
            parameters={
                "window": "optional — 1d | 7d | 30d | all_time",
            },
            fn=cp_cohort_stats,
            server_only=True,
        ),
        UnifiedTool(
            name="cp_wallet_detail",
            capability="predexon.markets",
            description="Server-only Explore wallet profile for the control-plane desk.",
            parameters={
                "wallet": "required — Polymarket/EVM 0x wallet address",
                "include_similar": "optional bool, default false",
                "include_cluster": "optional bool, default false",
                "similar_sort": "optional similar-wallet sort, default overlap",
                "similar_limit": "optional int, default 5",
            },
            fn=cp_wallet_detail,
            server_only=True,
        ),
        UnifiedTool(
            name="cp_similar_wallets",
            capability="predexon.markets",
            description="Server-only similar-wallet rows for one address.",
            parameters={
                "wallet": "required — Polymarket/EVM 0x wallet address",
                "sort": "optional — overlap (default)",
                "limit": "optional int, default 20",
                "window": "optional — 1d | 7d | 30d | all_time",
            },
            fn=cp_similar_wallets,
            server_only=True,
        ),
        UnifiedTool(
            name="cp_wallet_positions",
            capability="predexon.markets",
            description="Server-only paginated wallet positions for reconcile.",
            parameters={
                "wallet": "required — Polymarket/EVM 0x wallet address",
                "include_closed": "optional bool, default true",
                "max_pages": "optional int, default 10",
            },
            fn=cp_wallet_positions,
            server_only=True,
        ),
        UnifiedTool(
            name="cp_wallet_cluster",
            capability="predexon.markets",
            description="Server-only connected-wallet cluster for reconcile.",
            parameters={
                "wallet": "required — Polymarket/EVM 0x wallet address",
            },
            fn=cp_wallet_cluster,
            server_only=True,
        ),
        UnifiedTool(
            name="list_news_types",
            capability="opennews",
            description="News discovery: flat list of engine/source codes.",
            parameters={},
            fn=list_news_types,
        ),
        UnifiedTool(
            name="search_news_advanced",
            capability="opennews",
            description=(
                "Supplemental news search for a distinct angle beyond the wake: "
                "other sources, coins, engines, or high-impact coverage. Never "
                "re-query a supplied news wake with its headline or URL; use short "
                "topic keywords and/or filters instead. News article IDs and URLs "
                "are not Polymarket market IDs."
            ),
            parameters={
                "coins": 'optional list of coin symbols, e.g. ["BTC", "ETH"]',
                "query": "optional — short topic keywords, never a wake headline or URL",
                "engine_types": 'optional dict or string, e.g. {"news": ["bloomberg"], "listing": []}',
                "has_coin": "optional bool — only return items with coin tags",
                "min_score": "optional int 0-100 — minimum AI impact score",
                "limit": "optional int, default 10, max 20",
            },
            fn=search_news_advanced,
        ),
        UnifiedTool(
            name="get_news_by_signal",
            capability="opennews",
            description="News items filtered by AI trading signal.",
            parameters={
                "signal": "string, required — long | short | neutral",
                "limit": "optional int, default 10, max 20",
            },
            fn=get_news_by_signal,
        ),
        UnifiedTool(
            name="search_companies",
            capability="opennews",
            description=(
                "Search public company candidates by keyword, ticker, CIK, or "
                "fuzzy company name (news finance enhance)."
            ),
            parameters={
                "keyword": 'string, required — e.g. "IBM", "AAPL", "Apple"',
                "limit": "optional int, default 20, max 100",
                "auto_collect": "optional bool, default true",
            },
            fn=search_companies,
        ),
        UnifiedTool(
            name="get_company_info",
            capability="opennews",
            description=(
                "Resolve a company and list available SEC filings, research "
                "reports, transcripts, and financial item indexes."
            ),
            parameters={
                "company": "string, required — name, ticker, or CIK",
                "auto_collect": "optional bool, default true",
                "filing_limit": "optional int, default 30",
                "fact_limit": "optional int, default 0",
                "include_all_filings": "optional bool, default false",
            },
            fn=get_company_info,
        ),
        UnifiedTool(
            name="get_company_report_text",
            capability="opennews",
            description=(
                "Fetch SEC filing, third-party research report, or earnings-call "
                "transcript text for a company."
            ),
            parameters={
                "company": "string, required — name, ticker, or CIK",
                "report_name": 'string, required — e.g. "10-K", "10-Q", accession, or slug',
                "form_type": "optional — SEC form type",
                "accession": "optional — accession / report id",
                "section_key": "optional — specific section",
                "text_search": "optional — keyword within report text",
                "auto_collect": "optional bool, default true",
            },
            fn=get_company_report_text,
        ),
        UnifiedTool(
            name="get_crypto_holdings",
            capability="opennews",
            description=(
                "Wallet-visible on-chain holdings evidence for an institution or "
                "EVM address (Blockscout balances — ethereum and similar chains; "
                "not Bitcoin, not beneficial ownership)."
            ),
            parameters={
                "address": "optional 0x wallet address",
                "institution": "optional institution name",
                "chain": "optional chain, e.g. ethereum",
                "token_symbol": "optional token filter, e.g. ETH",
                "token_address": "optional token contract",
                "auto_collect": "optional bool, default true",
                "force_collect": "optional bool, default false",
                "limit": "optional int, default 25",
            },
            fn=get_crypto_holdings,
        ),
        UnifiedTool(
            name="get_crypto_holding_changes",
            capability="opennews",
            description=(
                "On-chain holdings changes between adjacent EVM wallet snapshots "
                "(Blockscout). Prefer get_crypto_holdings first when a fresh "
                "snapshot is needed. Not for Bitcoin addresses."
            ),
            parameters={
                "address": "optional 0x wallet address",
                "institution": "optional institution name",
                "chain": "optional chain",
                "token_symbol": "optional token filter",
                "change_types": 'optional "increase,decrease" or list',
                "auto_collect": "optional bool, default false",
                "limit": "optional int, default 25",
            },
            fn=get_crypto_holding_changes,
        ),
        UnifiedTool(
            name="get_twitter_user",
            capability="opentwitter",
            description=(
                "Use for a known X handle (profile, timeline, followers, deleted "
                "tweets, KOL followers) or X post search. profile is default; "
                "user_tweets is for timelines; search/search_advanced need keywords, "
                "hashtag, or from_user. This is not a market or news search tool."
            ),
            parameters={
                "mode": (
                    "optional — profile (default) | user_tweets | kol_followers | "
                    "follower_events | deleted_tweets | search | search_advanced"
                ),
                "username": (
                    "required for profile/user_tweets/kol_followers/"
                    "follower_events/deleted_tweets; also accepted as from_user "
                    "for search; omit the @"
                ),
                "is_follow": (
                    "optional bool for follower_events — true=new followers "
                    "(default), false=unfollowers"
                ),
                "keywords": "search/search_advanced — X topic keywords (not query)",
                "from_user": "optional — author username without @ (search / search_advanced)",
                "to_user": "optional — reply-to username (search_advanced)",
                "mention_user": "optional — mentioned username (search_advanced)",
                "hashtag": "optional — hashtag without # (search / search_advanced)",
                "exclude_replies": "optional bool (search_advanced)",
                "exclude_retweets": "optional bool (search_advanced)",
                "min_likes": "optional int (search / search_advanced)",
                "min_retweets": "optional int (search_advanced)",
                "min_replies": "optional int (search_advanced)",
                "since_date": "optional YYYY-MM-DD (search_advanced)",
                "until_date": "optional YYYY-MM-DD (search_advanced)",
                "lang": 'optional language code, e.g. "en" (search_advanced)',
                "product": "optional — Top (default) or Latest (search / search_advanced)",
                "limit": "optional int, default 20, max 100",
            },
            fn=get_twitter_user,
        ),
        UnifiedTool(
            name="get_twitter_tweet_by_id",
            capability="opentwitter",
            description=(
                "Use only when a tweet ID is already known from a wake, timeline, "
                "or search. Fetch detail (default), quote tweets, or retweeters; "
                "do not invent IDs or use this for a handle timeline."
            ),
            parameters={
                "mode": "optional — detail (default) | quotes | retweeters",
                "tweet_id": "string, required — tweet ID",
                "limit": "optional int, default 20, max 100 (quotes)",
                "cursor": "optional pagination cursor (retweeters)",
            },
            fn=get_twitter_tweet_by_id,
        ),
        UnifiedTool(
            name="twitter_websearch",
            capability="opentwitter",
            description=(
                "6551/X topic discovery when no handle or tweet ID is known. "
                "Use get_twitter_user search for X posts specifically, "
                "websearch for independent web corroboration, and "
                "search_news_advanced for articles. Do not reload a supplied wake."
            ),
            parameters={
                "query": "string, required — search query",
                "limit": "optional int, default 10, max 100",
            },
            fn=twitter_websearch,
        ),
        UnifiedTool(
            name="websearch",
            capability="web_research",
            description=(
                "Independent general web search for corroboration when sources "
                "are unknown. Use get_twitter_user / twitter_websearch for X, "
                "and search_news_advanced for curated news articles."
            ),
            parameters={
                "queries": "preferred — list of distinct research questions",
                "query": "single-question alternative to queries; one of the two is required",
                "limit": "optional int, default 5, max 20",
            },
            fn=websearch,
        ),
    )
}


def _adopt_manifest_docs() -> None:
    """Make ``services/unified-mcp/src/unified_mcp/manifest.py`` the single source for tool prose.

    The descriptions and parameter specs above and the ones in the manifest were
    two hand-maintained copies of the same table, and they had already drifted in
    both directions: the manifest had lost every ``(search_advanced)`` mode
    annotation from ``get_twitter_user`` and both ``max`` limits, while this file
    still described ``get_smart_money_context`` without the market leaderboard it
    returns. The planner reads the manifest, so a divergence here is invisible
    until an agent picks the wrong tool.

    Only prose is adopted. ``fn`` and ``capability`` stay local — this module
    owns execution, the manifest owns nothing that runs. A name present in one
    table and absent from the other is left alone rather than guessed at; the
    parity test covers that case.
    """
    try:
        from unified_mcp.manifest import TOOL_MANIFEST
    except Exception:  # pragma: no cover - manifest always ships in the image
        logger.warning("unified_mcp.manifest unavailable; using local tool prose")
        return
    for row in TOOL_MANIFEST:
        tool = UNIFIED_MCP_TOOLS.get(str(row.get("name") or ""))
        if tool is None:
            continue
        UNIFIED_MCP_TOOLS[tool.name] = replace(
            tool,
            description=str(row.get("description") or tool.description),
            parameters=dict(row.get("parameters") or tool.parameters),
        )


_adopt_manifest_docs()


def tools_for(names: tuple[str, ...] | list[str]) -> list[UnifiedTool]:
    """Resolve an agent's declared tool subset (unknown names skipped)."""
    return [UNIFIED_MCP_TOOLS[name] for name in names if name in UNIFIED_MCP_TOOLS]


def format_tool_catalog(tools: list[UnifiedTool]) -> str:
    """Prompt-ready catalog of the tools available to one agent."""
    return "\n".join(tool.catalog_entry() for tool in tools)


async def call_unified_tool(
    name: str,
    arguments: dict[str, Any] | None = None,
    *,
    allowed: set[str] | None = None,
) -> dict[str, Any]:
    """Execute one unified MCP tool by name with keyword arguments.

    ``allowed`` enforces an agent's tool subset at execution time:
    calls outside the subset return an error envelope instead of running.
    """
    tool_name = str(name or "").strip()
    tool = UNIFIED_MCP_TOOLS.get(tool_name)
    if tool is None:
        return err(tool_name or "unknown", f"unknown unified MCP tool: {tool_name[:60]!r}")
    if allowed is not None and tool.name not in allowed:
        return err(tool.name, f"tool {tool.name} is not available to this agent")
    args = arguments if isinstance(arguments, dict) else {}
    return await call_vendor_tool(tool.name, args)
