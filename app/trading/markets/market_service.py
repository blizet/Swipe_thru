"""Market discovery and token-id resolution, including condition_id."""
from __future__ import annotations

import time
from decimal import Decimal
from typing import Any

from trading.clients.polymarket_adapter import PolymarketMarketReader
from trading.domain.models import MarketInfo, TokenUnresolvedError

def _token_id(outcome: Any) -> str | None:
    if outcome is None:
        return None
    tid = getattr(outcome, "token_id", None)
    return str(tid) if tid else None


def _dec(value: Any) -> Decimal | None:
    if value is None:
        return None
    return Decimal(str(value))


def _safe_dump(obj: Any) -> dict[str, Any]:
    if hasattr(obj, "model_dump"):
        try:
            return obj.model_dump(mode="json")
        except Exception:
            return {}
    return {}


def market_from_sdk(market: Any) -> MarketInfo:
    trading = getattr(market, "trading", None)
    state = getattr(market, "state", None)
    outcomes = getattr(market, "outcomes", None)
    yes = getattr(outcomes, "yes", None) if outcomes else None
    no = getattr(outcomes, "no", None) if outcomes else None
    condition_id = getattr(market, "condition_id", None)
    # The SDK reports fee terms on ``trading`` (alongside the minimum order size).
    def fee_term(name: str) -> Any:
        for source in (trading, market):
            value = getattr(source, name, None) if source is not None else None
            if value is not None:
                return value
        return None

    schedule = fee_term("fee_schedule")
    if fee_term("fees_enabled") is False:
        fee_rate, fee_exponent = Decimal(0), Decimal(1)
    elif schedule is not None:
        fee_rate, fee_exponent = _dec(getattr(schedule, "rate", None)), _dec(getattr(schedule, "exponent", None))
    else:
        fee_rate = fee_exponent = None
    return MarketInfo(
        market_id=str(getattr(market, "id", "")),
        slug=getattr(market, "slug", None),
        condition_id=str(condition_id).lower() if condition_id else None,
        question=getattr(market, "question", None),
        yes_token_id=_token_id(yes),
        no_token_id=_token_id(no),
        tick_size=_dec(getattr(trading, "minimum_tick_size", None) if trading else None),
        min_order_size=_dec(getattr(trading, "minimum_order_size", None) if trading else None),
        closed=getattr(state, "closed", None) if state else None,
        accepting_orders=getattr(state, "accepting_orders", None) if state else None,
        fee_rate=fee_rate,
        fee_exponent=fee_exponent,
        raw=_safe_dump(market),
    )


def normalize_outcome(value: str) -> str:
    raw = str(value or "").strip().lower()
    if raw in {"yes", "y"}:
        return "yes"
    if raw in {"no", "n"}:
        return "no"
    raise TokenUnresolvedError(f"outcome must be 'yes' or 'no', got {value!r}")


class MarketService:
    def __init__(
        self,
        reader: PolymarketMarketReader,
        *,
        cache_ttl_seconds: float = 60.0,
    ) -> None:
        self._reader = reader
        self._ttl = cache_ttl_seconds
        self._cache: dict[str, tuple[float, MarketInfo]] = {}

    def _cache_get(self, key: str) -> MarketInfo | None:
        hit = self._cache.get(key)
        if not hit:
            return None
        ts, info = hit
        if time.monotonic() - ts > self._ttl:
            del self._cache[key]
            return None
        return info

    def _cache_put(self, key: str, info: MarketInfo) -> MarketInfo:
        self._cache[key] = (time.monotonic(), info)
        return info

    def _remember(self, info: MarketInfo) -> MarketInfo:
        self._cache_put(f"id:{info.market_id}", info)
        if info.slug:
            self._cache_put(f"slug:{info.slug}", info)
        if info.condition_id:
            self._cache_put(f"condition:{info.condition_id.lower()}", info)
        return info

    async def get_by_slug(self, slug: str) -> MarketInfo:
        cached = self._cache_get(f"slug:{slug}")
        if cached:
            return cached
        market = await self._reader.get_market(slug=slug)
        return self._remember(market_from_sdk(market))

    async def get_by_id(self, market_id: str) -> MarketInfo:
        cached = self._cache_get(f"id:{market_id}")
        if cached:
            return cached
        market = await self._reader.get_market(market_id=market_id)
        return self._remember(market_from_sdk(market))

    async def get_by_condition(self, condition_id: str) -> MarketInfo:
        cid = str(condition_id or "").strip().lower()
        if not cid:
            raise TokenUnresolvedError("condition_id is required")
        cached = self._cache_get(f"condition:{cid}")
        if cached:
            return cached
        items = await self._reader.list_markets(
            closed=None,
            condition_ids=[condition_id],
            page_size=5,
        )
        if not items:
            raise TokenUnresolvedError(f"No market for condition_id={condition_id!r}")
        return self._remember(market_from_sdk(items[0]))

    async def resolve_token_id(
        self,
        *,
        condition_id: str | None = None,
        slug: str | None = None,
        market_id: str | None = None,
        outcome: str = "yes",
    ) -> str:
        """Resolve condition_id / slug / market_id + YES/NO → CLOB token_id."""
        side = normalize_outcome(outcome)
        if condition_id:
            info = await self.get_by_condition(condition_id)
        elif slug:
            info = await self.get_by_slug(slug)
        elif market_id:
            info = await self.get_by_id(market_id)
        else:
            raise TokenUnresolvedError(
                "condition_id, slug, or market_id required to resolve token_id"
            )
        return info.require_token_id(side)  # type: ignore[arg-type]

    def clear_cache(self) -> None:
        self._cache.clear()
