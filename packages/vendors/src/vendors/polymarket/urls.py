"""Links to one Polymarket market.

Polymarket has no query parameter that opens a market: ``/?marketSlug=<slug>``
renders the homepage. The forms that land on the market itself are
``/event/<event-slug>/<market-slug>`` and ``/market/<market-slug>``, which
redirects to the first. Rows written before this module carry the old form, so
anything that shows a stored link runs it through ``repair_polymarket_url``.

The frontend twin is ``frontend/lib/markets/polymarketUrl.ts``.
"""
from __future__ import annotations

from urllib.parse import parse_qs, quote, urlsplit

ORIGIN = "https://polymarket.com"


def repair_polymarket_url(url: str) -> str:
    """Rewrite an old ``?marketSlug=`` polymarket.com link; leave others unchanged."""
    text = str(url or "").strip()
    try:
        parts = urlsplit(text)
    except ValueError:
        return text
    if not (parts.hostname or "").lower().endswith("polymarket.com"):
        return text
    slug = (parse_qs(parts.query).get("marketSlug") or [""])[0].strip()
    if not slug:
        return text
    return f"{ORIGIN}/market/{quote(slug, safe='')}"


def polymarket_market_url(*, slug: str = "", event_slug: str = "", condition_id: str = "") -> str:
    """The best link to one market, or "" when nothing identifies it."""
    slug = str(slug or "").strip()
    event_slug = str(event_slug or "").strip()
    condition_id = str(condition_id or "").strip()
    if event_slug and slug and event_slug != slug:
        return f"{ORIGIN}/event/{quote(event_slug, safe='')}/{quote(slug, safe='')}"
    if slug:
        return f"{ORIGIN}/market/{quote(slug, safe='')}"
    if event_slug:
        base = f"{ORIGIN}/event/{quote(event_slug, safe='')}"
        return f"{base}?tid={condition_id}" if condition_id else base
    return ""


__all__ = ["ORIGIN", "polymarket_market_url", "repair_polymarket_url"]
