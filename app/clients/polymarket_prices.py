"""On-demand Gamma token lookup and CLOB price history."""
from __future__ import annotations

import math
from typing import Any

import httpx

from agents.predexon_mcp import yes_clob_token_id

_GAMMA = "https://gamma-api.polymarket.com"
_CLOB_PRICES = "https://clob.polymarket.com/prices-history"
_HEADERS = {"Accept": "application/json"}
_GAMMA_BATCH = 48
_SERIES_POINTS = 200

def _number(value: Any) -> float:
    try:
        n = float(value) if value is not None and value != "" else 0.0
    except (TypeError, ValueError):
        return 0.0
    return n if math.isfinite(n) else 0.0

def _text(value: Any) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, bool):
        return ""
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float) and math.isfinite(value):
        return str(int(value)) if value.is_integer() else repr(value)
    return ""

async def _gamma_markets(
    client: httpx.AsyncClient, condition_ids: list[str]
) -> list[dict[str, Any]] | None:
    """Gamma market rows for up to ``_GAMMA_BATCH`` ids; ``None`` on failure."""
    ids = condition_ids[:_GAMMA_BATCH]
    params = [("condition_ids", cid) for cid in ids] + [("limit", str(len(ids)))]
    try:
        resp = await client.get(f"{_GAMMA}/markets", params=params)
        if resp.status_code != 200:
            return None
        rows = resp.json()
    except (httpx.HTTPError, ValueError):
        return None
    return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []

def price_points(history: Any, *, limit: int = _SERIES_POINTS) -> list[dict[str, Any]]:
    """Valid CLOB ``{t, p}`` rows, thinned evenly to ``limit`` keeping both ends."""
    points: list[dict[str, Any]] = []
    for row in history if isinstance(history, list) else []:
        if not isinstance(row, dict):
            continue
        t = _number(row.get("t"))
        p = _number(row.get("p"))
        if t <= 0 or p < 0 or p > 1:
            continue
        points.append({"t": int(t), "p": p})
    if len(points) <= limit:
        return points
    step = (len(points) - 1) / (limit - 1)
    return [points[int(i * step + 0.5)] for i in range(limit)]

def price_client() -> httpx.AsyncClient:
    """One client for a run of Gamma and CLOB calls."""
    return httpx.AsyncClient(timeout=10.0, headers=_HEADERS)

async def fetch_yes_tokens(
    client: httpx.AsyncClient, condition_ids: list[str]
) -> dict[str, str] | None:
    """Yes CLOB token per lowercased condition id, looked up on Gamma in batches.

    ``None`` when a lookup failed. A condition Gamma does not list (closed, or
    unknown) is simply absent from the map.
    """
    ids = list(dict.fromkeys(cid.strip() for cid in condition_ids if cid.strip()))
    tokens: dict[str, str] = {}
    for start in range(0, len(ids), _GAMMA_BATCH):
        rows = await _gamma_markets(client, ids[start : start + _GAMMA_BATCH])
        if rows is None:
            return None
        for row in rows:
            cid = _text(row.get("conditionId")).lower()
            token = yes_clob_token_id(row)
            if cid and token:
                tokens[cid] = token
    return tokens

async def fetch_price_series(client: httpx.AsyncClient, token_id: str) -> dict[str, Any]:
    """Full Yes-price history for one CLOB token, thinned for the charts."""
    try:
        resp = await client.get(
            _CLOB_PRICES, params={"market": token_id, "interval": "max", "fidelity": "60"}
        )
        if resp.status_code != 200:
            return {"error": "price history unavailable"}
        payload = resp.json()
    except (httpx.HTTPError, ValueError):
        return {"error": "price history unavailable"}
    history = payload.get("history") if isinstance(payload, dict) else None
    return {"points": price_points(history)}
