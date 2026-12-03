"""Route discussion-mode queries to enabled Brainstorm MCP tool families."""
from __future__ import annotations

import re
from enum import Enum

from chat.brainstorm.discussion_query import DiscussionTurn, parse_discussion_turn
from chat.brainstorm.tool_policy import (
    brainstorm_tool_configured,
    brainstorm_tool_enabled,
)

_NEWS_RE = re.compile(
    r"\b(?:news|headline|headlines|breaking|current events?|latest on|what happened|"
    r"what's happening|whats happening|recent (?:news|developments?)|"
    r"any updates? on|important headlines|significant developments|"
    r"bloomberg|reuters|coindesk|listing(?:s)?|liquidation(?:s)?|"
    r"funding(?: rates?)?|open interest|oi change|meme coin|"
    r"(?:hold(?:ing)?|carry(?:ing)?) a short|short squeeze|crowded (?:longs?|shorts?)|"
    r"sec filing|10-?[kq]|earnings|transcript|"
    r"compan(?:y|ies)|search compan|"
    r"bullish signal|bearish signal|impact score|"
    r"high impact|score (?:above|over|>=|>)\s*\d+)\b",
    re.I,
)
# OpenNews on-chain / prediction whale cues → opennews. A bare "whale" lands
# here, not in smart money, which needs a market condition_id. "HL" is the
# common shorthand for Hyperliquid, and capital "rotation" is a flow question.
_OPENNEWS_ONCHAIN_RE = re.compile(
    r"\b(?:hyperliquid|HL|whales?|whale trades?|large positions?|"
    r"on-?chain (?:alert|event|news|flows?)|rotat(?:e|es|ing|ion)|"
    r"prediction signal|insider pattern|cluster entry)\b",
    re.I,
)
# Asks to read the market as it stands now get headlines plus contract odds;
# a bare "right now" gets headlines, instead of an answer from memory alone.
_MARKET_READ_RE = re.compile(
    r"\b(?:read the market|market (?:conditions|regime)|"
    r"current (?:market|conditions|regime))\b",
    re.I,
)
_LIVE_NOW_RE = re.compile(r"\b(?:right now|at the moment|this week|today)\b", re.I)
# Conversational requests for a current situation often omit "news" or "today".
# They still need reporting, especially for legislation and geopolitical events.
_CURRENT_EVENTS_RE = re.compile(
    r"\b(?:what(?:'s| is) going(?: on)?\b(?=\s+(?:in|with|on|around)\b|[?!.,]|$)|"
    r"what(?:'s| is) happening\b)",
    re.I,
)
_TWITTER_RE = re.compile(
    r"(?:@[\w]{1,15}\b)|"
    r"\b(?:twitter|x\.com|tweet(?:s|ing)?|hashtag|social media|"
    r"what(?:'s| is) being said|x post(?:s)?|viral on x)\b",
    re.I,
)
_WEB_RE = re.compile(
    r"\b(?:search\s+the\s+web|web\s+search|google|on\s+the\s+internet|"
    r"outside\s+(?:of\s+)?(?:x|twitter)|browse\s+the\s+web)\b",
    re.I,
)
# Explicit contract-data cues. A bare "market"/"markets" used to be an
# alternative here, which meant almost every brainstorm turn ("what's the
# market reaction", "emerging markets", "my market thesis") forced a planner
# LLM call plus a Predexon fetch that the answer never used. Thesis-shaped
# questions still reach MARKETS through _THESIS_FALLBACK_RE below, so the
# catch-all only cost latency. Keep the bare noun only when it is attached to
# a phrase that means "look up a contract".
_MARKETS_RE = re.compile(
    r"\b(?:polymarket|prediction markets?|odds|condition[_ ]?id|"
    r"will\b.+\bby\b|market odds|implied (?:prob|probability))\b|"
    r"\b(?:market|markets|contract|contracts)\b\s+(?:on|for|about|around)\b|"
    r"\b(?:which|what|any|find|show|list|search)\b[^.?!]{0,40}?\b(?:market|markets|contract|contracts)\b|"
    r"\b(?:market|contract)\s+(?:price|pricing|liquidity|depth|spread|volume|resolution|wording)\b|"
    r"\b(?:market|contract)\s+(?:is\s+)?priced\b|"
    r"\b(?:order\s*book|recent\s+(?:trades|fills))\b|"
    r"\b(?:trading|priced|resolves?|settles?)\s+at\b",
    re.I,
)
_MARKET_DETAIL_RE = re.compile(
    r"\b(?:priced|pricing|current\s+(?:price|odds)|yes\s+price|"
    r"order\s*book|(?:best\s+)?(?:bid|ask)|spread|depth|"
    r"recent\s+(?:trades|fills))\b",
    re.I,
)
_ORDER_FLOW_RE = re.compile(r"\b(?:order\s*book|(?:best\s+)?(?:bid|ask)|spread|depth|recent\s+(?:trades|fills))\b", re.I)
# One market's smart-money positioning, or a scan across markets when the
# question points at none. Do NOT match bare "whale" (that is OpenNews
# Hyperliquid onchain).
_SMART_MONEY_RE = re.compile(
    r"\b(?:smart money|smart-money|smart[- ]?(?:wallets?|traders?)|top holders?|profitable wallets?|"
    r"wallet positioning|holder positioning|"
    r"(?:top|best|biggest|leading|most profitable)\s+(?:\w+\s+){0,2}?(?:wallets?|traders?)|"
    r"(?:wallet|trader)\s+(?:leaderboard|rankings?)|leaderboard)\b",
    re.I,
)
# Thesis / catalyst questions with no explicit family cue.
_THESIS_FALLBACK_RE = re.compile(
    r"\b(?:will|won't|would|could|might|thesis|catalyst|invalidate|"
    r"probability|likely|unlikely|by when|what if|fed|etf|election|"
    r"rate cut|ceasefire|inflation|war|escalation|conflict|sanctions|tariffs?)\b",
    re.I,
)


class DiscussionTool(str, Enum):
    OPENNEWS = "opennews"
    OPENTWITTER = "opentwitter"
    WEB = "web"
    MARKETS = "markets"
    SMART_MONEY = "smart_money"


def market_detail_requested(message: str) -> bool:
    """A question about one contract's current quote or book needs a snapshot."""
    return bool(_MARKET_DETAIL_RE.search(message or ""))


def market_order_flow_requested(message: str) -> bool:
    return bool(_ORDER_FLOW_RE.search(message or ""))


def resolve_discussion_tool_selection(
    message: str | DiscussionTurn,
) -> tuple[list[DiscussionTool], list[str]]:
    """Return configured tools plus matched families unavailable to this user."""
    turn = (
        message
        if isinstance(message, DiscussionTurn)
        else parse_discussion_turn(message)
    )
    if turn.skip_tools or not turn.task:
        return [], []

    text = turn.task
    tools: list[DiscussionTool] = []
    seen: set[DiscussionTool] = set()
    skipped_unconfigured: list[str] = []

    def _add(tool: DiscussionTool) -> None:
        if not brainstorm_tool_enabled(tool.value):
            return
        if not brainstorm_tool_configured(tool.value):
            if tool.value not in skipped_unconfigured:
                skipped_unconfigured.append(tool.value)
            return
        if tool not in seen:
            seen.add(tool)
            tools.append(tool)

    if (
        _NEWS_RE.search(text)
        or _OPENNEWS_ONCHAIN_RE.search(text)
        or _CURRENT_EVENTS_RE.search(text)
    ):
        _add(DiscussionTool.OPENNEWS)
    if _CURRENT_EVENTS_RE.search(text):
        _add(DiscussionTool.WEB)
    if _MARKET_READ_RE.search(text):
        _add(DiscussionTool.OPENNEWS)
        _add(DiscussionTool.MARKETS)
    elif _LIVE_NOW_RE.search(text):
        _add(DiscussionTool.OPENNEWS)
    if _TWITTER_RE.search(text):
        _add(DiscussionTool.OPENTWITTER)
    if _WEB_RE.search(text):
        _add(DiscussionTool.WEB)
    if _MARKETS_RE.search(text):
        _add(DiscussionTool.MARKETS)
    if _SMART_MONEY_RE.search(text):
        _add(DiscussionTool.SMART_MONEY)
        # OpenNews prediction engine also carries SMART_MONEY_TRADE signals.
        _add(DiscussionTool.OPENNEWS)

    # Thesis / event questions with no explicit family → news + markets.
    if not tools and not skipped_unconfigured and _THESIS_FALLBACK_RE.search(text):
        _add(DiscussionTool.OPENNEWS)
        _add(DiscussionTool.MARKETS)

    if skipped_unconfigured and not tools:
        import logging

        logging.getLogger(__name__).warning(
            "discussion tools matched but unconfigured families=%s message=%r",
            skipped_unconfigured,
            text[:120],
        )

    return tools, skipped_unconfigured
