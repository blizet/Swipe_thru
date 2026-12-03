"""Shared Predexon stream primitives for trading."""
from __future__ import annotations

import os
from typing import Any

PREDEXON_WSS = "wss://wss.predexon.com/v1/"

class LiveFeedRejected(RuntimeError):
    """The socket refused the connection or a subscription."""

def _number(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0

def _price(value: Any) -> float | None:
    try:
        price = float(value)
    except (TypeError, ValueError):
        return None
    return price if 0 < price < 1 else None

def best_levels(bids: Any, asks: Any) -> tuple[float | None, float | None]:
    """Best bid and best ask of a book snapshot; ``None`` for an empty side."""

    def prices(rows: Any) -> list[float]:
        levels: list[float] = []
        for row in rows if isinstance(rows, list) else []:
            if not isinstance(row, dict) or _number(row.get("size")) <= 0:
                continue
            price = _price(row.get("price"))
            if price is not None:
                levels.append(price)
        return levels

    return max(prices(bids), default=None), min(prices(asks), default=None)

def predexon_api_key() -> str:
    return (os.getenv("PREDEXON_API_KEY") or "").strip()
