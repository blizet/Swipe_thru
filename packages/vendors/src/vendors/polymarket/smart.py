"""Smart-money positioning from Polymarket's own public data, no Predexon plan needed.

Predexon's smart-money endpoints are plan-gated; when the key's plan refuses
them, ``get_smart_money_context`` answered every call with a 403 and agents
had no read on where profitable wallets lean. Polymarket publishes two things
that answer most of the question for free:

- ``data-api /v1/leaderboard``: the most profitable wallets this month.
- ``data-api /holders``: the largest holders on each side of one market.

A holder who is on the leaderboard is counted as smart money. The result is a
narrower read than Predexon's — top holders only, one month's profit as the
test of skill — and says so in ``source`` and ``note``.
"""
from __future__ import annotations

import asyncio
from typing import Any

from vendors.http import request_json

_DATA_API = "https://data-api.polymarket.com"
_LEADERBOARD_PAGE = 50
#: Wallets counted as smart: the month's top earners by realized PnL.
_LEADERBOARD_DEPTH = 500
_LEADERBOARD_TTL_S = 3600.0
_HOLDERS_PER_SIDE = 20
_TIMEOUT_S = 2.0

_leaderboard: dict[int, tuple[float, dict[str, dict[str, Any]]]] = {}


def _provider() -> str:
    # Imported late: vendors.ownership imports the catalog, which imports this.
    from vendors.ownership import POLYMARKET_PUBLIC

    return POLYMARKET_PUBLIC


def _num(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


async def _page(offset: int) -> list[dict[str, Any]]:
    rows = await request_json(
        _provider(),
        "data_leaderboard",
        "GET",
        f"{_DATA_API}/v1/leaderboard",
        params={"timePeriod": "month", "orderBy": "PNL", "limit": _LEADERBOARD_PAGE, "offset": offset},
        timeout_s=_TIMEOUT_S,
    )
    return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []


async def leaderboard() -> dict[str, dict[str, Any]]:
    """``{wallet: {rank, pnl, name}}`` for this month's top earners, cached an hour."""
    loop = asyncio.get_running_loop()
    hit = _leaderboard.get(id(loop))
    if hit is not None and loop.time() - hit[0] < _LEADERBOARD_TTL_S:
        return hit[1]
    pages = await asyncio.gather(
        *(_page(offset) for offset in range(0, _LEADERBOARD_DEPTH, _LEADERBOARD_PAGE)),
        return_exceptions=True,
    )
    wallets: dict[str, dict[str, Any]] = {}
    for page in pages:
        if isinstance(page, BaseException):
            continue
        for row in page:
            wallet = str(row.get("proxyWallet") or "").strip().lower()
            if wallet:
                wallets[wallet] = {
                    "rank": int(_num(row.get("rank"))),
                    "pnl": round(_num(row.get("pnl")), 2),
                    "name": str(row.get("userName") or ""),
                }
    if wallets:
        _leaderboard[id(loop)] = (loop.time(), wallets)
    return wallets


def positioning(holders: list[dict[str, Any]], smart: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Smart-money lean from one market's top holders, by side and by shares.

    ``holders`` is the data-api ``/holders`` answer: one entry per token, each
    with a ``holders`` list whose ``outcomeIndex`` is 0 for YES and 1 for NO.
    """
    rows: list[dict[str, Any]] = []
    for token in holders:
        listed = token.get("holders") if isinstance(token, dict) else None
        for holder in listed if isinstance(listed, list) else []:
            if not isinstance(holder, dict):
                continue
            wallet = str(holder.get("proxyWallet") or "").strip().lower()
            board = smart.get(wallet)
            rows.append(
                {
                    "address": wallet,
                    "name": str(holder.get("name") or holder.get("pseudonym") or ""),
                    "side": "Yes" if int(_num(holder.get("outcomeIndex"))) == 0 else "No",
                    "amount": round(_num(holder.get("amount")), 2),
                    "smart": board is not None,
                    "leaderboard_rank": board["rank"] if board else None,
                    "pnl_month": board["pnl"] if board else None,
                }
            )
    rows.sort(key=lambda r: -r["amount"])
    smart_rows = [r for r in rows if r["smart"]]
    yes_shares = round(sum(r["amount"] for r in smart_rows if r["side"] == "Yes"), 2)
    no_shares = round(sum(r["amount"] for r in smart_rows if r["side"] == "No"), 2)
    total = yes_shares + no_shares
    if not smart_rows:
        lean = "none"
    elif total and yes_shares / total >= 0.65:
        lean = "yes"
    elif total and no_shares / total >= 0.65:
        lean = "no"
    else:
        lean = "split"
    return {
        "positioning": {
            "source": "polymarket_public",
            "window": "month",
            "smart_wallet_count": len(smart_rows),
            "smart_yes_wallets": sum(1 for r in smart_rows if r["side"] == "Yes"),
            "smart_no_wallets": sum(1 for r in smart_rows if r["side"] == "No"),
            "smart_yes_shares": yes_shares,
            "smart_no_shares": no_shares,
            "smart_lean": lean,
            "note": (
                f"Smart money here means a top-{len(rows)} holder who is among this "
                f"month's {_LEADERBOARD_DEPTH} most profitable Polymarket wallets."
            ),
        },
        "top_holders": {"holders": rows},
    }


async def smart_money(condition_id: str) -> dict[str, Any]:
    """Positioning and top holders for one Polymarket market, from public data."""
    holders, smart = await asyncio.gather(
        request_json(
            _provider(),
            "data_holders",
            "GET",
            f"{_DATA_API}/holders",
            params={"market": condition_id, "limit": _HOLDERS_PER_SIDE},
            timeout_s=_TIMEOUT_S,
        ),
        leaderboard(),
    )
    tokens = [token for token in holders if isinstance(token, dict)] if isinstance(holders, list) else []
    return positioning(tokens, smart)


#: Wallets whose open positions a scan reads, and how long a scan is reused.
_SCAN_WALLETS = 30
_SCAN_TTL_S = 600.0
_SCAN_CONCURRENCY = 15
_scans: dict[int, tuple[float, list[dict[str, Any]]]] = {}


async def _positions(wallet: str) -> list[dict[str, Any]]:
    rows = await request_json(
        _provider(),
        "data_positions",
        "GET",
        f"{_DATA_API}/positions",
        params={"user": wallet, "limit": 50, "sortBy": "CURRENT", "sizeThreshold": 1},
        timeout_s=_TIMEOUT_S,
    )
    return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []


def rank_activity(holdings: dict[str, list[dict[str, Any]]]) -> list[dict[str, Any]]:
    """Open markets ranked by how many smart wallets hold them, then by dollars held.

    ``holdings`` maps a smart wallet to its open positions (data-api rows). A
    position already redeemable, or priced at the edges, is a decided market
    and is left out.
    """
    markets: dict[str, dict[str, Any]] = {}
    for wallet, positions in holdings.items():
        for row in positions:
            cid = str(row.get("conditionId") or "").strip().lower()
            price = _num(row.get("curPrice"))
            if not cid or row.get("redeemable") or not 0.02 <= price <= 0.98:
                continue
            market = markets.setdefault(
                cid,
                {
                    "condition_id": cid,
                    "title": str(row.get("title") or ""),
                    "market_slug": str(row.get("slug") or ""),
                    "_wallets": set(),
                    "smart_yes_wallets": 0,
                    "smart_no_wallets": 0,
                    "smart_value_usd": 0.0,
                },
            )
            if wallet in market["_wallets"]:
                continue
            market["_wallets"].add(wallet)
            side = "smart_yes_wallets" if int(_num(row.get("outcomeIndex"))) == 0 else "smart_no_wallets"
            market[side] += 1
            market["smart_value_usd"] += _num(row.get("currentValue"))
    out = []
    for market in markets.values():
        wallets = market.pop("_wallets")
        market["smart_wallet_count"] = len(wallets)
        market["smart_value_usd"] = round(market["smart_value_usd"], 2)
        out.append(market)
    out.sort(key=lambda m: (-m["smart_wallet_count"], -m["smart_value_usd"]))
    return out


async def smart_activity(*, limit: int = 25) -> list[dict[str, Any]]:
    """Open markets the month's most profitable wallets hold now, most-held first."""
    loop = asyncio.get_running_loop()
    hit = _scans.get(id(loop))
    if hit is None or loop.time() - hit[0] >= _SCAN_TTL_S:
        board = await leaderboard()
        if not board:
            # Every leaderboard page failed (the public endpoint answers 410
            # today). An empty board is "unreadable", never "no smart money".
            raise RuntimeError("Polymarket's public leaderboard is unavailable")
        top = sorted(board, key=lambda wallet: board[wallet]["rank"])[:_SCAN_WALLETS]
        gate = asyncio.Semaphore(_SCAN_CONCURRENCY)

        async def one(wallet: str) -> tuple[str, list[dict[str, Any]]]:
            async with gate:
                try:
                    return wallet, await _positions(wallet)
                except Exception:  # noqa: BLE001 - one wallet unread never empties the scan
                    return wallet, []

        ranked = rank_activity(dict(await asyncio.gather(*(one(w) for w in top))))
        hit = (loop.time(), ranked)
        if ranked:
            _scans[id(loop)] = hit
    return hit[1][: max(1, int(limit))]


def clear_cache() -> None:
    _leaderboard.clear()
    _scans.clear()


__all__ = [
    "clear_cache",
    "leaderboard",
    "positioning",
    "rank_activity",
    "smart_activity",
    "smart_money",
]
