"""The Polymarket market tools Unified MCP and the control plane register.

``find_markets``, ``get_market_snapshot`` and ``get_market_snapshots`` read
Predexon and enrich each card with Polymarket's executable quotes (Gamma and
the CLOB book) when they answer in time.
"""
from __future__ import annotations

import asyncio
from typing import Any

from contracts.market_ref import normalize_market_ref
from vendors.envelope import ok
from vendors.polymarket import book as polymarket_book
from vendors.predexon import tools as predexon_tools

#: The whole of find_markets, quotes included, stays inside this. Predexon's
#: inner deadline sits under it, so a search the server would cut at 7 s still
#: answers with the rows it has.
_FIND_MARKETS_BUDGET_S = predexon_tools._FIND_MARKETS_DEADLINE_S + 0.4
#: Polymarket quotes on a snapshot: the standard band's server deadline is 3 s.
_SNAPSHOT_QUOTE_S = 1.5


async def with_quotes(rows: list[dict[str, Any]], *, timeout_s: float) -> list[dict[str, Any]]:
    """Rows with their executable asks and bids, when Gamma answers in time.

    A row Gamma does not answer for keeps its mid prices only.
    """
    ids = [
        normalize_market_ref(row.get("conditionId") or row.get("condition_id"))
        for row in rows
        if isinstance(row, dict)
    ]
    ids = [cid for cid in ids if cid]
    if not ids or timeout_s < 0.3:
        return rows
    try:
        quotes = await asyncio.wait_for(polymarket_book.quotes(ids, timeout_s=timeout_s), timeout=timeout_s)
    except Exception:  # noqa: BLE001 - quotes are enrichment; the rows stand without them
        return rows
    out: list[dict[str, Any]] = []
    for row in rows:
        cid = normalize_market_ref(row.get("conditionId") or row.get("condition_id")) if isinstance(row, dict) else ""
        fields = quotes.get(cid) if cid else None
        if fields:
            row = {**row, **{k: v for k, v in fields.items() if k != "yes_token_id"}}
        out.append(row)
    return out


async def find_markets(
    *,
    query: str = "",
    tags: list[str] | None = None,
    sort: str | None = None,
    limit: int = 25,
) -> dict[str, Any]:
    """Open Polymarket markets matching ``query``, with executable quotes."""
    loop = asyncio.get_running_loop()
    started = loop.time()
    envelope = dict(await predexon_tools.find_markets(query=query, tags=tags, sort=sort, limit=limit))
    for key in ("data", "partial_data"):
        if isinstance(envelope.get(key), list):
            remaining = _FIND_MARKETS_BUDGET_S - (loop.time() - started)
            envelope[key] = await with_quotes(envelope[key], timeout_s=min(1.5, remaining))
    return envelope


async def _quote(ref: str) -> dict[str, Any]:
    """One market's asks and bids, plus the dollars behind each ask.

    Gamma names the YES token; the CLOB book then decides the quote, because
    Gamma's best bid and ask can lag the book they summarise.
    """
    quotes = await polymarket_book.quotes([ref], timeout_s=_SNAPSHOT_QUOTE_S)
    fields = dict(quotes.get(ref) or {})
    token = fields.pop("yes_token_id", "")
    if token:
        try:
            fields.update(await polymarket_book.book(token, timeout_s=_SNAPSHOT_QUOTE_S))
        except Exception:  # noqa: BLE001 - Gamma's quote still beats mids alone
            pass
    # A side the book shows empty stays as None, so the card cannot keep a
    # stale Gamma ask for it.
    return fields


async def get_market_snapshot(
    *,
    condition_id: str = "",
    slug: str = "",
    title: str = "",
) -> dict[str, Any]:
    """One market's numbers, with the executable quote when it is available."""
    ref = normalize_market_ref(condition_id)
    quoting = asyncio.ensure_future(_quote(ref)) if ref else None
    envelope = await predexon_tools.get_market_snapshot(condition_id=condition_id, slug=slug, title=title)
    data = envelope.get("data")
    if not (envelope.get("success") and isinstance(data, dict) and isinstance(data.get("market"), dict)):
        if quoting is not None:
            quoting.cancel()
        return envelope
    market = dict(data["market"])
    if quoting is None:
        # Found by slug or title: the id is known only now.
        found = normalize_market_ref(market.get("conditionId") or data.get("condition_id"))
        if found:
            quoting = asyncio.ensure_future(_quote(found))
    if quoting is not None:
        try:
            market = {**market, **await asyncio.wait_for(quoting, timeout=_SNAPSHOT_QUOTE_S)}
        except Exception:  # noqa: BLE001 - the card stands on its mids without a quote
            pass
    return {**envelope, "data": {**data, "market": market}}


async def get_market_snapshots(*, condition_ids: list[str]) -> dict[str, Any]:
    """Bulk snapshots keyed by lowercase ref.

    Server-only (marks and settlement). A ref absent from ``markets`` could
    not be read; callers treat that as no mark, never as a resolution.
    """
    tool = "get_market_snapshots"
    refs: list[str] = []
    for raw in condition_ids or []:
        ref = normalize_market_ref(raw)
        if ref and ref not in refs:
            refs.append(ref)
    if not refs:
        from vendors.envelope import err

        return err(tool, "condition_ids must contain at least one valid condition_id", code="invalid_input")

    envelope = await predexon_tools.get_market_snapshots(condition_ids=refs)
    data = envelope.get("data") if envelope.get("success") else None
    markets: dict[str, Any] = {}
    errors: dict[str, str] = {}
    if not isinstance(data, dict):
        for ref in refs:
            errors[ref] = str(envelope.get("error") or "snapshot failed")
    else:
        markets = {str(ref).lower(): card for ref, card in (data.get("markets") or {}).items()}
        errors = {str(k).lower(): str(v) for k, v in (data.get("errors") or {}).items()}
    return ok(tool, {"markets": markets, "errors": errors})


__all__ = ["find_markets", "get_market_snapshot", "get_market_snapshots", "with_quotes"]
