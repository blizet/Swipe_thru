"""Smart money, leaderboard, and market-context tools."""
from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

from vendors.predexon.client import (
    fetch_market_by_condition_id,
    get_polymarket_cohort_stats,
    get_polymarket_leaderboard,
    get_polymarket_market_leaderboard,
    get_polymarket_smart_activity,
    get_polymarket_smart_money,
    get_polymarket_top_holders,
    get_polymarket_wallet_identities,
    get_polymarket_wallets_filter,
    is_tradeable_open_market,
    markets_from_unified_search,
    normalize_raw_markets,
    polymarket_unified_search,
    predexon_request_context,
)
from vendors.predexon.wallet_tools import normalize_wallet_address

logger = logging.getLogger(__name__)

_CONDITION_ID_RE = re.compile(r"\b(0x[a-fA-F0-9]{64})\b")
_DEFAULT_LIMIT = 20

_STYLE_ALIASES: dict[str, str] = {
    "whale": "WHALE",
    "whales": "WHALE",
    "market maker": "MARKET_MAKER",
    "market makers": "MARKET_MAKER",
    "market_maker": "MARKET_MAKER",
    "active trader": "ACTIVE_TRADER",
    "active traders": "ACTIVE_TRADER",
    "active_trader": "ACTIVE_TRADER",
    "buy and hold": "BUY_AND_HOLD",
    "buy_and_hold": "BUY_AND_HOLD",
    "degen": "DEGEN",
    "degens": "DEGEN",
    "mixed": "MIXED",
    "unknown": "UNKNOWN",
    "high conviction": "HIGH_CONVICTION",
    "contrarian": "CONTRARIAN",
    "value hunter": "VALUE_HUNTER",
}

_SMART_MONEY_NOISE = re.compile(
    r"\b(?:show|get|fetch|find|list|tell|give|me|the|a|an|who|what|where|are|is|"
    r"smart|money|wallets?|traders?|leaderboard|holders?|activity|cohort|stats?|"
    r"top|best|buying|selling|whale|whales|today|now|this|that|market|markets|"
    r"polymarket|predexon|in|on|for|of|about)\b",
    re.IGNORECASE,
)
_WALLET_FROM_USER_RE = re.compile(r"0x[a-fA-F0-9]{40}", re.IGNORECASE)
_ADDRESS_LIKE_RE = re.compile(r"^0x[a-fA-F0-9]{40}$", re.IGNORECASE)


def _coerce_float(value: Any) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _identity_profiles(payload: dict[str, Any]) -> dict[str, dict[str, Any]]:
    profiles = payload.get("profiles")
    if not isinstance(profiles, dict):
        return {}
    return {str(k).lower(): v for k, v in profiles.items() if isinstance(v, dict)}


def _parse_wallet_user(raw: str) -> str:
    """Extract a normalized wallet address from a Predexon user field."""
    match = _WALLET_FROM_USER_RE.search(str(raw or ""))
    if match:
        return match.group(0).lower()
    return normalize_wallet_address(raw) or ""


def _short_address(address: str, *, head: int = 6, tail: int = 4) -> str:
    addr = str(address or "").strip()
    if not addr:
        return "Wallet"
    if addr.startswith("0x") and len(addr) > 2 + head + tail:
        return f"{addr[:2 + head]}…{addr[-tail:]}"
    if len(addr) > head + tail + 1:
        return f"{addr[:head]}…{addr[-tail:]}"
    return addr


def _wallet_label(address: str, profiles: dict[str, dict[str, Any]]) -> str:
    profile = profiles.get(address.lower()) or {}
    name = str(profile.get("display_name") or profile.get("pseudonym") or "").strip()
    if name and not _ADDRESS_LIKE_RE.fullmatch(name):
        return name
    if address:
        return _short_address(address)
    return "Wallet"


def _holder_position_value_usd(entry: dict[str, Any]) -> float:
    """Predexon often returns position_value_usd=0 for low-price outcomes; estimate from shares."""
    value = _coerce_float(entry.get("position_value_usd"))
    if value > 0:
        return value
    shares = _coerce_float(entry.get("position_shares"))
    avg_price = _coerce_float(entry.get("avg_price"))
    if shares > 0 and avg_price > 0:
        return shares * avg_price
    return value


def _wallet_display_name(address: str, profiles: dict[str, dict[str, Any]]) -> str:
    return _wallet_label(address, profiles)


def _normalize_pagination(raw: dict[str, Any]) -> dict[str, Any]:
    pagination = raw.get("pagination") if isinstance(raw.get("pagination"), dict) else {}
    return {
        "limit": int(pagination.get("limit") or 0),
        "count": int(pagination.get("count") or 0),
        "has_more": bool(pagination.get("has_more")),
        "pagination_key": pagination.get("pagination_key"),
    }


def _normalize_trading_styles(raw: dict[str, Any] | None) -> dict[str, Any]:
    styles = raw if isinstance(raw, dict) else {}
    primary = str(styles.get("primary_style") or "").strip()
    labels = [primary.replace("_", " ")] if primary else []
    return {
        "primary_style": primary,
        "labels": [label for label in labels if label],
        "flags": {
            key: bool(value)
            for key, value in styles.items()
            if key.startswith("is_") and value
        },
    }


def _first_metric_float(sources: tuple[dict[str, Any], ...], keys: tuple[str, ...]) -> float:
    for source in sources:
        for key in keys:
            if source.get(key) is not None:
                return _coerce_float(source.get(key))
    return 0.0


def _has_metric_key(sources: tuple[dict[str, Any], ...], keys: tuple[str, ...]) -> bool:
    return any(source.get(key) is not None for source in sources for key in keys)


def _normalize_leaderboard_entry(
    entry: dict[str, Any],
    profiles: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    address = _parse_wallet_user(str(entry.get("user") or ""))
    metrics = entry.get("metrics") if isinstance(entry.get("metrics"), dict) else {}
    market_metrics = entry.get("market_metrics") if isinstance(entry.get("market_metrics"), dict) else {}
    pnl_metrics = entry.get("pnl") if isinstance(entry.get("pnl"), dict) else {}
    metric_sources = (metrics, market_metrics, pnl_metrics, entry)
    realized_keys = ("realized_pnl", "market_realized_pnl", "realized_usd", "realizedPnl", "profit_usd", "pnl_usd")
    total_keys = ("total_pnl", "market_total_pnl", "totalPnl", "net_pnl", "pnl")
    realized_pnl = _first_metric_float(metric_sources, realized_keys)
    total_pnl = (
        _first_metric_float(metric_sources, total_keys)
        if _has_metric_key(metric_sources, total_keys)
        else realized_pnl
    )
    return {
        "address": address,
        "display_name": _wallet_display_name(address, profiles) if address else "",
        "rank": int(entry.get("rank") or 0),
        "realized_pnl": realized_pnl,
        "total_pnl": total_pnl,
        "volume": _first_metric_float(metric_sources, ("volume", "volume_usd", "market_volume")),
        "roi": _first_metric_float(metric_sources, ("roi", "market_roi")),
        "win_rate": _first_metric_float(metric_sources, ("win_rate", "winRate", "market_win_rate")),
        "trades": int(_first_metric_float(metric_sources, ("trades", "trade_count", "market_trades"))),
        "profit_factor": _first_metric_float(metric_sources, ("profit_factor", "profitFactor")),
        "trading_styles": _normalize_trading_styles(entry.get("trading_styles")),
        "entry_edge": _coerce_float(entry.get("entry_edge")) if entry.get("entry_edge") is not None else None,
    }


async def _normalize_leaderboard_entries(
    raw: dict[str, Any],
    *,
    limit: int,
) -> list[dict[str, Any]]:
    entries = raw.get("entries") or raw.get("wallets") or []
    if not isinstance(entries, list):
        return []
    addresses = [
        addr for addr in (
            _parse_wallet_user(str(item.get("user") or ""))
            for item in entries
            if isinstance(item, dict)
        )
        if addr
    ]
    identities = await get_polymarket_wallet_identities(addresses) if addresses else {}
    profiles = _identity_profiles(identities if isinstance(identities, dict) else {})
    normalized = [
        _normalize_leaderboard_entry(item, profiles)
        for item in entries
        if isinstance(item, dict)
    ]
    return normalized[:limit]


def _normalize_holder_entry(
    entry: dict[str, Any],
    profiles: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    address = _parse_wallet_user(str(entry.get("user") or ""))
    side = str(entry.get("side") or "").strip()
    position_value = _holder_position_value_usd(entry)
    shares = _coerce_float(entry.get("position_shares"))
    return {
        "address": address,
        "display_name": _wallet_label(address, profiles) if address else "",
        "rank": int(entry.get("rank") or 0),
        "side": side,
        "side_label": side.capitalize() if side else "",
        "position_shares": shares,
        "position_value_usd": position_value,
        "avg_price": _coerce_float(entry.get("avg_price")),
        "realized_pnl": _coerce_float(entry.get("realized_pnl")),
        "unrealized_pnl": _coerce_float(entry.get("unrealized_pnl")),
        "total_pnl": _coerce_float(entry.get("total_pnl")),
        "trade_count": int(entry.get("trade_count") or 0),
    }


async def _normalize_holder_entries(raw: dict[str, Any], *, limit: int) -> list[dict[str, Any]]:
    entries = raw.get("entries") or []
    if not isinstance(entries, list):
        return []
    addresses = [
        addr for addr in (
            _parse_wallet_user(str(item.get("user") or ""))
            for item in entries
            if isinstance(item, dict)
        )
        if addr
    ]
    identities = await get_polymarket_wallet_identities(addresses) if addresses else {}
    profiles = _identity_profiles(identities if isinstance(identities, dict) else {})
    return [
        _normalize_holder_entry(item, profiles)
        for item in entries[:limit]
        if isinstance(item, dict)
    ]


def _normalize_smart_money_positioning(raw: dict[str, Any]) -> dict[str, Any]:
    return {
        "condition_id": str(raw.get("condition_id") or ""),
        "title": str(raw.get("title") or ""),
        "market_slug": str(raw.get("market_slug") or ""),
        "window": str(raw.get("window") or "all_time"),
        "smart_wallet_count": int(raw.get("smart_wallet_count") or 0),
        "net_buyers": int(raw.get("net_buyers") or 0),
        "net_sellers": int(raw.get("net_sellers") or 0),
        "neutral": int(raw.get("neutral") or 0),
        "net_buyers_pct": _coerce_float(raw.get("net_buyers_pct")),
        "total_smart_volume": _coerce_float(raw.get("total_smart_volume")),
        "total_smart_buy_volume": _coerce_float(raw.get("total_smart_buy_volume")),
        "total_smart_sell_volume": _coerce_float(raw.get("total_smart_sell_volume")),
        "avg_smart_buy_price": _coerce_float(raw.get("avg_smart_buy_price")),
        "avg_smart_sell_price": _coerce_float(raw.get("avg_smart_sell_price")),
        "total_smart_realized_pnl": _coerce_float(raw.get("total_smart_realized_pnl")),
        "total_smart_total_pnl": _coerce_float(raw.get("total_smart_total_pnl")),
        "avg_smart_roi": _coerce_float(raw.get("avg_smart_roi")),
        "avg_smart_win_rate": _coerce_float(raw.get("avg_smart_win_rate")),
    }


def _normalize_smart_activity_market(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "condition_id": str(row.get("condition_id") or ""),
        "title": str(row.get("title") or ""),
        "market_slug": str(row.get("market_slug") or ""),
        "smart_wallet_count": int(row.get("smart_wallet_count") or 0),
        "smart_volume": _coerce_float(row.get("smart_volume")),
        "smart_realized_pnl": _coerce_float(row.get("smart_realized_pnl")),
        "smart_total_pnl": _coerce_float(row.get("smart_total_pnl")),
        "avg_smart_roi": _coerce_float(row.get("avg_smart_roi")),
        "avg_smart_win_rate": _coerce_float(row.get("avg_smart_win_rate")),
        "net_buyers_pct": _coerce_float(row.get("net_buyers_pct")),
    }


async def _smart_activity_market_is_open(row: dict[str, Any]) -> bool:
    """Predexon smart-activity can include expired markets; verify tradeability."""
    cid = str(row.get("condition_id") or "").strip().lower()
    title = str(row.get("title") or "").strip()
    if not cid or not title:
        return False
    try:
        payload = await polymarket_unified_search(title, types="markets", limit=5)
        for item in markets_from_unified_search(payload):
            item_cid = str(item.get("condition_id") or "").strip().lower()
            if item_cid != cid:
                continue
            normalized = normalize_raw_markets([item])
            if normalized:
                return is_tradeable_open_market(normalized[0])
    except Exception:
        logger.exception("smart activity open check failed for %r", title)
    return False


async def _filter_open_smart_activity_rows(
    rows: list[dict[str, Any]],
    *,
    limit: int,
) -> list[dict[str, Any]]:
    if not rows or limit <= 0:
        return []
    flags = await asyncio.gather(*(_smart_activity_market_is_open(row) for row in rows))
    open_rows = [row for row, ok in zip(rows, flags) if ok]
    return [
        _normalize_smart_activity_market(item)
        for item in open_rows[:limit]
    ]


def _normalize_cohort_row(row: dict[str, Any]) -> dict[str, Any]:
    name = str(row.get("cohort_name") or "").strip()
    return {
        "cohort_name": name,
        "cohort_label": name.replace("_", " ").title(),
        "wallet_count": int(row.get("wallet_count") or 0),
        "total_volume": _coerce_float(row.get("total_volume")),
        "total_realized_pnl": _coerce_float(row.get("total_realized_pnl")),
        "avg_realized_pnl": _coerce_float(row.get("avg_realized_pnl")),
        "median_realized_pnl": _coerce_float(row.get("median_realized_pnl")),
        "avg_roi": _coerce_float(row.get("avg_roi")),
        "avg_win_rate": _coerce_float(row.get("avg_win_rate")),
        "avg_profit_factor": _coerce_float(row.get("avg_profit_factor")),
        "avg_trades": _coerce_float(row.get("avg_trades")),
        "profitable_wallet_pct": _coerce_float(row.get("profitable_wallet_pct")),
    }


def extract_condition_id(message: str) -> str | None:
    match = _CONDITION_ID_RE.search(message or "")
    return match.group(1).lower() if match else None


def extract_condition_ids(message: str) -> list[str]:
    return [value.lower() for value in _CONDITION_ID_RE.findall(message or "")]


def extract_trading_style(message: str) -> str | None:
    text = (message or "").lower()
    for phrase, style in sorted(_STYLE_ALIASES.items(), key=lambda item: -len(item[0])):
        if phrase in text:
            return style
    return None


def _market_search_query(message: str) -> str | None:
    text = _SMART_MONEY_NOISE.sub(" ", message or "")
    text = re.sub(r"\s+", " ", text).strip(" ,.-")
    if len(text) < 3:
        return None
    return text[:100]


async def resolve_condition_id_from_message(message: str) -> str | None:
    """Extract a condition ID from text or resolve the top market search hit."""
    direct = extract_condition_id(message)
    if direct:
        return direct
    query = _market_search_query(message)
    if not query:
        return None
    try:
        payload = await polymarket_unified_search(query, types="markets", limit=5)
        markets = markets_from_unified_search(payload)
        if not markets:
            return None
        cid = str(markets[0].get("condition_id") or markets[0].get("conditionId") or "").strip().lower()
        return cid or None
    except Exception:
        logger.exception("market search failed for smart-money query=%r", query)
        return None


async def fetch_market_context(
    condition_id: str,
    *,
    holders_limit: int = _DEFAULT_LIMIT,
    leaderboard_limit: int = _DEFAULT_LIMIT,
    window: str = "all_time",
) -> dict[str, Any]:
    """Top holders, smart-money positioning, and market leaderboard for one market."""
    cid = str(condition_id or "").strip().lower()
    if not cid:
        return {"error": "condition_id is required."}

    with predexon_request_context(phase="market_context", request_id=cid):
        holders_raw, smart_raw, leaderboard_raw, market = await asyncio.gather(
            get_polymarket_top_holders(cid, limit=holders_limit),
            get_polymarket_smart_money(cid, window=window),
            get_polymarket_market_leaderboard(cid, window=window, limit=leaderboard_limit),
            fetch_market_by_condition_id(cid),
            return_exceptions=True,
        )

    errors: list[str] = []
    for label, result in (
        ("top_holders", holders_raw),
        ("smart_money", smart_raw),
        ("market_leaderboard", leaderboard_raw),
    ):
        if isinstance(result, Exception):
            errors.append(f"{label}: {result}")

    holders_payload = holders_raw if isinstance(holders_raw, dict) else {}
    smart_payload = smart_raw if isinstance(smart_raw, dict) else {}
    positioning_raw = smart_payload.get("positioning")
    if isinstance(positioning_raw, dict):
        smart_payload = {**smart_payload, **positioning_raw}
    leaderboard_payload = leaderboard_raw if isinstance(leaderboard_raw, dict) else {}

    holders, leaderboard = await asyncio.gather(
        _normalize_holder_entries(holders_payload, limit=holders_limit),
        _normalize_leaderboard_entries(leaderboard_payload, limit=leaderboard_limit),
    )

    title = (
        str(holders_payload.get("title") or smart_payload.get("title") or "")
        or str((market or {}).get("question") or (market or {}).get("title") or "")
    )
    slug = str(
        holders_payload.get("market_slug")
        or smart_payload.get("market_slug")
        or (market or {}).get("slug")
        or ""
    )

    payload: dict[str, Any] = {
        "condition_id": cid,
        "title": title,
        "market_slug": slug,
        "market": market if isinstance(market, dict) else None,
        "holders": holders,
        "smart_money": _normalize_smart_money_positioning(smart_payload) if smart_payload else {},
        "market_leaderboard": leaderboard,
        "window": str(leaderboard_payload.get("window") or window),
        "pagination": {
            "holders": _normalize_pagination(holders_payload),
            "market_leaderboard": _normalize_pagination(leaderboard_payload),
        },
    }
    if errors:
        payload["partial_errors"] = errors
    return payload


async def fetch_wallet_leaderboard(
    *,
    sort_by: str = "total_pnl",
    window: str = "all_time",
    style: str | None = None,
    exclude_style: str | None = None,
    limit: int = _DEFAULT_LIMIT,
    pagination_key: str | None = None,
    **filters: Any,
) -> dict[str, Any]:
    """Global smart-wallet leaderboard."""
    with predexon_request_context(phase="wallet_leaderboard"):
        raw = await get_polymarket_leaderboard(
            sort_by=sort_by,
            window=window,
            style=style,
            exclude_style=exclude_style,
            limit=limit,
            pagination_key=pagination_key,
            **filters,
        )
    wallets = await _normalize_leaderboard_entries(raw, limit=limit)
    return {
        "source": "leaderboard",
        "window": str(raw.get("window") or window),
        "sort_by": str(raw.get("sort_by") or sort_by),
        "style": style,
        "exclude_style": exclude_style,
        "wallets": wallets,
        "pagination": _normalize_pagination(raw),
    }


async def fetch_wallets_filter(
    markets: list[str] | str,
    *,
    market_logic: str = "OR",
    sort_by: str = "total_pnl",
    window: str = "all_time",
    limit: int = _DEFAULT_LIMIT,
    pagination_key: str | None = None,
    **filters: Any,
) -> dict[str, Any]:
    """Wallets filtered by shared market participation."""
    with predexon_request_context(phase="wallets_filter"):
        raw = await get_polymarket_wallets_filter(
            markets,
            market_logic=market_logic,
            sort_by=sort_by,
            window=window,
            limit=limit,
            pagination_key=pagination_key,
            **filters,
        )
    wallets = await _normalize_leaderboard_entries(raw, limit=limit)
    market_ids = raw.get("markets") if isinstance(raw.get("markets"), list) else []
    return {
        "source": "wallets_filter",
        "markets": market_ids,
        "market_logic": str(raw.get("market_logic") or market_logic),
        "window": str(raw.get("window") or window),
        "sort_by": str(raw.get("sort_by") or sort_by),
        "wallets": wallets,
        "pagination": _normalize_pagination(raw),
    }


async def fetch_smart_money_feed(
    *,
    status: str = "open",
    sort_by: str = "smart_volume",
    window: str = "all_time",
    limit: int = _DEFAULT_LIMIT,
    pagination_key: str | None = None,
    **filters: Any,
) -> dict[str, Any]:
    """Markets where smart wallets are currently active (open markets by default)."""
    target_limit = max(1, int(limit))
    status_value = str(status or "open").strip().lower() or "open"
    want_open = status_value == "open"
    prefetch = min(max(target_limit * 5, target_limit), 100) if want_open else target_limit
    next_key = pagination_key
    markets: list[dict[str, Any]] = []
    last_raw: dict[str, Any] = {}

    with predexon_request_context(phase="smart_money_feed"):
        while len(markets) < target_limit:
            last_raw = await get_polymarket_smart_activity(
                status=status_value,
                sort_by=sort_by,
                window=window,
                limit=prefetch if want_open else target_limit,
                pagination_key=next_key,
                **filters,
            )
            rows = [
                item for item in (last_raw.get("markets") or [])
                if isinstance(item, dict)
            ]
            if not rows:
                break
            if want_open:
                batch = await _filter_open_smart_activity_rows(
                    rows,
                    limit=target_limit - len(markets),
                )
                markets.extend(batch)
            else:
                markets.extend(
                    _normalize_smart_activity_market(item)
                    for item in rows[: target_limit - len(markets)]
                )

            pagination = last_raw.get("pagination") if isinstance(last_raw.get("pagination"), dict) else {}
            if len(markets) >= target_limit or not pagination.get("has_more"):
                break
            next_key = pagination.get("pagination_key")
            if not next_key:
                break

    return {
        "window": str(last_raw.get("window") or window),
        "sort_by": str(last_raw.get("sort_by") or sort_by),
        "status": str(last_raw.get("status") or status_value),
        "smart_wallet_criteria": last_raw.get("smart_wallet_criteria") or {},
        "markets": markets[:target_limit],
        "pagination": _normalize_pagination(last_raw),
    }


async def fetch_cohort_stats(
    *,
    min_trades: int | None = None,
    window: str = "all_time",
) -> dict[str, Any]:
    """Aggregate performance stats by trading-style cohort."""
    with predexon_request_context(phase="cohort_stats"):
        raw = await get_polymarket_cohort_stats(min_trades=min_trades, window=window)
    rows = raw.get("cohorts") or []
    cohorts = [_normalize_cohort_row(item) for item in rows if isinstance(item, dict)]
    return {
        "window": str(raw.get("window") or window),
        "total_wallets": int(raw.get("total_wallets") or 0),
        "cohorts": cohorts,
    }


def build_market_context_reply(payload: dict[str, Any]) -> str:
    title = str(payload.get("title") or payload.get("condition_id") or "this market")
    smart = payload.get("smart_money") if isinstance(payload.get("smart_money"), dict) else {}
    net_pct = _coerce_float(smart.get("net_buyers_pct")) * 100
    holder_count = len(payload.get("holders") or [])
    trader_count = len(payload.get("market_leaderboard") or [])
    lines = [f"Smart money context for {title}."]
    if smart:
        lines.append(
            f"Smart wallets: {int(smart.get('smart_wallet_count') or 0)} tracked; "
            f"net buyers {net_pct:.0f}%."
        )
    lines.append(f"Top holders: {holder_count}. Market leaderboard: {trader_count} traders.")
    return "\n".join(lines)


def build_wallet_leaderboard_reply(payload: dict[str, Any]) -> str:
    wallets = payload.get("wallets") or []
    source = str(payload.get("source") or "leaderboard")
    style = payload.get("style")
    label = f" ({style.replace('_', ' ').title()})" if style else ""
    return f"Top {len(wallets)} wallets from {source}{label}."


def build_smart_money_feed_reply(payload: dict[str, Any]) -> str:
    markets = payload.get("markets") or []
    status = str(payload.get("status") or "open").strip().lower()
    scope = "open markets" if status == "open" else f"{status} markets"
    return f"Smart wallet activity across {len(markets)} {scope} right now."


def build_cohort_stats_reply(payload: dict[str, Any]) -> str:
    cohorts = payload.get("cohorts") or []
    return f"Trading-style cohort comparison across {len(cohorts)} groups."
