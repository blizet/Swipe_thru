"""Deterministic reverse-umbrella primitives shared by market retrieval paths."""
from __future__ import annotations

import re
from typing import Any

# Broad categories used only after a literal entity/topic sample establishes them.
ROUTING_UMBRELLAS = frozenset(
    {"Politics", "Geopolitics", "Crypto", "Sports", "Tech", "Culture", "Finance", "Economy"}
)
_ROUTING_UMBRELLA_BY_LOWER = {umbrella.lower(): umbrella for umbrella in ROUTING_UMBRELLAS}
DOMINANT_SHARE = 0.75
SECONDARY_MAX_SHARE = 0.20
RELEVANCE_FLOOR = 0.02

MARKET_QUERY_STOP_WORDS = frozenset(
    {
        "a", "about", "all", "an", "and", "any", "are", "bring", "but", "can",
        "could", "do", "does", "explore", "fetch", "find", "for", "from", "get",
        "give", "grab", "have", "how", "i", "im", "in", "is", "it", "like",
        "list", "live", "load", "look", "market", "markets", "me", "my", "need",
        "no", "not", "now", "of", "on", "open", "or", "please", "predexon", "pull",
        "related", "see", "show", "some", "tell", "that", "the", "there", "they",
        "this", "to", "today", "up", "want", "we", "what", "when", "where", "which",
        "who", "why", "with", "would", "you", "your",
    }
)


def clean_market_query(query: str, *, max_words: int = 4) -> str:
    """Keep distinctive market-title words while removing request boilerplate."""
    normalized = re.sub(r"[^a-z0-9&'\-]+", " ", str(query or "").lower()).strip()
    if not normalized:
        return ""
    words: list[str] = []
    seen: set[str] = set()
    for word in normalized.split():
        if word in MARKET_QUERY_STOP_WORDS or len(word) < 2 or word in seen:
            continue
        seen.add(word)
        words.append(word)
        if len(words) >= max_words:
            break
    return " ".join(words)


def market_query_candidates(
    query: str,
    *,
    max_words: int = 4,
    max_candidates: int = 3,
) -> list[str]:
    """Return bounded specificity-to-broader literal-search candidates."""
    clean = clean_market_query(query, max_words=max_words)
    words = clean.split()
    if not words:
        return []

    candidates = [clean]
    for length in range(len(words) - 1, 1, -1):
        candidates.append(" ".join(words[:length]))
    if len(words) >= 2 and len(words[-1]) >= 3:
        candidates.append(words[-1])

    out: list[str] = []
    seen: set[str] = set()
    for candidate in candidates:
        key = candidate.lower()
        if candidate and key not in seen:
            seen.add(key)
            out.append(candidate)
        if len(out) >= max_candidates:
            break
    return out


def observed_umbrella_counts(markets: list[dict[str, Any]]) -> dict[str, int]:
    """Count approved umbrellas carried by literal-search results."""
    counts: dict[str, int] = {}
    for market in markets:
        seen: set[str] = set()
        tags = market.get("tagsList") or market.get("tags") or []
        if not isinstance(tags, list):
            continue
        for raw in tags:
            tag = _ROUTING_UMBRELLA_BY_LOWER.get(str(raw or "").strip().lower())
            if tag and tag not in seen:
                counts[tag] = counts.get(tag, 0) + 1
                seen.add(tag)
    return counts


def dominant_observed_umbrella(markets: list[dict[str, Any]]) -> str | None:
    """Return a category only when the observed sample has a clear owner."""
    if not markets:
        return None
    counts = observed_umbrella_counts(markets)
    if not counts:
        return None
    ranked = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    umbrella, count = ranked[0]
    share = count / len(markets)
    if share < DOMINANT_SHARE:
        return None
    if any(other / len(markets) > SECONDARY_MAX_SHARE for _, other in ranked[1:]):
        return None
    return umbrella
