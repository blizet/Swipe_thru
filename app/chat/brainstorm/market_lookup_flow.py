"""Answer a Brainstorm market or wallet lookup through the control plane's vendor door.

Every vendor read goes through ``call_provider_tool`` (one retry on a transient
failure, the provider's breaker). The samples a ranking is drawn from, a
category's busiest markets and the site's, are kept ten minutes in process: a
second person asking about Geopolitics within that window costs no vendor call.

A lookup that finds nothing returns ``None`` and the turn runs as a normal
Brainstorm turn, so a thin category never answers "no markets" on its own.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Awaitable, Callable

from chat.brainstorm.market_groups import dedupe_markets, group_markets_for_display, market_volume
from chat.brainstorm.market_lookup import (
    ENTITY_SAMPLE_LIMIT,
    RESULT_LIMIT,
    SAMPLE_LIMIT,
    Chip,
    LookupOutcome,
    Selection,
    classify_lookup,
    entity_areas,
    rank_categories,
    rank_subtopics,
    selections_from_chips,
    share_between_picks,
    should_show_all_at_once,
    with_all_chip,
)

logger = logging.getLogger(__name__)

Fetch = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]

#: How long a ranking sample is reused.
SAMPLE_TTL_S = 600.0
_samples: dict[tuple[str, ...], tuple[float, list[dict[str, Any]]]] = {}


def clear_samples() -> None:
    _samples.clear()


async def _call_provider(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    from clients.vendor_tools import call_provider_tool

    return await call_provider_tool(name, arguments)


async def _markets(
    fetch: Fetch,
    *,
    tags: tuple[str, ...] = (),
    search: str = "",
    limit: int,
    trending: bool = False,
) -> list[dict[str, Any]]:
    envelope = await fetch(
        "cp_markets_keyset",
        {"tags": list(tags), "search": search, "limit": limit, "trending": trending},
    )
    data = envelope.get("data") if envelope.get("success") else None
    return [m for m in data if isinstance(m, dict)] if isinstance(data, list) else []


async def _sample(
    fetch: Fetch,
    key: tuple[str, ...],
    *,
    tags: tuple[str, ...] = (),
    trending: bool = False,
    clock: Callable[[], float] = time.monotonic,
) -> list[dict[str, Any]]:
    """The busiest markets under ``tags``; only a sample that came back is kept."""
    now = clock()
    cached = _samples.get(key)
    if cached and now - cached[0] < SAMPLE_TTL_S:
        return cached[1]
    markets = await _markets(fetch, tags=tags, limit=SAMPLE_LIMIT, trending=trending)
    if markets:
        _samples[key] = (now, markets)
    return markets


def _by_volume(markets: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(dedupe_markets(markets), key=lambda market: -market_volume(market))


def _listed(markets: list[dict[str, Any]], label: str) -> LookupOutcome | None:
    top = markets[:RESULT_LIMIT]
    if not top:
        return None
    return LookupOutcome("markets", markets=group_markets_for_display(top), flat=top, label=label)


async def markets_for_picks(
    selections: list[Selection], *, fetch: Fetch, label: str = ""
) -> LookupOutcome | None:
    """Each pick's markets, fetched side by side and shared in one list."""
    if not selections:
        return None
    pools = await asyncio.gather(
        *[
            _markets(fetch, tags=pick.tags, search=pick.search or "", limit=50)
            for pick in selections
        ]
    )
    merged = share_between_picks([_by_volume(pool) for pool in pools])
    names = label or ", ".join(pick.display_label for pick in selections if pick.display_label)
    return _listed(merged, names or "your picks")


def _clarify(reply: str, chips: list[Chip], umbrella: str, *, entity_search: str = "") -> LookupOutcome:
    return LookupOutcome(
        "clarify", reply=reply, chips=chips, umbrella=umbrella, entity_search=entity_search
    )


async def _category(category: str, *, fetch: Fetch) -> LookupOutcome | None:
    sample = await _sample(fetch, ("category", category.lower()), tags=(category,))
    chips = rank_subtopics(sample, category)
    if not chips:
        # Too few tags to split on: the category's own busiest markets.
        return _listed(_by_volume(sample), category)
    if should_show_all_at_once(chips):
        return await markets_for_picks(selections_from_chips(chips), fetch=fetch, label=category)
    return _clarify(
        f"Which area of {category} would you like to explore?", with_all_chip(chips), category
    )


async def _entity(search: str, *, fetch: Fetch) -> LookupOutcome | None:
    """Where a name's markets live: one category goes straight to them, several
    are offered as areas to pick."""
    words = search.split()
    candidates = [search, *([words[-1]] if len(words) >= 2 and len(words[-1]) >= 3 else [])]
    for query in candidates:
        sample = await _markets(fetch, search=query, limit=ENTITY_SAMPLE_LIMIT)
        dominant, areas, counts = entity_areas(sample)
        label = query.title()
        if dominant or len(areas) == 1:
            area = dominant or areas[0]
            scoped = await _markets(fetch, tags=(area,), search=query, limit=RESULT_LIMIT)
            return _listed(_by_volume(scoped or sample), f"{label} ({area})")
        if len(areas) >= 2:
            chips = [Chip(area, (area,), counts.get(area, 0), search=query) for area in areas]
            if should_show_all_at_once(chips):
                return await markets_for_picks(selections_from_chips(chips), fetch=fetch, label=label)
            return _clarify(
                f"{label} shows up across several areas. Which do you mean?",
                chips,
                label,
                entity_search=query,
            )
    return None


async def run_market_lookup(
    message: str,
    *,
    selections: list[Selection] | None = None,
    fetch: Fetch | None = None,
) -> LookupOutcome | None:
    """The lookup this turn asks for, or ``None`` for a normal Brainstorm turn."""
    call = fetch or _call_provider
    try:
        if selections:
            return await markets_for_picks(selections, fetch=call)
        request = classify_lookup(message)
        if request is None:
            return None
        if request.kind == "trending_categories":
            chips = rank_categories(await _sample(call, ("trending",), trending=True))
            if not chips:
                return None
            return _clarify(
                "These categories are most active right now. Which would you like to explore?",
                chips,
                "Trending categories",
            )
        if request.kind == "trending_markets":
            sample = await _sample(call, ("trending",), trending=True)
            return _listed(_by_volume(sample), "the most active markets right now")
        if request.kind == "category":
            return await _category(request.category, fetch=call)
        return await _entity(request.search, fetch=call)
    except Exception:  # noqa: BLE001 — a failed lookup is a normal turn
        logger.warning("brainstorm market lookup failed", exc_info=True)
        return None


async def run_wallet_lookup(address: str, *, fetch: Fetch | None = None) -> dict[str, Any] | None:
    """One wallet's profile, positions, activity and five similar wallets."""
    call = fetch or _call_provider
    try:
        envelope = await call("get_wallet_overview", {"address": address})
    except Exception:  # noqa: BLE001
        logger.warning("brainstorm wallet lookup failed", exc_info=True)
        return None
    data = envelope.get("data") if envelope.get("success") else None
    return data if isinstance(data, dict) else None
