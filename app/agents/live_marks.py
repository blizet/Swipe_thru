"""Read-time Predexon enrichment for the open-markets panel.

Decorates API response dicts with live marks for UI display only.
Does **not** persist ``last_mark_price`` / ``last_checked_at``: pricing the book
is the reserved book worker's job, so UI polling never stands in for it.
"""
from __future__ import annotations

import logging
import time
from typing import Any

from agents.predexon_mcp import get_market_snapshots, markets_configured
from contracts.markets import primary_price, simulate_pnl

logger = logging.getLogger(__name__)

# Predexon's _as_id_list caps condition_id filters at 50 per request.
_CHUNK = 50


def _now_ms() -> int:
    return int(time.time() * 1000)


def _predexon_configured() -> bool:
    return markets_configured()


def collect_condition_ids(by_agent: list[dict[str, Any]]) -> list[str]:
    """Unique non-empty condition_ids across all open-markets response rows."""
    seen: set[str] = set()
    out: list[str] = []
    for row in by_agent or []:
        if not isinstance(row, dict):
            continue
        for market in row.get("markets") or []:
            if not isinstance(market, dict):
                continue
            cid = str(market.get("condition_id") or "").strip().lower()
            if not cid or cid in seen:
                continue
            seen.add(cid)
            out.append(cid)
    return out


async def fetch_market_rows_by_condition_id(
    condition_ids: list[str],
) -> dict[str, dict[str, Any]]:
    """Full normalized Predexon rows keyed by condition_id (open/closed/resolved).

    Uses the ``get_market_snapshots`` tool through ``clients.vendor_tools``.
    """
    if not condition_ids or not _predexon_configured():
        return {}

    out: dict[str, dict[str, Any]] = {}
    for i in range(0, len(condition_ids), _CHUNK):
        chunk = condition_ids[i : i + _CHUNK]
        try:
            data = await get_market_snapshots(chunk)
        except Exception as exc:  # noqa: BLE001
            logger.warning("live_marks Predexon fetch failed: %s", exc)
            continue
        markets = data.get("markets") if isinstance(data, dict) else {}
        if not isinstance(markets, dict):
            continue
        for cid, market in markets.items():
            if isinstance(market, dict):
                out[str(cid).lower()] = market
    return out


async def fetch_live_by_condition_id(
    condition_ids: list[str],
) -> dict[str, dict[str, Any]]:
    """Return ``{condition_id: live_payload}`` from Predexon (best-effort)."""
    rows = await fetch_market_rows_by_condition_id(condition_ids)
    if not rows:
        return {}
    as_of = _now_ms()
    out: dict[str, dict[str, Any]] = {}
    for cid, market in rows.items():
        mark = primary_price(market)
        out[cid] = {
            "mark": mark,
            "volume_24h_usd": market.get("volume24hr"),
            "liquidity_usd": market.get("liquidity"),
            "status": market.get("status"),
            "end_date": market.get("endDate") or "",
            "as_of": as_of,
        }
    return out


def apply_live_marks(
    by_agent: list[dict[str, Any]],
    live_by_cid: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """Mutate response market rows in-place with ``live`` + display unrealized PnL."""
    if not live_by_cid:
        return by_agent
    for row in by_agent or []:
        if not isinstance(row, dict):
            continue
        markets = row.get("markets")
        if not isinstance(markets, list):
            continue
        for market in markets:
            if not isinstance(market, dict):
                continue
            cid = str(market.get("condition_id") or "").strip().lower()
            live = live_by_cid.get(cid)
            if not live:
                continue
            market["live"] = live
            mark = live.get("mark")
            if mark is None:
                continue
            # Display-only overlay: prefer live mark for the panel's current price.
            market["last_price"] = mark
            market["last_checked_at"] = live.get("as_of")
            sim = market.get("simulation")
            if not isinstance(sim, dict):
                continue
            if str(sim.get("status") or "").strip().lower() != "open":
                continue
            entry = sim.get("entry_price")
            stake = sim.get("stake_usd")
            side = str(sim.get("side") or "yes")
            try:
                entry_f = float(entry) if entry is not None else None
                stake_f = float(stake) if stake is not None else None
            except (TypeError, ValueError):
                continue
            if entry_f is None or stake_f is None:
                continue
            upnl_usd, upnl_pct = simulate_pnl(
                side=side,
                entry_price=entry_f,
                exit_price=float(mark),
                stake_usd=stake_f,
            )
            sim["unrealized_pnl_usd"] = upnl_usd
            sim["unrealized_pnl_pct"] = upnl_pct
    return by_agent


async def enrich_open_markets_live(
    by_agent: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], bool]:
    """Enrich open-markets view with live Predexon quotes.

    Returns ``(by_agent, live_error)``. On Predexon failure returns the original
    rows with ``live_error=True`` — never raises.
    """
    if not by_agent:
        return by_agent, False
    if not _predexon_configured():
        return by_agent, False

    ids = collect_condition_ids(by_agent)
    if not ids:
        return by_agent, False

    try:
        live_by_cid = await fetch_live_by_condition_id(ids)
    except Exception as exc:  # noqa: BLE001
        logger.warning("live_marks enrich failed: %s", exc)
        return by_agent, True

    if not live_by_cid:
        # Configured but nothing came back — soft error so UI can still show DB rows.
        return by_agent, True

    apply_live_marks(by_agent, live_by_cid)
    return by_agent, False
