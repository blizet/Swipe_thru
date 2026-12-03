"""A Polymarket market is named by its condition id.

The pipeline keys every market by the string in its ``condition_id`` slot:
observations, the shortlist, entries, exits, positions, ``agent_markets`` and
the frontend caches. That string is the bare ``0x`` followed by 64 hex digits.
Callers lowercase it freely, so every function here accepts any casing and
returns the lowercase form.

Pure: no I/O, no clock. Shared by every image (control plane, Unified MCP,
dispatcher, worker), which all ship ``packages/contracts``.
"""
from __future__ import annotations

import re
from typing import Any

VENUE_POLYMARKET = "polymarket"

_POLY_PATTERN = r"0x[0-9a-fA-F]{64}"

#: The one grammar for a market id. Use it wherever a regex pulls market ids
#: out of free text.
MARKET_REF_RE = re.compile(rf"(?<![0-9A-Za-z:_]){_POLY_PATTERN}(?![0-9A-Za-z])", re.IGNORECASE)
_FULL_RE = re.compile(rf"^{_POLY_PATTERN}$")


def normalize_market_ref(ref: Any) -> str:
    """The lowercase condition id, or ``""`` when ``ref`` is not one."""
    text = str(ref or "").strip()
    return text.lower() if _FULL_RE.fullmatch(text) else ""


def is_market_ref(ref: Any) -> bool:
    return bool(normalize_market_ref(ref))


def market_refs_in(text: Any) -> list[str]:
    """Every condition id in ``text``, lowercase, in order of appearance, deduplicated."""
    seen: set[str] = set()
    out: list[str] = []
    for match in MARKET_REF_RE.findall(str(text or "")):
        ref = match.lower()
        if ref not in seen:
            seen.add(ref)
            out.append(ref)
    return out


__all__ = [
    "MARKET_REF_RE",
    "VENUE_POLYMARKET",
    "is_market_ref",
    "market_refs_in",
    "normalize_market_ref",
]
