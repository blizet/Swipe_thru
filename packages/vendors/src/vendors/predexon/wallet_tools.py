"""Wallet detail and similar-wallet tools."""
from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

from vendors.predexon.client import (
    get_polymarket_activity,
    get_polymarket_all_positions_paginated,
    get_polymarket_similar_wallets,
    get_polymarket_wallet_cluster,
    get_polymarket_wallet_identities,
    get_polymarket_wallet_profile,
    normalize_raw_markets,
    predexon_request_context,
)

from formatting.prose import sanitize_prose_no_dashes

logger = logging.getLogger(__name__)

_WALLET_RE = re.compile(r"^0x[a-fA-F0-9]{40}$")

_PERFORMANCE_WINDOWS = (
    ("one_day", "1 day"),
    ("seven_day", "7 day"),
    ("thirty_day", "1 month"),
    ("one_year", "1 year"),
    ("all_time", "All time"),
)
_RECENT_SETTLEMENTS_LIMIT = 20
_TOP_WINS_LIMIT = 5

_THEME_KEYWORDS: dict[str, tuple[str, ...]] = {
    "geopolitics": (
        "iran", "israel", "ukraine", "russia", "ceasefire", "peace deal", "peace agreement",
        "diplomacy", "diplomatic", " war ", "nato", "hamas", "hezbollah", "election",
        "scotus", "trump", "biden", "china", "taiwan", "sanctions", "blockade", "gaza",
        "geopolit", "strike", "nuclear", "invasion", "conflict", "treaty",
    ),
    "crypto": (
        "bitcoin", "btc", "ethereum", " eth", "crypto", "solana", "microtrigger",
        "coinbase", "defi", "token",
    ),
    "sports": (
        "nba", "nfl", "mlb", "super bowl", "world cup", "ufc", "tennis", " f1 ",
        "mvp", "championship", "playoffs",
    ),
    "finance": (
        "fed ", "interest rate", "gdp", "inflation", "s&p", "stock", "treasury",
        "recession", "earnings", "ipo",
    ),
    "tech": (
        "openai", "apple", "google", "meta", " ai ", "artificial intelligence",
        "spacex", "microsoft", "nvidia",
    ),
}

_EVENT_CLUSTERS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("US Iran diplomacy", (
        "us-iran", "us iran", "u.s. iran", "iran permanent", "iran ceasefire",
        "iran blockade", "iran nuclear", "iran deal", "strike iran",
    )),
    ("Russia Ukraine", ("ukraine", "russia-ukraine", "ukraine ceasefire", "putin")),
    ("Israel Gaza", ("israel", "gaza", "hamas", "hezbollah", "netanyahu")),
    ("US elections", ("presidential", "democratic nominee", "republican nominee", "electoral")),
)


def normalize_wallet_address(address: str) -> str | None:
    value = str(address or "").strip().lower()
    return value if _WALLET_RE.match(value) else None


def _coerce_float(value: Any) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _identity_profiles(payload: dict[str, Any]) -> dict[str, dict[str, Any]]:
    profiles = payload.get("profiles")
    if not isinstance(profiles, dict):
        return {}
    return {
        str(k).lower(): v
        for k, v in profiles.items()
        if isinstance(v, dict)
    }


def _wallet_display_name(address: str, profiles: dict[str, dict[str, Any]]) -> str:
    profile = profiles.get(address.lower()) or {}
    name = str(profile.get("display_name") or profile.get("pseudonym") or "").strip()
    return name or address


def _is_open_position(item: dict[str, Any]) -> bool:
    market = item.get("market") if isinstance(item.get("market"), dict) else {}
    status = str(market.get("status") or "").strip().lower()
    if status == "open":
        return True
    shares = _coerce_float((item.get("position") or {}).get("shares"))
    return status not in {"resolved_win", "resolved_loss", "closed"} and shares > 0


def _normalize_window_metrics(metrics: dict[str, Any]) -> dict[str, Any]:
    windows: dict[str, Any] = {}
    for key, label in _PERFORMANCE_WINDOWS:
        if key not in metrics and key != "all_time":
            continue
        block = metrics.get(key) if isinstance(metrics.get(key), dict) else {}
        windows[label] = {
            "realized_pnl": _coerce_float(block.get("realized_pnl")),
            "total_pnl": _coerce_float(block.get("total_pnl")),
            "volume": _coerce_float(block.get("volume")),
            "roi": _coerce_float(block.get("roi")),
            "win_rate": _coerce_float(block.get("win_rate")),
            "trades": int(block.get("trades") or 0),
            "positions_closed": int(block.get("positions_closed") or 0),
        }
    return windows


def _format_usd(value: Any) -> str:
    v = _coerce_float(value)
    sign = "-" if v < 0 else ""
    abs_v = abs(v)
    if abs_v >= 1_000_000:
        return f"{sign}${abs_v / 1_000_000:.2f}M"
    if abs_v >= 1_000:
        return f"{sign}${abs_v / 1_000:.1f}k"
    return f"{sign}${abs_v:.2f}"


def _performance_window_lines(windows: dict[str, Any]) -> list[str]:
    lines = ["", "Performance (realized PnL):"]
    for _, label in _PERFORMANCE_WINDOWS:
        block = windows.get(label)
        if not isinstance(block, dict):
            continue
        lines.append(f"{label}: {_format_usd(block.get('realized_pnl'))}")
    return lines


def _performance_flags(windows: dict[str, Any]) -> dict[str, bool]:
    all_time = windows.get("All time") or {}
    seven = windows.get("7 day") or {}
    all_time_pnl = _coerce_float(all_time.get("realized_pnl"))
    seven_pnl = _coerce_float(seven.get("realized_pnl"))
    return {
        "currently_cold": all_time_pnl > 0 and seven_pnl < 0,
        "recent_outperforms_history": all_time_pnl < 0 and seven_pnl > 0,
    }


def _closed_positions_for_insights(payload: dict[str, Any]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for item in payload.get("positions") or []:
        if not isinstance(item, dict):
            continue
        market = item.get("market") if isinstance(item.get("market"), dict) else {}
        status = str(market.get("status") or "").strip().lower()
        if status not in {"resolved_win", "resolved_loss", "closed"}:
            continue
        pnl = item.get("pnl") if isinstance(item.get("pnl"), dict) else {}
        rows.append({
            "title": str(market.get("title") or ""),
            "condition_id": str(market.get("condition_id") or "").strip().lower(),
            "realized_usd": _coerce_float(pnl.get("realized_usd") or pnl.get("realized_pnl")),
        })
    rows.sort(key=lambda row: -_coerce_float(row.get("realized_usd")))
    return rows


def _unique_titles(*sources: list[dict[str, Any]]) -> list[str]:
    seen: set[str] = set()
    titles: list[str] = []
    for source in sources:
        for row in source:
            if not isinstance(row, dict):
                continue
            title = str(row.get("title") or "").strip()
            if not title or title in seen:
                continue
            seen.add(title)
            titles.append(title)
    return titles


def _describe_account_scale(
    settlements: list[dict[str, Any]],
    open_positions: list[dict[str, Any]],
    balance: float | None,
    *,
    account_name: str = "",
) -> str:
    redeem_sizes = [
        _coerce_float(row.get("amount_usd") or row.get("redeemed_usd"))
        for row in settlements
        if isinstance(row, dict)
    ]
    open_sizes = [_coerce_float(row.get("value_usd")) for row in open_positions if isinstance(row, dict)]
    max_redeem = max(redeem_sizes) if redeem_sizes else 0.0
    max_open = max(open_sizes) if open_sizes else 0.0
    avg_open = sum(open_sizes) / len(open_sizes) if open_sizes else 0.0
    bal = _coerce_float(balance)
    name_bit = f" ({account_name})" if account_name else ""

    if max_redeem >= 250_000 or bal >= 500_000 or max_open >= 100_000:
        lead = f"This is a whale scale account{name_bit} with six and seven figure position sizes"
    elif max_redeem >= 50_000 or bal >= 100_000 or max_open >= 25_000:
        lead = f"This is a large account{name_bit} that regularly puts serious size into markets"
    elif max_redeem >= 5_000 or avg_open >= 1_000:
        lead = f"This account{name_bit} trades with meaningful size, well above casual retail tickets"
    else:
        lead = f"This account{name_bit} trades at relatively modest retail sizing"

    examples: list[str] = []
    for row in sorted(settlements, key=lambda item: -_coerce_float(item.get("amount_usd")))[:2]:
        if not isinstance(row, dict):
            continue
        usd = _coerce_float(row.get("amount_usd") or row.get("redeemed_usd"))
        if usd < 10_000:
            continue
        title = str(row.get("title") or "a recent market").strip()
        if len(title) > 72:
            title = title[:69] + "…"
        examples.append(f"{title} ({_format_usd(usd)} redeemed)")

    if examples:
        return f"{lead}. For example, {examples[0]}" + (f" and {examples[1]}" if len(examples) > 1 else "") + "."
    return f"{lead}."


def _describe_market_focus(titles: list[str]) -> str:
    if not titles:
        return ""
    scores: dict[str, int] = {}
    for theme, keywords in _THEME_KEYWORDS.items():
        count = sum(
            1 for title in titles
            if any(keyword in f" {title.lower()} " for keyword in keywords)
        )
        if count:
            scores[theme] = count

    if not scores:
        return "Their market mix is broad without one obvious specialty."

    ranked = sorted(scores.items(), key=lambda item: -item[1])
    top_theme, top_count = ranked[0]
    total = len(titles)
    share = top_count / total if total else 0.0

    labels = {
        "geopolitics": "geopolitical event trading",
        "crypto": "crypto markets",
        "sports": "sports markets",
        "finance": "macro and finance",
        "tech": "tech and AI markets",
    }
    focus = labels.get(top_theme, top_theme.replace("_", " "))

    if share >= 0.45 and len(ranked) > 1 and ranked[1][1] <= top_count * 0.35:
        return f"The book is heavily tilted toward {focus} ({top_count} of {total} tracked markets)."

    if share >= 0.3:
        secondary = labels.get(ranked[1][0], ranked[1][0]) if len(ranked) > 1 else ""
        if secondary and ranked[1][1] >= 2:
            return f"They mainly trade {focus}, with secondary exposure to {secondary}."
        return f"They mainly trade {focus}."

    return "They spread activity across several themes rather than one narrow niche."


def _describe_correlated_bets(titles: list[str]) -> str:
    clusters: list[tuple[str, int]] = []
    for label, triggers in _EVENT_CLUSTERS:
        matches = {
            title for title in titles
            if any(trigger in title.lower() for trigger in triggers)
        }
        if len(matches) >= 3:
            clusters.append((label, len(matches)))

    if not clusters:
        return ""

    clusters.sort(key=lambda item: -item[1])
    label, count = clusters[0]
    if len(clusters) > 1:
        other = clusters[1][0]
        return (
            f"They often ladder correlated markets around the same story, especially {label} "
            f"({count} related titles) and {other}."
        )
    return (
        f"They often ladder correlated markets around the same story, especially {label} "
        f"({count} related titles), instead of single one off bets."
    )


def _top_profit_bets(
    settlements: list[dict[str, Any]],
    closed_positions: list[dict[str, Any]],
    *,
    limit: int = _TOP_WINS_LIMIT,
) -> list[tuple[str, float]]:
    best: dict[str, tuple[str, float]] = {}
    for row in settlements:
        if not isinstance(row, dict):
            continue
        profit = _optional_float(row.get("profit_usd"))
        if profit is None or profit <= 0:
            continue
        cid = str(row.get("condition_id") or row.get("title") or "").strip().lower()
        title = str(row.get("title") or "Untitled market").strip()
        prev = best.get(cid)
        if not prev or profit > prev[1]:
            best[cid] = (title, profit)

    for row in closed_positions:
        if not isinstance(row, dict):
            continue
        profit = _coerce_float(row.get("realized_usd"))
        if profit <= 0:
            continue
        cid = str(row.get("condition_id") or row.get("title") or "").strip().lower()
        title = str(row.get("title") or "Untitled market").strip()
        prev = best.get(cid)
        if not prev or profit > prev[1]:
            best[cid] = (title, profit)

    ranked = sorted(best.values(), key=lambda item: -item[1])
    return ranked[:limit]


def build_wallet_activity_insights(
    *,
    settlements: list[dict[str, Any]],
    open_positions: list[dict[str, Any]],
    closed_positions: list[dict[str, Any]],
    balance: float | None,
    account_name: str = "",
    performance_flags: dict[str, bool],
) -> str:
    """Concise narrative about sizing, focus, and correlated betting from fetched data."""
    titles = _unique_titles(settlements, open_positions, closed_positions)
    paragraphs: list[str] = [
        _describe_account_scale(settlements, open_positions, balance, account_name=account_name),
        _describe_market_focus(titles),
    ]

    correlated = _describe_correlated_bets(titles)
    if correlated:
        paragraphs.append(correlated)

    if performance_flags.get("currently_cold"):
        paragraphs.append("Recent performance is softer than the longer term track record.")
    elif performance_flags.get("recent_outperforms_history"):
        paragraphs.append("Recent results look stronger than the longer term baseline.")

    top_wins = _top_profit_bets(settlements, closed_positions)
    if top_wins:
        win_bits = []
        for title, profit in top_wins:
            short = title if len(title) <= 64 else title[:61] + "…"
            win_bits.append(f"{short} ({_format_usd(profit)})")
        paragraphs.append(f"Biggest wins include {', '.join(win_bits)}.")

    return " ".join(part.strip() for part in paragraphs if part.strip())


def _open_position_invested_usd(
    *,
    position: dict[str, Any],
    current: dict[str, Any],
    pnl: dict[str, Any],
) -> float:
    for source in (position, current, pnl):
        for key in ("cost_usd", "initial_value_usd", "invested_usd", "amount_usd"):
            val = _optional_float(source.get(key))
            if val is not None and val > 0:
                return val
    shares = _coerce_float(position.get("shares"))
    avg_entry = _coerce_float(position.get("avg_entry_price"))
    if shares > 0 and avg_entry > 0:
        return shares * avg_entry
    value_usd = _coerce_float(current.get("value_usd"))
    unrealized = _coerce_float(pnl.get("unrealized_usd"))
    if value_usd or unrealized:
        return max(0.0, value_usd - unrealized)
    return 0.0


def _normalize_open_positions(payload: dict[str, Any]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for item in payload.get("positions") or []:
        if not isinstance(item, dict) or not _is_open_position(item):
            continue
        market = item.get("market") if isinstance(item.get("market"), dict) else {}
        position = item.get("position") if isinstance(item.get("position"), dict) else {}
        current = item.get("current") if isinstance(item.get("current"), dict) else {}
        pnl = item.get("pnl") if isinstance(item.get("pnl"), dict) else {}
        condition_id = str(market.get("condition_id") or "")
        title = str(market.get("title") or "")
        market_slug = str(market.get("market_slug") or "")
        snapshots = normalize_raw_markets([market]) if market else []
        market_detail = snapshots[0] if snapshots else None
        if market_detail is None and (title or condition_id):
            side = str(market.get("side_label") or market.get("side") or "").strip()
            current_price = _coerce_float(current.get("price"))
            outcomes: list[str] = []
            prices: list[float] = []
            if side and current_price > 0:
                outcomes = ["Yes", "No"]
                if side.lower() == "yes":
                    prices = [current_price, max(0.0, 1.0 - current_price)]
                elif side.lower() == "no":
                    prices = [max(0.0, 1.0 - current_price), current_price]
            market_detail = {
                "question": title or "Untitled market",
                "conditionId": condition_id,
                "slug": market_slug,
                "status": str(market.get("status") or "open"),
                "outcomes": outcomes,
                "outcomePrices": prices,
            }
        rows.append({
            "condition_id": condition_id,
            "title": title,
            "market_slug": market_slug,
            "side": str(market.get("side_label") or market.get("side") or ""),
            "avg_entry_price": _coerce_float(position.get("avg_entry_price")),
            "current_price": _coerce_float(current.get("price")),
            "shares": _coerce_float(position.get("shares")),
            "value_usd": _coerce_float(current.get("value_usd")),
            "invested_usd": _open_position_invested_usd(position=position, current=current, pnl=pnl),
            "unrealized_usd": _coerce_float(pnl.get("unrealized_usd")),
            "unrealized_pct": _coerce_float(pnl.get("unrealized_pct")),
            "market_detail": market_detail,
        })

    rows.sort(key=lambda row: -abs(_coerce_float(row.get("unrealized_usd"))))
    return rows


def _optional_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _activity_side(item: dict[str, Any]) -> str:
    return str(item.get("side") or item.get("type") or item.get("action") or "").strip().upper()


def _activity_shares(item: dict[str, Any]) -> float:
    norm = _optional_float(item.get("shares_normalized"))
    if norm is not None and norm > 0:
        return norm
    val = _optional_float(item.get("shares") or item.get("size") or item.get("amount"))
    return val if val is not None else 0.0


def _activity_usd(item: dict[str, Any], *, shares: float, price: float) -> float:
    for key in ("amount_usd", "usdc_amount", "value_usd", "usdcSize", "usdc_size"):
        val = _optional_float(item.get(key))
        if val is not None and val > 0:
            return val
    if shares > 0 and price > 0:
        return shares * price
    return 0.0


def _explicit_profit(item: dict[str, Any], *, shares: float, amount_usd: float, price: float) -> float | None:
    """Use API-provided profit when present on the activity row."""
    pnl_block = item.get("pnl") if isinstance(item.get("pnl"), dict) else {}
    for src in (item, pnl_block):
        for key in (
            "realized_pnl", "realized_usd", "profit_usd", "pnl_usd", "profit", "net_pnl",
            "realizedPnl", "cashPnl",
        ):
            val = _optional_float(src.get(key))
            if val is not None:
                return val

    cost = _optional_float(
        item.get("cost_usd")
        or item.get("cost")
        or item.get("total_cost")
        or item.get("initial_value_usd")
        or item.get("amount_in_usd")
        or item.get("totalBought")
    )
    avg = _optional_float(item.get("avg_price") or item.get("avgPrice") or item.get("avg_entry_price"))
    if cost is not None and cost > 0 and amount_usd > 0:
        return amount_usd - cost
    if avg is not None and avg > 0 and shares > 0 and amount_usd > 0:
        return amount_usd - (shares * avg)
    return None


def _settlement_row(item: dict[str, Any], *, profit_usd: float | None, amount_usd: float, price: float) -> dict[str, Any]:
    return {
        "title": str(item.get("title") or item.get("market_title") or ""),
        "market_slug": str(item.get("market_slug") or ""),
        "condition_id": str(item.get("condition_id") or ""),
        "side": "REDEEM",
        "outcome": str(item.get("outcome") or item.get("outcome_name") or ""),
        "price": price,
        "amount_usd": amount_usd,
        "redeemed_usd": amount_usd,
        "profit_usd": profit_usd,
        "won": price >= 0.99,
        "lost": price <= 0.01,
        "timestamp": int(item.get("timestamp") or 0),
    }


def _compute_redeem_settlements(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Walk buy/sell/redeem chronologically and derive realized profit per settlement."""
    activities = [item for item in (payload.get("activities") or []) if isinstance(item, dict)]
    activities.sort(key=lambda item: int(item.get("timestamp") or 0))

    lots: dict[str, dict[str, float]] = {}
    settlements: list[dict[str, Any]] = []

    for item in activities:
        side = _activity_side(item)
        cid = str(item.get("condition_id") or "").strip().lower()
        price = _coerce_float(item.get("price"))
        shares = _activity_shares(item)
        usd = _activity_usd(item, shares=shares, price=price)

        if side == "BUY" and cid:
            lot = lots.setdefault(cid, {"shares": 0.0, "cost_usd": 0.0})
            buy_usd = usd if usd > 0 else shares * price
            lot["shares"] += shares
            lot["cost_usd"] += buy_usd
            continue

        if side == "SELL" and cid:
            lot = lots.get(cid)
            if not lot or lot["shares"] <= 0:
                continue
            sold = shares if shares > 0 else (usd / price if price > 0 else 0.0)
            if sold <= 0:
                sold = lot["shares"]
            sold = min(sold, lot["shares"])
            avg = lot["cost_usd"] / lot["shares"]
            lot["cost_usd"] -= avg * sold
            lot["shares"] -= sold
            continue

        if side != "REDEEM":
            continue

        profit_usd = _explicit_profit(item, shares=shares, amount_usd=usd, price=price)
        lot = lots.get(cid) if cid else None

        redeem_shares = shares
        if redeem_shares <= 0 and price >= 0.99 and usd > 0:
            redeem_shares = usd

        if lot and lot["shares"] > 0:
            if redeem_shares <= 0:
                redeem_shares = lot["shares"]
            redeem_shares = min(redeem_shares, lot["shares"])
            avg_cost = lot["cost_usd"] / lot["shares"]
            cost_basis = avg_cost * redeem_shares
            payout = usd if usd > 0 else redeem_shares * (1.0 if price >= 0.99 else price)
            computed = payout - cost_basis
            if profit_usd is None:
                profit_usd = computed
            lot["cost_usd"] -= avg_cost * redeem_shares
            lot["shares"] -= redeem_shares
        elif profit_usd is None and price <= 0.01 and lot and lot["cost_usd"] > 0:
            loss_shares = redeem_shares if redeem_shares > 0 else lot["shares"]
            loss_shares = min(loss_shares, lot["shares"])
            avg_cost = lot["cost_usd"] / lot["shares"]
            profit_usd = -(avg_cost * loss_shares)
            lot["cost_usd"] -= avg_cost * loss_shares
            lot["shares"] -= loss_shares

        settlements.append(_settlement_row(item, profit_usd=profit_usd, amount_usd=usd, price=price))

    settlements.sort(key=lambda row: -int(row.get("timestamp") or 0))
    return settlements


def _normalize_redeem_timeline(payload: dict[str, Any]) -> list[dict[str, Any]]:
    return _compute_redeem_settlements(payload)


def _normalize_recent_activity(payload: dict[str, Any]) -> list[dict[str, Any]]:
    return _compute_redeem_settlements(payload)


def _positions_realized_lookup(payload: dict[str, Any]) -> tuple[dict[tuple[str, int], float], dict[str, float]]:
    """Map closed positions to realized PnL (Predexon exposes this on pnl.realized_usd)."""
    by_key: dict[tuple[str, int], float] = {}
    by_condition: dict[str, float] = {}
    for item in payload.get("positions") or []:
        if not isinstance(item, dict):
            continue
        market = item.get("market") if isinstance(item.get("market"), dict) else {}
        status = str(market.get("status") or "").strip().lower()
        position = item.get("position") if isinstance(item.get("position"), dict) else {}
        shares = _optional_float(position.get("shares"))
        pnl = item.get("pnl") if isinstance(item.get("pnl"), dict) else {}
        realized = _optional_float(pnl.get("realized_usd") or pnl.get("realized_pnl"))
        settled = status in {"resolved_win", "resolved_loss", "closed"}
        if not settled and not (realized is not None and shares is not None and shares <= 0):
            continue
        cid = str(market.get("condition_id") or "").strip().lower()
        if not cid or realized is None:
            continue
        ts = int(item.get("last_updated_at") or 0)
        if ts:
            by_key[(cid, ts)] = realized
        by_condition[cid] = realized
    return by_key, by_condition


def _position_entry_lookup(payload: dict[str, Any]) -> dict[str, float]:
    """Map condition IDs to average entry prices for settlement PnL fallback."""
    by_condition: dict[str, float] = {}
    for item in payload.get("positions") or []:
        if not isinstance(item, dict):
            continue
        market = item.get("market") if isinstance(item.get("market"), dict) else {}
        cid = str(market.get("condition_id") or "").strip().lower()
        if not cid:
            continue
        position = item.get("position") if isinstance(item.get("position"), dict) else {}
        avg_entry = _optional_float(position.get("avg_entry_price"))
        if avg_entry is not None and avg_entry > 0:
            by_condition[cid] = avg_entry
    return by_condition


def _profit_from_entry(*, amount_usd: float, price: float, avg_entry: float) -> float | None:
    if amount_usd <= 0 or avg_entry <= 0:
        return None
    shares = amount_usd if price >= 0.99 else (amount_usd / price if price > 0 else 0.0)
    if shares <= 0:
        return None
    cost_basis = shares * avg_entry
    if price >= 0.99:
        return amount_usd - cost_basis
    if price <= 0.01:
        return -cost_basis
    return amount_usd - cost_basis


def _enrich_settlement_profits(
    settlements: list[dict[str, Any]],
    positions_payload: dict[str, Any],
) -> list[dict[str, Any]]:
    """Fill missing settlement profit from closed-position realized PnL."""
    by_key, by_condition = _positions_realized_lookup(positions_payload)
    entry_by_condition = _position_entry_lookup(positions_payload)
    if not by_key and not by_condition and not entry_by_condition:
        return settlements

    for row in settlements:
        if row.get("profit_usd") is not None:
            continue
        cid = str(row.get("condition_id") or "").strip().lower()
        if not cid:
            continue
        ts = int(row.get("timestamp") or 0)
        profit = by_key.get((cid, ts)) if ts else None
        if profit is None:
            profit = by_condition.get(cid)
        if profit is None:
            avg_entry = entry_by_condition.get(cid)
            if avg_entry is not None:
                profit = _profit_from_entry(
                    amount_usd=_coerce_float(row.get("amount_usd")),
                    price=_coerce_float(row.get("price")),
                    avg_entry=avg_entry,
                )
        if profit is not None:
            row["profit_usd"] = profit
    return settlements


def _active_style_labels(trading_styles: dict[str, Any]) -> list[str]:
    labels: list[str] = []
    primary = str(trading_styles.get("primary_style") or "").strip()
    if primary:
        labels.append(primary.replace("_", " "))
    for key, active in trading_styles.items():
        if not active or key == "primary_style":
            continue
        labels.append(str(key).replace("is_", "").replace("_", " "))
    return labels


def build_wallet_lookup_reply(payload: dict[str, Any]) -> str:
    """Plain-text wallet intro for the chat bubble (summary + PnL breakdown)."""
    identity = payload.get("identity") if isinstance(payload.get("identity"), dict) else {}
    summary_block = payload.get("summary") if isinstance(payload.get("summary"), dict) else {}
    trading_summary = str(payload.get("trading_summary") or "").strip()
    total = summary_block.get("total_pnl")
    realized = summary_block.get("realized_pnl")
    unrealized = summary_block.get("unrealized_pnl")
    balance = identity.get("usdc_balance")

    lines: list[str] = []
    if trading_summary:
        lines.append(trading_summary)
        lines.append("")
    lines.append(f"Total PnL: {_format_usd(total)}")
    lines.append(f"Realized PnL: {_format_usd(realized)}")
    lines.append(f"Unrealized PnL: {_format_usd(unrealized)}")
    if balance is not None:
        lines.append(f"Balance: {_format_usd(balance)}")
    windows = payload.get("windows") if isinstance(payload.get("windows"), dict) else {}
    lines.extend(_performance_window_lines(windows))
    return sanitize_prose_no_dashes("\n".join(lines))


def _normalize_identity(address: str, payload: dict[str, Any]) -> dict[str, Any]:
    profiles = _identity_profiles(payload)
    profile = profiles.get(address.lower()) or {}
    return {
        "address": address,
        "display_name": _wallet_display_name(address, profiles),
        "pseudonym": str(profile.get("pseudonym") or ""),
        "bio": str(profile.get("bio") or ""),
        "type": str(profile.get("type") or ""),
        "usdc_balance": _coerce_float(profile.get("usdc_balance")),
        "created_at": int(profile.get("created_at") or 0),
        "verified_badge": bool(profile.get("verified_badge")),
    }


def _normalize_wallet_cluster(raw: dict[str, Any]) -> dict[str, Any]:
    """Keep copy-safety cluster output compact and address-oriented."""
    rows = (
        raw.get("siblings")
        or raw.get("wallets")
        or raw.get("connected_wallets")
        or raw.get("members")
        or raw.get("cluster")
        or []
    )
    if isinstance(rows, dict):
        rows = rows.get("wallets") or rows.get("members") or []
    members: list[dict[str, Any]] = []
    if isinstance(rows, list):
        for row in rows[:25]:
            if isinstance(row, str):
                address = normalize_wallet_address(row)
                if address:
                    members.append({"address": address})
                continue
            if not isinstance(row, dict):
                continue
            address = normalize_wallet_address(
                str(row.get("address") or row.get("wallet") or row.get("user") or "")
            )
            if not address:
                continue
            member: dict[str, Any] = {"address": address}
            for key in (
                "label",
                "relationship",
                "confidence",
                "min_hops",
                "evidence_count",
            ):
                if row.get(key) is not None:
                    member[key] = row[key]
            members.append(member)
    try:
        member_count = int(raw.get("member_count") or raw.get("count") or len(members))
    except (TypeError, ValueError):
        member_count = len(members)
    payload: dict[str, Any] = {
        "cluster_id": str(raw.get("cluster_id") or raw.get("id") or "").strip() or None,
        "member_count": member_count,
        "members": members,
    }
    seed_address = normalize_wallet_address(str(raw.get("seed") or ""))
    if seed_address:
        payload["seed_address"] = seed_address
    status = str(raw.get("status") or "").strip()
    if status:
        payload["status"] = status
        payload["retry_after_seconds"] = raw.get("retry_after_seconds")
    return payload


async def fetch_wallet_detail(
    wallet: str,
    *,
    include_similar: bool = False,
    include_cluster: bool = False,
    similar_sort: str = "overlap",
    similar_limit: int = 5,
) -> dict[str, Any]:
    """Fetch full wallet detail view (all calls concurrent)."""
    address = normalize_wallet_address(wallet)
    if not address:
        return {"error": "Invalid wallet address."}

    with predexon_request_context(phase="wallet_detail", request_id=address):
        tasks: list[Any] = [
            get_polymarket_wallet_profile(address),
            get_polymarket_all_positions_paginated(address),
            get_polymarket_activity(address, limit=200),
            get_polymarket_wallet_identities([address]),
        ]
        if include_similar:
            tasks.append(get_polymarket_similar_wallets(address, limit=max(1, min(int(similar_limit), 50))))
        if include_cluster:
            tasks.append(get_polymarket_wallet_cluster(address))
        results = await asyncio.gather(*tasks, return_exceptions=True)

    profile_raw = results[0]
    positions_raw = results[1]
    activity_raw = results[2]
    identity_raw = results[3]
    similar_index = 4 if include_similar else None
    cluster_index = 4 + int(include_similar) if include_cluster else None
    similar_raw = results[similar_index] if similar_index is not None and len(results) > similar_index else None
    cluster_raw = results[cluster_index] if cluster_index is not None and len(results) > cluster_index else None

    errors: list[str] = []
    if isinstance(profile_raw, Exception):
        errors.append("profile unavailable")
        profile_raw = {}
    if isinstance(positions_raw, Exception):
        errors.append("positions unavailable")
        positions_raw = {}
    if isinstance(activity_raw, Exception):
        errors.append("activity unavailable")
        activity_raw = {}
    if isinstance(identity_raw, Exception):
        errors.append("identity unavailable")
        identity_raw = {}

    metrics_block = profile_raw.get("metrics") if isinstance(profile_raw, dict) else {}
    windows = _normalize_window_metrics(metrics_block if isinstance(metrics_block, dict) else {})
    trading_styles = profile_raw.get("trading_styles") if isinstance(profile_raw, dict) else {}
    positions_dict = positions_raw if isinstance(positions_raw, dict) else {}
    open_positions = _normalize_open_positions(positions_dict)
    closed_positions = _closed_positions_for_insights(positions_dict)
    activity_dict = activity_raw if isinstance(activity_raw, dict) else {}
    settlements = _enrich_settlement_profits(
        _compute_redeem_settlements(activity_dict),
        positions_dict,
    )
    recent_activity = settlements[:_RECENT_SETTLEMENTS_LIMIT]
    recent_redeems = recent_activity
    performance_flags = _performance_flags(windows)
    identity = _normalize_identity(address, identity_raw if isinstance(identity_raw, dict) else {})

    all_time = windows.get("All time") or {}
    total_pnl = _coerce_float(profile_raw.get("total_pnl"))
    unrealized_pnl = _coerce_float(profile_raw.get("unrealized_pnl"))
    realized_pnl = _coerce_float(all_time.get("realized_pnl"))
    if not realized_pnl and total_pnl and unrealized_pnl is not None:
        realized_pnl = total_pnl - unrealized_pnl

    payload: dict[str, Any] = {
        "identity": identity,
        "windows": windows,
        "performance_flags": performance_flags,
        "trading_styles": trading_styles if isinstance(trading_styles, dict) else {},
        "open_positions": open_positions,
        "recent_activity": recent_activity,
        "recent_redeems": recent_redeems,
        "summary": {
            "unrealized_pnl": unrealized_pnl,
            "total_pnl": total_pnl,
            "realized_pnl": realized_pnl,
            "primary_style": str((trading_styles or {}).get("primary_style") or ""),
        },
    }
    account_name = str(identity.get("display_name") or identity.get("pseudonym") or "").strip()
    payload["trading_summary"] = build_wallet_activity_insights(
        settlements=settlements,
        open_positions=open_positions,
        closed_positions=closed_positions,
        balance=identity.get("usdc_balance"),
        account_name=account_name,
        performance_flags=performance_flags,
    )

    if include_similar:
        if isinstance(similar_raw, Exception):
            errors.append("similar wallets unavailable")
            payload["similar_wallets"] = []
        else:
            payload["similar_wallets"] = await _normalize_similar_wallet_rows(
                similar_raw if isinstance(similar_raw, dict) else {},
                sort=similar_sort,
                limit=similar_limit,
            )
        payload["similar_sort"] = similar_sort

    if include_cluster:
        if isinstance(cluster_raw, Exception):
            errors.append("wallet cluster unavailable")
            # Unknown, not "no connected wallets": an empty cluster here read
            # as a clean copy-trade risk check.
            payload["wallet_cluster"] = None
        else:
            payload["wallet_cluster"] = _normalize_wallet_cluster(
                cluster_raw if isinstance(cluster_raw, dict) else {}
            )

    if errors:
        payload["partial_errors"] = errors
    return payload


async def _normalize_similar_wallet_rows(
    raw: dict[str, Any],
    *,
    sort: str,
    limit: int,
) -> list[dict[str, Any]]:
    items = [
        item for item in (raw.get("similar_wallets") or [])
        if isinstance(item, dict)
    ]
    if sort == "overlap_profitable":
        items = [
            item for item in items
            if _coerce_float((item.get("metrics") or {}).get("realized_pnl")) > 0
        ]
        items.sort(key=lambda row: -_coerce_float(row.get("overlap_pct")))

    # Resolve identities only for rows we will return (not the full Predexon page).
    items = items[: max(1, int(limit))]
    addresses = [
        addr for addr in (
            normalize_wallet_address(str(item.get("user") or ""))
            for item in items
        )
        if addr
    ]
    identities_payload = await get_polymarket_wallet_identities(addresses) if addresses else {}
    profiles = _identity_profiles(identities_payload if isinstance(identities_payload, dict) else {})
    return [_normalize_similar_wallet(item, profiles) for item in items]


def _normalize_similar_wallet(item: dict[str, Any], profiles: dict[str, dict[str, Any]]) -> dict[str, Any]:
    address = normalize_wallet_address(str(item.get("user") or "")) or ""
    metrics = item.get("metrics") if isinstance(item.get("metrics"), dict) else {}
    return {
        "address": address,
        "display_name": _wallet_display_name(address, profiles) if address else "",
        "rank": int(item.get("rank") or 0),
        "overlap_pct": _coerce_float(item.get("overlap_pct")),
        "markets_overlap": int(item.get("markets_overlap") or 0),
        "total_markets": int(item.get("total_markets") or 0),
        "metrics": {
            "realized_pnl": _coerce_float(metrics.get("realized_pnl")),
            "win_rate": _coerce_float(metrics.get("win_rate")),
            "roi": _coerce_float(metrics.get("roi")),
            "volume": _coerce_float(metrics.get("volume")),
            "trades": int(metrics.get("trades") or 0),
        },
    }


async def fetch_similar_wallets(
    wallet: str,
    *,
    sort: str = "overlap",
    limit: int = 20,
    window: str = "all_time",
) -> dict[str, Any]:
    """Similar wallets ranked by market overlap — metrics always surfaced."""
    address = normalize_wallet_address(wallet)
    if not address:
        return {"error": "Invalid wallet address.", "wallets": []}

    # Overlap-profitable needs a wider candidate set before filtering to profitable.
    fetch_limit = max(limit, 20) if sort == "overlap_profitable" else max(1, min(int(limit), 50))

    with predexon_request_context(phase="similar_wallets", request_id=address):
        raw = await get_polymarket_similar_wallets(address, limit=fetch_limit, window=window)

    normalized = await _normalize_similar_wallet_rows(
        raw if isinstance(raw, dict) else {},
        sort=sort,
        limit=limit,
    )

    return {
        "target_wallet": address,
        "window": str(raw.get("window") or window),
        "sort": sort,
        "overlap_disclaimer": (
            "Similar wallets are ranked by market overlap (shared markets traded), "
            "not trading skill or profitability."
        ),
        "wallets": normalized,
    }
