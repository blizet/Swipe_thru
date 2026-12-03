"""Brainstorm's tool registry: every unified MCP tool Brainstorm may call.

Shaped like an orchestrator agent's ``tool_catalog``: names of tools the
unified MCP manifest defines. Brainstorm may use any agent-facing tool, so the
registry lists all of them. An entry says what the tool returns and which
family labels that evidence in ``<live_data>`` and the Evidence panel. The
exact parameter names come from the manifest, so a planned call cannot drift
from what the server accepts.

Nothing here says when or why to use a tool. The manifest's longer
descriptions are written for the orchestrator's wake loop; the Brainstorm
planner picks tools from the question itself.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Final, Iterable

from unified_mcp.manifest import CATALOG_PREAMBLE, TOOL_MANIFEST


@dataclass(frozen=True)
class BrainstormTool:
    name: str
    # Discussion family that labels this tool's evidence ("opennews" -> News).
    family: str
    # What comes back, in one line. Not when or why to call it.
    returns: str


BRAINSTORM_TOOLS: Final[tuple[BrainstormTool, ...]] = (
    # News, on-chain alerts, perp positioning
    BrainstormTool(
        "search_news_advanced",
        "opennews",
        "News articles, on-chain alerts, and perp positioning items: title, "
        "source, engine, impact score, signal, coins, url.",
    ),
    BrainstormTool(
        "get_news_by_signal",
        "opennews",
        "The latest articles carrying one AI trading signal (long, short, or neutral).",
    ),
    BrainstormTool(
        "list_news_types",
        "opennews",
        "The engine:code strings that search_news_advanced accepts as engine_types.",
    ),
    # Companies and filings
    BrainstormTool(
        "search_companies",
        "companies",
        "Company records matching a name, ticker, or CIK.",
    ),
    BrainstormTool(
        "get_company_info",
        "companies",
        "An index of one company's SEC filings, research reports, transcripts, "
        "and financial items.",
    ),
    BrainstormTool(
        "get_company_report_text",
        "companies",
        "The text of one filing, research report, or earnings-call transcript.",
    ),
    # On-chain holdings
    BrainstormTool(
        "get_crypto_holdings",
        "holdings",
        "On-chain token balances for an institution or EVM address.",
    ),
    BrainstormTool(
        "get_crypto_holding_changes",
        "holdings",
        "Changes in an institution's or EVM address's on-chain balances between snapshots.",
    ),
    # X
    BrainstormTool(
        "get_twitter_user",
        "opentwitter",
        "An X profile, a user's posts, or posts matching a keyword search.",
    ),
    BrainstormTool(
        "twitter_websearch",
        "opentwitter",
        "X posts and web hits for a topic query.",
    ),
    BrainstormTool(
        "get_twitter_tweet_by_id",
        "opentwitter",
        "One X post, its quotes, or its retweeters, by a tweet id.",
    ),
    # Web
    BrainstormTool(
        "websearch",
        "web",
        "Web search excerpts with title, url, and date, one search per question.",
    ),
    # Prediction markets
    BrainstormTool(
        "find_markets",
        "markets",
        "Open Polymarket markets for a topic: question, YES/NO prices, liquidity, "
        "volume, end date, condition id.",
    ),
    BrainstormTool(
        "get_event_bundle",
        "markets",
        "An open Polymarket event and its ladder of child markets.",
    ),
    BrainstormTool(
        "get_market_snapshot",
        "markets",
        "Live prices, liquidity, and resolution wording for one market.",
    ),
    BrainstormTool(
        "get_smart_money_context",
        "smart_money",
        "How profitable wallets are positioned in one market: buyers and sellers, "
        "top holders, leaderboard.",
    ),
    BrainstormTool(
        "scan_smart_activity",
        "smart_money",
        "Open markets ranked by activity from profitable wallets: smart wallet "
        "count, smart volume, net buyers.",
    ),
    BrainstormTool(
        "get_wallet_overview",
        "wallets",
        "One Polymarket wallet's PnL, open positions, and recent activity.",
    ),
)

BRAINSTORM_TOOLS_BY_NAME: Final[dict[str, BrainstormTool]] = {
    tool.name: tool for tool in BRAINSTORM_TOOLS
}

# Every family a registry tool reports under, in first-seen order.
BRAINSTORM_TOOL_FAMILIES: Final[tuple[str, ...]] = tuple(
    dict.fromkeys(tool.family for tool in BRAINSTORM_TOOLS)
)

_MANIFEST_PARAMETERS: Final[dict[str, dict[str, str]]] = {
    str(row["name"]): dict(row.get("parameters") or {}) for row in TOOL_MANIFEST
}


def brainstorm_tool_catalog(names: Iterable[str]) -> str:
    """Prompt-ready catalog of the named registry tools, for the planner.

    Leads with the manifest's calling convention (exact parameter names, which
    differ between tools); each row is the registry's one-line return plus the
    manifest's parameter list.
    """
    lines: list[str] = []
    for name in names:
        tool = BRAINSTORM_TOOLS_BY_NAME.get(name)
        if tool is None:
            continue
        params = _MANIFEST_PARAMETERS.get(name) or {}
        param_text = (
            "; ".join(f"{key}: {spec}" for key, spec in params.items()) or "(none)"
        )
        lines.append(f"- {tool.name}: {tool.returns} Parameters: {param_text}")
    if not lines:
        return ""
    return f"{CATALOG_PREAMBLE}\n\n" + "\n".join(lines)
