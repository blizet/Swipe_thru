"""Brainstorm adapters: message parsing and provider dispatch.

Every Brainstorm tool runs through ``clients.vendor_tools``, in this process.
The Brainstorm allowlist is enforced before any request leaves the API.
"""
from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

from chat.brainstorm import prep_timing
from chat.brainstorm.discussion_query import split_opennews_topics
from chat.brainstorm.search_terms import search_keywords
from billing.turn_usage import record_tool
from chat.brainstorm.tool_policy import BRAINSTORM_TOOL_ALLOWLIST, withheld_tools
from clients.vendor_tools import call_provider_tool

logger = logging.getLogger(__name__)

_MAX_RESULTS = 8

_COIN_ALIASES: dict[str, str] = {
    "bitcoin": "BTC",
    "btc": "BTC",
    "ethereum": "ETH",
    "eth": "ETH",
    "solana": "SOL",
    "sol": "SOL",
    "ripple": "XRP",
    "xrp": "XRP",
    "dogecoin": "DOGE",
    "doge": "DOGE",
}

_HANDLE_RE = re.compile(r"@([\w]{1,15})")
_HASHTAG_RE = re.compile(r"#([\w]+)")
_CONDITION_ID_RE = re.compile(r"(?<![0-9A-Za-z:_])(0x[a-fA-F0-9]{64})(?![0-9A-Za-z])")
_USER_TWEETS_RE = re.compile(
    r"\b(?:from|by|what(?:'s| is| did)?|tweets? (?:from|by)|"
    r"recent (?:posts?|tweets?) (?:from|by)|posts? (?:from|by))\b",
    re.I,
)

def _extract_coins(message: str) -> list[str]:
    text = (message or "").lower()
    coins: list[str] = []
    for alias, symbol in _COIN_ALIASES.items():
        if re.search(rf"\b{re.escape(alias)}\b", text) and symbol not in coins:
            coins.append(symbol)
    return coins[:3]


def _build_news_query(message: str) -> str:
    return search_keywords(message, "news")


def _extract_handles(message: str) -> list[str]:
    return list(dict.fromkeys(_HANDLE_RE.findall(message or "")))[:3]


def _extract_hashtags(message: str) -> list[str]:
    return list(dict.fromkeys(_HASHTAG_RE.findall(message or "")))[:3]


def _build_twitter_keywords(message: str) -> str:
    text = (message or "").lower()
    text = _HANDLE_RE.sub(" ", text)
    text = _HASHTAG_RE.sub(" ", text)
    return search_keywords(text, "twitter")


def market_search_query(message: str) -> str:
    return search_keywords(message, "markets", max_words=6)


def extract_condition_id(message: str) -> str | None:
    match = _CONDITION_ID_RE.search(message or "")
    return match.group(1).lower() if match else None


def brainstorm_payload(
    result: dict[str, Any],
    *,
    display_tool: str,
) -> dict[str, Any]:
    data = result.get("data")
    if isinstance(data, list):
        rows = data
    elif data is None:
        rows = []
    elif isinstance(data, dict):
        if isinstance(data.get("items"), list):
            rows = data["items"]
        elif isinstance(data.get("results"), list):
            rows = data["results"]
        elif isinstance(data.get("markets"), list):
            # scan_smart_activity: ranked markets under a criteria header.
            rows = data["markets"]
        elif isinstance(data.get("events"), list):
            # get_event_bundle: every event's child-market ladder, flattened.
            events = [e for e in data["events"] if isinstance(e, dict)]
            rows = [
                market
                for event in events
                for market in (event.get("markets") or [])
                if isinstance(market, dict)
            ] or events
        elif isinstance(data.get("market"), dict):
            # get_market_snapshot: the card sits under "market".
            rows = [data["market"]]
        else:
            rows = [data]
    else:
        rows = []
    return {
        "tool": display_tool,
        "success": bool(result.get("success")),
        "data": rows,
        "error": result.get("error"),
    }


async def call_brainstorm_provider(
    tool: str,
    arguments: dict[str, Any],
    *,
    display_tool: str,
) -> dict[str, Any]:
    # Enforce the Brainstorm subset before dispatch: provider credentials are
    # broader than the Brainstorm evidence catalogue.
    name = str(tool or "").strip()
    if name not in BRAINSTORM_TOOL_ALLOWLIST or name in withheld_tools():
        result: dict[str, Any] = {
            "tool": name or "unknown",
            "success": False,
            "data": None,
            "error": f"tool {name} is not available to brainstorm",
        }
        return brainstorm_payload(result, display_tool=display_tool)

    async def dispatch() -> dict[str, Any]:
        # Before the call: a turn cancelled while the vendor works still paid.
        record_tool(name, arguments)
        if name == "find_markets":
            found = await _find_brainstorm_markets(arguments)
        else:
            found = await call_provider_tool(name, arguments)
        return brainstorm_payload(found, display_tool=display_tool)

    # A pass-through for text chat. Voice times each call, gives it its own
    # deadline, and shares fresh or in-flight identical calls in its session.
    return await prep_timing.cached(
        "tool",
        name,
        arguments,
        display_tool,
        dispatch,
        deadline_s=prep_timing.deadline("tool"),
        on_timeout=lambda: {
            "tool": display_tool, "success": False, "data": [], "error": "timed out",
        },
        ok=lambda envelope: bool(envelope.get("success")),
    )


async def _fetch_split_opennews_topics(topics: list[str]) -> dict[str, Any]:
    """Run independent topic searches and merge them into one News envelope."""
    per_topic_limit = max(1, _MAX_RESULTS // len(topics))

    async def _search(topic: str) -> dict[str, Any]:
        args: dict[str, Any] = {"query": search_keywords(topic, "news"), "limit": per_topic_limit}
        coins = _extract_coins(topic)
        if coins:
            args["coins"] = coins
        return await call_brainstorm_provider(
            "search_news_advanced", args, display_tool="opennews"
        )

    envelopes = await asyncio.gather(*[_search(topic) for topic in topics])
    rows: list[dict[str, Any]] = []
    errors: list[str] = []
    succeeded = False
    for envelope in envelopes:
        if envelope.get("success"):
            succeeded = True
            rows.extend(
                row for row in (envelope.get("data") or []) if isinstance(row, dict)
            )
        elif envelope.get("error"):
            errors.append(str(envelope["error"]))
    return {
        "tool": "opennews",
        "success": succeeded,
        "data": rows,
        "error": None if succeeded else "; ".join(errors) or "OpenNews search failed",
    }


_SCORE_RE = re.compile(
    r"\b(?:high[- ]?impact|impact score|score\s*(?:above|over|>=|>)\s*(\d{1,3})|"
    r"above\s+(?:score\s+)?(\d{1,3})|min(?:imum)?\s*score\s*(\d{1,3}))\b",
    re.I,
)
_ENGINE_HINTS = (
    (re.compile(r"\b(?:listings?|listed on|binance listing|coinbase listing)\b", re.I), "listing"),
    (re.compile(r"\b(?:hyperliquid|whale trade|large position|on-?chain alert)\b", re.I), "onchain"),
    (re.compile(r"\b(?:meme coin|memecoin)\b", re.I), "meme"),
    (re.compile(r"\b(?:funding rate|liquidation|oi change|open interest)\b", re.I), "market"),
    (re.compile(r"\b(?:prediction signal|insider pattern|cluster entry)\b", re.I), "prediction"),
)
_SIGNAL_RE = re.compile(r"\b(?:bullish|long signal|signal long)\b", re.I)
_SIGNAL_SHORT_RE = re.compile(r"\b(?:bearish|short signal|signal short)\b", re.I)
_COMPANY_SEARCH_RE = re.compile(
    r"\b(?:search\s+compan(?:y|ies)|compan(?:y|ies)\s+related|"
    r"related\s+compan(?:y|ies)|find\s+compan(?:y|ies)|"
    r"company\s+(?:search|info|filings?)|sec\s+filings?)\b",
    re.I,
)
_COMPANY_KEYWORD_RE = re.compile(
    r"(?:related\s+to|about|for|named|ticker)\s+(.+?)\s*$",
    re.I,
)
# Common aliases where fuzzy company search returns poor matches.
_COMPANY_ALIASES: dict[str, str] = {
    "microtrigger": "MSTR",
    "micro trigger": "MSTR",
    "mstr": "MSTR",
}


def _extract_company_keyword(message: str) -> str:
    text = (message or "").strip()
    match = _COMPANY_KEYWORD_RE.search(text)
    if match:
        keyword = match.group(1).strip(" ?.,!;:\"'")[:80]
    else:
        # "Search companies MicroTrigger" / "company IBM"
        cleaned = re.sub(
            r"\b(?:search|find|show|get|list|related|companies|company|info|"
            r"filings?|sec|ticker|named|about|for|to)\b",
            " ",
            text,
            flags=re.I,
        )
        keyword = " ".join(cleaned.split())[:80]
    alias = _COMPANY_ALIASES.get(keyword.lower().strip())
    return alias or keyword


def _parse_min_score(message: str) -> int | None:
    text = message or ""
    numeric = re.search(
        r"(?:score\s*(?:above|over|>=|>)\s*|above\s+(?:score\s+)?|min(?:imum)?\s*score\s*)(\d{1,3})",
        text,
        re.I,
    )
    if numeric:
        return max(0, min(int(numeric.group(1)), 100))
    if re.search(r"\bhigh[- ]?impact\b", text, re.I):
        return 70
    if re.search(r"\bimpact score\b", text, re.I):
        return 70
    return None


async def fetch_opennews_context(*, message: str) -> dict[str, Any]:
    """Heuristic OpenNews fallback when the planner is empty/unavailable."""
    if _COMPANY_SEARCH_RE.search(message or ""):
        keyword = _extract_company_keyword(message)
        if keyword:
            return await call_brainstorm_provider(
                "search_companies",
                {"keyword": keyword, "limit": _MAX_RESULTS},
                display_tool="opennews",
            )

    min_score = _parse_min_score(message)
    if min_score is not None:
        return await call_brainstorm_provider(
            "search_news_advanced",
            {"min_score": min_score, "limit": _MAX_RESULTS},
            display_tool="opennews",
        )

    if _SIGNAL_RE.search(message or ""):
        return await call_brainstorm_provider(
            "get_news_by_signal",
            {"signal": "long", "limit": _MAX_RESULTS},
            display_tool="opennews",
        )
    if _SIGNAL_SHORT_RE.search(message or ""):
        return await call_brainstorm_provider(
            "get_news_by_signal",
            {"signal": "short", "limit": _MAX_RESULTS},
            display_tool="opennews",
        )

    for pattern, engine in _ENGINE_HINTS:
        if pattern.search(message or ""):
            return await call_brainstorm_provider(
                "search_news_advanced",
                {
                    "engine_types": {engine: []},
                    "limit": _MAX_RESULTS,
                },
                display_tool="opennews",
            )

    topics = split_opennews_topics(message, max_topics=2)
    if topics:
        return await _fetch_split_opennews_topics(topics)

    query = _build_news_query(message)
    coins = _extract_coins(message)
    args: dict[str, Any] = {"limit": _MAX_RESULTS}
    if query:
        args["query"] = query
    if coins:
        args["coins"] = coins
    return await call_brainstorm_provider(
        "search_news_advanced",
        args,
        display_tool="opennews",
    )


_FOLLOWER_EVENTS_RE = re.compile(
    r"\b(?:who\s+(?:followed|unfollowed)|new\s+followers?|unfollowers?|"
    r"follower\s+events?)\b",
    re.I,
)
_UNFOLLOW_RE = re.compile(r"\b(?:unfollow|unfollowed|unfollowers?)\b", re.I)
_DELETED_TWEETS_RE = re.compile(
    r"\b(?:deleted\s+tweets?|what\s+tweets?\s+did\s+.+\s+delete)\b",
    re.I,
)
_KOL_FOLLOWERS_RE = re.compile(r"\b(?:kol\s+followers?|which\s+kols?\b)", re.I)
_PROFILE_RE = re.compile(
    r"\b(?:profile|who\s+is|user\s+info|twitter\s+info)\b",
    re.I,
)


async def fetch_opentwitter_context(*, message: str) -> dict[str, Any]:
    handles = _extract_handles(message)
    hashtags = _extract_hashtags(message)
    keywords = _build_twitter_keywords(message)

    if handles and _FOLLOWER_EVENTS_RE.search(message):
        return await call_brainstorm_provider(
            "get_twitter_user",
            {
                "mode": "follower_events",
                "username": handles[0],
                "is_follow": not bool(_UNFOLLOW_RE.search(message)),
                "limit": _MAX_RESULTS,
            },
            display_tool="opentwitter",
        )
    if handles and _DELETED_TWEETS_RE.search(message):
        return await call_brainstorm_provider(
            "get_twitter_user",
            {
                "mode": "deleted_tweets",
                "username": handles[0],
                "limit": _MAX_RESULTS,
            },
            display_tool="opentwitter",
        )
    if handles and _KOL_FOLLOWERS_RE.search(message):
        return await call_brainstorm_provider(
            "get_twitter_user",
            {"mode": "kol_followers", "username": handles[0]},
            display_tool="opentwitter",
        )
    if len(handles) == 1 and _PROFILE_RE.search(message) and not keywords:
        return await call_brainstorm_provider(
            "get_twitter_user",
            {"mode": "profile", "username": handles[0]},
            display_tool="opentwitter",
        )

    if len(handles) == 1 and (_USER_TWEETS_RE.search(message) or not keywords):
        return await call_brainstorm_provider(
            "get_twitter_user",
            {
                "mode": "search",
                "from_user": handles[0],
                "limit": _MAX_RESULTS,
                "product": "Latest",
            },
            display_tool="opentwitter",
        )
    if hashtags:
        args: dict[str, Any] = {
            "mode": "search",
            "hashtag": hashtags[0],
            "limit": _MAX_RESULTS,
            "product": "Latest",
        }
        if keywords:
            args["keywords"] = keywords
        return await call_brainstorm_provider(
            "get_twitter_user", args, display_tool="opentwitter"
        )
    if handles:
        args = {
            "mode": "search",
            "from_user": handles[0],
            "limit": _MAX_RESULTS,
            "product": "Latest",
        }
        if keywords:
            args["keywords"] = keywords
        return await call_brainstorm_provider(
            "get_twitter_user", args, display_tool="opentwitter"
        )
    if keywords:
        return await call_brainstorm_provider(
            "get_twitter_user",
            {
                "mode": "search",
                "keywords": keywords,
                "limit": _MAX_RESULTS,
                "product": "Top",
            },
            display_tool="opentwitter",
        )
    return {
        "tool": "opentwitter",
        "success": False,
        "data": [],
        "error": "no twitter search terms in message",
    }


async def fetch_markets_context(*, message: str) -> dict[str, Any]:
    condition_id = extract_condition_id(message)
    if condition_id:
        return await call_brainstorm_provider(
            "get_market_snapshot",
            {"condition_id": condition_id},
            display_tool="markets",
        )
    query = market_search_query(message)
    if len(query) < 3:
        return {
            "tool": "markets",
            "success": False,
            "data": [],
            "error": "market query too short",
        }
    return await call_brainstorm_provider(
        "find_markets",
        {"query": query, "limit": 6},
        display_tool="markets",
    )


def _market_query_words(message: str) -> set[str]:
    query_words = set(re.findall(r"[a-z0-9]+", market_search_query(message)))
    if "title" in query_words:
        query_words.remove("title")
        query_words.add("championship")
    if "super" in query_words and "bowl" in query_words:
        query_words.difference_update({"super", "bowl"})
        query_words.add("championship")
    return query_words


def _market_title_words(market: dict[str, Any]) -> set[str]:
    title = str(market.get("question") or market.get("title") or "").lower()
    words = set(re.findall(r"[a-z0-9]+", title))
    if {"super", "bowl"}.issubset(words):
        words.add("championship")
    return words


def _market_match_score(message: str, market: dict[str, Any]) -> int:
    """Prefer the named contract over a related event or conference market."""
    title_words = _market_title_words(market)
    query_words = _market_query_words(message)
    if not query_words:
        return 0
    matched = len(query_words & title_words)
    if matched == 0:
        return 0
    score = matched * 3
    if "afc" in title_words and "afc" not in query_words:
        score -= 5
    if "nfc" in title_words and "nfc" not in query_words:
        score -= 5
    if "championship" in title_words and "championship" in query_words:
        score += 2
    return score


def _names_word(word: str, title: set[str]) -> bool:
    """A title word, not a substring: "war" is not in "Warsaw" or "Awards".

    Words of four letters or more also match their forms ("ukrain" and
    "Ukraine", "rate" and "rates", "russia" and "Russian").
    """
    if word in title:
        return True
    if len(word) < 4:
        return False
    return any(
        len(other) >= 4 and (other.startswith(word) or word.startswith(other))
        for other in title
    )


def _market_is_relevant(query: str, market: dict[str, Any]) -> bool:
    """A market is about the question when its title names the question's
    subject: two of its words, or its only one. A quick broad search must not
    substitute a different contract, and a literal search's substring hits
    ("war" in "Warsaw") must not reach the page."""
    words = _market_query_words(query)
    if not words:
        return False
    title = _market_title_words(market)
    # Year, amount, and conference are identity-bearing parts of a contract.
    required = {
        word for word in words
        if word.isdigit() or word in {"afc", "nfc", "championship", "playoffs"}
    }
    if not required.issubset(title):
        return False
    matched = sum(1 for word in words if _names_word(word, title))
    return matched >= min(2, len(words))


def _relevant_only(result: dict[str, Any], query: str, *, limit: int) -> dict[str, Any]:
    """The search result, keeping only markets about the question."""
    if not result.get("success") or not isinstance(result.get("data"), list):
        return result
    relevant = [
        row for row in result["data"]
        if isinstance(row, dict) and _market_is_relevant(query, row)
    ]
    return {**result, "data": relevant[:limit]}


async def _find_brainstorm_markets(arguments: dict[str, Any]) -> dict[str, Any]:
    """Use a subject anchor, then verify cards against the whole query.

    Market search matches its words literally, adjacent and in order, so
    "bills 2027 championship" misses "Will the Buffalo Bills win the 2027 NFL
    league championship?". A distinctive single term finds that card and the
    word check below confirms it; the full query remains the fallback when the
    broad result has no convincing match. Cards keep the provider's 24-hour
    volume order.
    """
    query = str(arguments.get("query") or "").strip()
    words = market_search_query(query).split()
    try:
        requested = max(1, min(int(arguments.get("limit") or 12), 50))
    except (TypeError, ValueError):
        requested = 12
    if len(words) >= 2 and len(words[0]) >= 4 and words[0].isalpha():
        broad = await call_provider_tool(
            "find_markets", {**arguments, "query": words[0], "limit": 50}
        )
        if not broad.get("success"):
            return broad
        anchored = _relevant_only(broad, query, limit=requested)
        if anchored.get("data"):
            return anchored
    # The full query's own search falls back to ever broader terms, down to
    # its last word, and matches titles by substring: "russia ukraine war"
    # ends up searching "war" and returns Warsaw weather and Academy Awards.
    # Nothing about the question is better than something about another one.
    return _relevant_only(
        await call_provider_tool("find_markets", arguments), query, limit=requested
    )


async def fetch_market_detail_context(
    *, message: str, include_order_flow: bool = False, condition_id: str | None = None
) -> dict[str, Any]:
    """Discover a named market, then fetch its actual current snapshot.

    ``condition_id`` is a market the conversation already found; with one,
    discovery is skipped.
    """
    condition_id = extract_condition_id(message) or condition_id
    if not condition_id:
        query = market_search_query(message)
        if len(query) < 3:
            return {
                "tool": "markets", "success": False, "data": [],
                "error": "market query too short",
            }
        discovery = await call_brainstorm_provider(
            "find_markets", {"query": query, "limit": 12}, display_tool="markets"
        )
        if not discovery.get("success"):
            return discovery
        candidates = [
            row for row in (discovery.get("data") or [])
            if isinstance(row, dict)
            and (row.get("conditionId") or row.get("condition_id"))
            and _market_is_relevant(message, row)
        ]
        ranked = sorted(candidates, key=lambda row: _market_match_score(message, row), reverse=True)
        if not ranked:
            return {
                "tool": "markets", "success": False, "data": [],
                "error": "No matching market found for a live snapshot",
            }
        condition_id = str(ranked[0].get("conditionId") or ranked[0].get("condition_id"))

    snapshot = await call_brainstorm_provider(
        "get_market_snapshot", {"condition_id": condition_id}, display_tool="markets"
    )
    if not snapshot.get("success") or not snapshot.get("data") or not include_order_flow:
        return snapshot

    from chat.brainstorm.market_order_flow import fetch_market_order_flow

    market = snapshot["data"][0]
    if not isinstance(market, dict):
        return snapshot
    flow = await fetch_market_order_flow(condition_id, market)
    return {**snapshot, "data": [{**market, **flow}, *snapshot["data"][1:]]}


async def fetch_smart_money_context(
    *, message: str, condition_id: str | None = None
) -> dict[str, Any]:
    """``condition_id`` is the market a follow-up refers to, when the message
    carries none of its own. With no market, the question is what profitable
    wallets are in across markets ("what are smart wallets buying?")."""
    condition_id = extract_condition_id(message) or condition_id
    if not condition_id:
        return await call_brainstorm_provider(
            "scan_smart_activity",
            {"window": "7d", "limit": 10},
            display_tool="smart_money",
        )
    return await call_brainstorm_provider(
        "get_smart_money_context",
        {"condition_id": condition_id},
        display_tool="smart_money",
    )


async def fetch_web_context(*, message: str) -> dict[str, Any]:
    query = (message or "").strip()[:200]
    if len(query) < 3:
        return {
            "tool": "web",
            "success": False,
            "data": [],
            "error": "web search query too short",
        }
    return await call_brainstorm_provider(
        "websearch",
        {"query": query, "limit": _MAX_RESULTS},
        display_tool="web",
    )
