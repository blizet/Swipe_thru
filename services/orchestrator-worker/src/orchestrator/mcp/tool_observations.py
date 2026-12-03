"""Compact, untrusted tool observations for the research LLM loop."""
from __future__ import annotations

import json
import re
from typing import Any

from contracts.markets import primary_price
from unified_mcp.manifest import is_untrusted

# Mirrors ``vendors.predexon.tools._MAX_MARKETS``. Imported by value rather than by
# reference on purpose: this module is deliberately free of provider imports.
_FIND_MARKETS_CAP = 50

# How much of each result the model actually gets to read.
#
# Only ``obs["salient"]`` reaches the LLM — ``result_full`` is kept for the
# ledger and never shown — so these numbers are the whole of what the agent
# knows about a tool call. They were inline literals scattered through the
# formatters, which made the single most consequential dial in the loop
# invisible and unreachable. Named constants read better and can be tuned
# against a measurement instead of by feel.
CLIP_QUESTION = 160
CLIP_RESOLUTION_CRITERIA = 4_000
CLIP_NEWS_TITLE = 160
CLIP_NEWS_ITEMS = 5
# A batched ``websearch`` aggregates several questions' sources in one
# result. Clipping that to the single-question ceiling would discard most of
# what the call fetched, so the cap scales with the question count.
CLIP_NEWS_BATCH_ITEMS = 20
CLIP_WEBSEARCH_EXCERPT = 400
CLIP_REPORT_TEXT = 6_000
CLIP_GRAPH_BLOCK = 400
CLIP_ERROR = 200

_STOP = frozenset(
    {
        "a",
        "an",
        "the",
        "and",
        "or",
        "of",
        "to",
        "in",
        "on",
        "for",
        "with",
        "is",
        "are",
        "was",
        "were",
        "this",
        "that",
        "from",
        "by",
        "as",
        "at",
        "it",
        "be",
        "will",
        "not",
        "has",
        "have",
        "had",
    }
)


def _clip(text: Any, n: int = 240) -> str:
    s = re.sub(r"\s+", " ", str(text or "")).strip()
    return s if len(s) <= n else s[: n - 1] + "…"


def _unit_probability(value: Any) -> float | None:
    """Coerce a tool price to a compact unit-interval probability.

    Endpoint-INCLUSIVE on purpose, and deliberately different from
    ``simulation._coerce_unit_probability``, which excludes 0 and 1. The two
    answer different questions and must not be merged:

    - here the question is "what should the agent be shown?", and a resolved
      market sitting at exactly 1.0 is a fact worth reading;
    - there the question is "is there a price to trade at?", where 0 or 1 means
      no tradeable quote and must read as absent, or an entry gets sized
      against a market nobody can be filled in.

    Settlement bridges the gap with its own ``simulation.settled_yes_price``.
    """
    try:
        probability = float(value)
    except (TypeError, ValueError):
        return None
    if probability > 1.0 and probability <= 100.0:
        probability /= 100.0
    return probability if 0.0 <= probability <= 1.0 else None


def _outcome_probabilities(row: dict[str, Any]) -> list[dict[str, Any]]:
    """Render the provider's parallel outcome/price arrays as labeled rows."""
    prices = row.get("outcomePrices")
    if not isinstance(prices, list):
        prices = row.get("outcome_prices")
    if not isinstance(prices, list):
        return []
    outcomes = row.get("outcomes")
    labels = outcomes if isinstance(outcomes, list) else []
    rendered: list[dict[str, Any]] = []
    for index, price in enumerate(prices[:8]):
        probability = _unit_probability(price)
        if probability is None:
            continue
        label = (
            _clip(labels[index], 48)
            if index < len(labels) and str(labels[index] or "").strip()
            else f"outcome_{index + 1}"
        )
        rendered.append({"outcome": label, "probability": probability})
    return rendered


def _first(row: dict[str, Any], *keys: str) -> Any:
    """First key present with a non-empty value. Zero counts as present.

    ``a or b or c`` collapses distinct measurements into one field and treats a
    real 0 as missing — which is exactly wrong here, because "no volume in the
    last day" is the single most informative reading a market can give.
    """
    for key in keys:
        value = row.get(key)
        if value not in (None, ""):
            return value
    return None


def _rolling_1d(row: dict[str, Any]) -> Any:
    """24-hour volume, preferring the nested rolling block over the flat alias.

    ``rollingMetrics.volume_1d`` is the provider's own reading.  The flat
    ``volume24hr`` alias is a fallback and historically the less trustworthy of
    the two, so it is consulted last rather than first.
    """
    rolling = row.get("rollingMetrics")
    if isinstance(rolling, dict):
        value = _first(rolling, "volume_1d", "volume24hr")
        if value is not None:
            return value
    return _first(row, "volume_1d", "volume24hr", "volume_24h")


def _market_row(row: dict[str, Any]) -> dict[str, Any]:
    outcome_probabilities = _outcome_probabilities(row)
    yes_probability = primary_price(row)
    no_probability = next(
        (
            item["probability"]
            for item in outcome_probabilities
            if str(item.get("outcome") or "").strip().lower() == "no"
        ),
        None,
    )
    out = {
        "condition_id": str(
            row.get("conditionId") or row.get("condition_id") or ""
        ).strip(),
        "question": _clip(row.get("question") or row.get("title") or "", CLIP_QUESTION),
        "slug": str(row.get("slug") or row.get("market_slug") or "").strip(),
        # Scalar fields keep tool observations unambiguous for the LLM.
        # The legacy yes_price alias remains for existing consumers.
        "yes_probability": yes_probability,
        "yes_price": yes_probability,
        "no_probability": no_probability,
        "outcome_probabilities": outcome_probabilities,
        # The doctrine tells the agent to rank on rolling liquidity and never on
        # lifetime volume, so the three are kept apart under the canonical names
        # the tool rows carry (``liquidity_usd``, ``volume_1d``) and the lifetime
        # total as plain ``volume``. Each is None rather than borrowed when the
        # provider did not supply it.
        "liquidity_usd": _first(row, "liquidity_usd", "liquidityNum", "liquidity"),
        "volume_1d": _rolling_1d(row),
        "volume": _first(row, "volume", "total_volume_usd"),
        "quality_flags": _first(row, "qualityFlags", "quality_flags") or [],
        # Tradeability needs these on the discovery row too: the agent is asked to
        # pick which markets deserve a detail call, and "closed" or "resolves in
        # 14 months" decides that before any snapshot is worth spending.
        "status": str(row.get("status") or "").strip() or None,
        "closed": bool(row.get("closed")) or None,
        "end_date": str(_first(row, "endDate", "end_date") or "").strip() or None,
    }
    # What a buy pays on each side. A row with mids only looks unpriceable next
    # to one with asks and is skipped as "no executable ask".
    for key in ("yes_ask", "no_ask"):
        if row.get(key) not in (None, ""):
            out[key] = row.get(key)
    if row.get("tradeable") is False:
        out["tradeable"] = False
    return out


def _snapshot_market_row(row: dict[str, Any]) -> dict[str, Any]:
    """Richer market card for get_market_snapshot (resolution/time/liquidity)."""
    base = _market_row(row)
    tags_raw = row.get("tagsList") or row.get("tags") or []
    tags: list[str] = []
    if isinstance(tags_raw, list):
        for tag in tags_raw[:8]:
            clipped = _clip(tag, 40)
            if clipped:
                tags.append(clipped)
    base.update(
        {
            # Resolution wording. The doctrine calls being wrong about what a
            # market resolves on "the most expensive mistake available here" and
            # tells the agent to read it literally — then this was the only copy
            # it ever saw, cut at 500 characters, which is mid-sentence for most
            # Polymarket criteria. WINDOW_CHAR_BUDGET is 190_000 and routinely
            # underused; 4_000 buys the whole clause and still costs ~3% of it.
            "resolution_criteria": _clip(
                row.get("resolution_criteria")
                or row.get("description")
                or row.get("eventText")
                or "",
                CLIP_RESOLUTION_CRITERIA,
            ),
            "open_interest_usd": _first(
                row, "open_interest_usd", "openInterest", "open_interest"
            ),
            # Renamed from oneDayPriceChange, which is what the provider calls it
            # and is simply wrong: predexon._normalize_market fills it from
            # metrics["oi_change_1d"], an open-interest delta. An agent reading a
            # field named "price change" as a price change is reading a different
            # quantity than the one it is being shown.
            "open_interest_change_1d": _first(
                row, "oneDayPriceChange", "one_day_price_change"
            ),
            "trades_1d": _first(row, "trades1d", "trades_1d"),
            "tags": tags,
        }
    )
    # The book behind the asks: bids, spread, and dollars resting at the top
    # levels a buy on each side would fill against.
    for key in ("yes_bid", "no_bid", "spread", "yes_ask_depth_usd", "no_ask_depth_usd"):
        if row.get(key) not in (None, ""):
            base[key] = row.get(key)
    return base


def _compact_smart_money(smart: Any) -> dict[str, Any] | None:
    if not isinstance(smart, dict) or not smart:
        return None
    positioning = smart.get("positioning")
    src = positioning if isinstance(positioning, dict) else smart
    out: dict[str, Any] = {}
    for key in (
        "smart_wallet_count",
        "net_buyers",
        "net_sellers",
        "neutral",
        "net_buyers_pct",
        "total_smart_volume",
        "total_smart_buy_volume",
        "total_smart_sell_volume",
        "avg_smart_buy_price",
        "avg_smart_sell_price",
        "avg_smart_roi",
        "avg_smart_win_rate",
        "window",
        # Polymarket's public fallback (vendors.polymarket.smart).
        "source",
        "smart_yes_wallets",
        "smart_no_wallets",
        "smart_yes_shares",
        "smart_no_shares",
        "smart_lean",
        "note",
    ):
        if src.get(key) is not None:
            out[key] = src.get(key)
        elif smart.get(key) is not None and key not in out:
            out[key] = smart.get(key)
    return out or None


def _compact_holder_row(row: dict[str, Any]) -> dict[str, Any]:
    """One holder, from the keys the tool returns (``user``, ``position_shares``)."""
    return {
        "address": _clip(
            row.get("user")
            or row.get("address")
            or row.get("wallet")
            or row.get("proxyWallet")
            or "",
            64,
        ),
        "name": _clip(row.get("name") or row.get("username") or "", 48),
        "side": _clip(row.get("side") or row.get("outcome") or "", 24),
        "position_size": _first(row, "position_shares", "position_size", "amount", "size", "shares"),
        "value": _first(row, "position_value_usd", "value", "usd_value", "position_value"),
        **{
            key: row[key]
            for key in ("avg_price", "total_pnl", "smart", "leaderboard_rank", "pnl_month")
            if row.get(key) not in (None, "")
        },
    }


def _compact_leaderboard_row(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "address": _clip(
            row.get("address")
            or row.get("user")
            or row.get("wallet")
            or row.get("proxyWallet")
            or "",
            64,
        ),
        "name": _clip(row.get("name") or row.get("username") or "", 48),
        "pnl": _first(row, "realized_pnl", "pnl", "total_pnl"),
        "volume": _first(row, "volume", "total_volume"),
        "roi": _first(row, "roi", "avg_roi"),
        **{
            key: row[key]
            for key in ("win_rate",)
            if row.get(key) not in (None, "")
        },
    }


def _listed(raw: Any, *keys: str) -> list[Any]:
    """``raw`` as a list: itself, or the first of ``keys`` that holds one."""
    if isinstance(raw, list):
        return raw
    if isinstance(raw, dict):
        for key in keys:
            if isinstance(raw.get(key), list):
                return raw[key]
    return []


def _unwrap(data: Any) -> Any:
    """A one-element list holding one dict is that dict (some tools wrap theirs)."""
    if isinstance(data, list) and len(data) == 1 and isinstance(data[0], dict):
        return data[0]
    return data


def empty_search_fingerprint(args: dict[str, Any]) -> str:
    """Identity of a find_markets call that returned no market.

    An empty answer has no condition ids to fingerprint, and keying it on them
    gave every empty search the same ``"find:"``: 26 of 27 distinct searches in
    one wake were tagged ``duplicate_result``. The search itself is the
    identity — the normalized query — so only a repeat of the same search is a
    duplicate.
    """
    query = " ".join(str(args.get("query") or "").lower().split())
    return f"find:empty:{query}"


def _rows_from_data(data: Any) -> list[Any]:
    if isinstance(data, list):
        return data
    if not isinstance(data, dict):
        return []
    listed = [
        data[key] for key in ("markets", "results", "items") if isinstance(data.get(key), list)
    ]
    for nested in listed:
        if nested:
            return nested
    if listed:
        # An empty ``markets``/``results``/``items`` list is no rows. It read as
        # falsy and fell through to ``[data]``: the envelope itself observed as
        # one blank market, news item or result.
        return []
    if isinstance(data.get("market"), dict):
        return [data["market"]]
    return [data]


def tokenize_for_grounding(text: str) -> set[str]:
    # Length ≥3 keeps tickers like btc/eth while still dropping tiny noise.
    tokens = re.findall(r"[a-z0-9]{3,}", (text or "").lower())
    return {t for t in tokens if t not in _STOP}


def observation_token_bag(observations: list[dict[str, Any]]) -> set[str]:
    bag: set[str] = set()
    for obs in observations:
        if not isinstance(obs, dict):
            continue
        bag |= tokenize_for_grounding(json.dumps(obs.get("salient") or {}, default=str))
        bag |= tokenize_for_grounding(str(obs.get("fingerprint") or ""))
        for cid in obs.get("condition_ids") or []:
            bag.add(str(cid).lower())
    return bag


def result_status(
    *,
    success: bool,
    status: str = "",
    code: str = "",
    error: str | None = None,
    partial: bool = False,
) -> str:
    """How complete one tool result is: complete | empty | partial | timeout | error.

    Reads the envelope's ``status`` and ``code`` first. The string match is for
    envelopes from a Unified MCP that predates them, whose soft timeouts came
    back as ``success: true, partial: true`` carrying nothing.
    """
    declared = str(status or "").strip().lower()
    if success:
        if declared in {"complete", "empty", "partial"}:
            return declared
        return "timeout" if partial else "complete"
    if declared == "timeout" or str(code or "").strip().lower() == "timeout":
        return "timeout"
    if declared == "error":
        return "error"
    text = str(error or "").lower()
    if partial or "timeout" in text or "timed out" in text or "deadline" in text:
        return "timeout"
    return "error"


def format_observation(
    *,
    tool_name: str,
    success: bool,
    data: Any,
    error: str | None = None,
    skip_reason: str = "",
    arguments: dict[str, Any] | None = None,
    partial: bool = False,
    status: str = "",
    code: str = "",
    partial_data: Any = None,
    reason: str = "",
) -> dict[str, Any]:
    """Build one compact observation dict + fingerprint for dedupe.

    ``obs["status"]`` is :func:`result_status` of the envelope (``skipped`` for
    a call that never ran). A timeout is never observed as a complete answer:
    rows that landed before the deadline (``partial_data``) are observed like
    data but flagged ``partial`` and fingerprinted apart, so a later complete
    answer is not taken for an echo.

    A find_markets answer with no market keeps the envelope's ``status``,
    ``code`` and ``reason``; ``obs["empty_result"]`` is True when the search
    completed and found nothing.
    """
    outcome = "skipped" if skip_reason else result_status(
        success=success, status=status, code=code, error=error, partial=partial
    )
    if not success and outcome == "timeout" and partial_data:
        obs = _observe(tool_name=tool_name, success=True, data=partial_data, arguments=arguments)
        obs["success"] = False
        obs["error"] = str(error or "")[:CLIP_ERROR]
        obs["salient"] = {**(obs.get("salient") or {}), "status": "timeout", "partial": True}
        obs["fingerprint"] = f"partial:{obs['fingerprint']}"
    else:
        obs = _observe(
            tool_name=tool_name,
            success=success,
            data=data,
            error=error,
            skip_reason=skip_reason,
            arguments=arguments,
            partial=outcome == "timeout",
        )
        if success and outcome == "partial" and isinstance(obs.get("salient"), dict):
            obs["salient"] = {**obs["salient"], "partial": True}
            if reason:
                obs["salient"]["reason"] = reason
        if tool_name == "find_markets" and obs.get("success") and not obs.get("condition_ids"):
            # An empty search used to be observed as a bare "markets: []": the
            # planner was never told the search answered.
            salient = dict(obs.get("salient") or {})
            salient["status"] = "empty" if outcome in {"complete", "empty"} else outcome
            if reason:
                salient["reason"] = reason
            obs["salient"] = salient
            obs["empty_result"] = salient["status"] == "empty"
    obs["status"] = outcome
    return obs


def _observe(
    *,
    tool_name: str,
    success: bool,
    data: Any,
    error: str | None = None,
    skip_reason: str = "",
    arguments: dict[str, Any] | None = None,
    partial: bool = False,
) -> dict[str, Any]:
    args = arguments if isinstance(arguments, dict) else {}
    obs: dict[str, Any] = {
        "tool": tool_name,
        "success": bool(success),
        "skip_reason": skip_reason or "",
        "error": str(error or "")[:CLIP_ERROR],
        "salient": {},
        "fingerprint": "",
        "condition_ids": [],
        "untrusted": is_untrusted(tool_name),
        "evidence_class": (
            "graph_context"
            if tool_name in {"load_memory_graph", "search_memory_graph"}
            else "instrument_metadata"
            if tool_name
            in {
                "find_markets",
                "get_market_snapshot",
                "get_smart_money_context",
                "scan_smart_activity",
                "get_event_bundle",
                "get_wallet_overview",
            }
            else "independent_corroboration"
        ),
    }
    if skip_reason:
        obs["evidence_class"] = "duplicate_or_echo"
        obs["fingerprint"] = f"skip:{tool_name}:{skip_reason}"
        return obs
    if not success:
        obs["evidence_class"] = "unavailable"
        obs["fingerprint"] = f"fail:{tool_name}:{obs['error'][:80]}"
        err = str(error or "").lower()
        timed_out = partial or "timeout" in err or "deadline" in err
        if tool_name == "websearch" and timed_out:
            obs["salient"] = {
                "status": "timeout",
                "partial": True,
                "query": args.get("query") or args.get("q") or args.get("keywords") or "",
            }
        return obs

    if tool_name in {"load_memory_graph", "search_memory_graph"}:
        payload = data if isinstance(data, dict) else {}
        graph_id = str(payload.get("graph_id") or args.get("graph_id") or "").strip()
        source = str(payload.get("source") or "").strip() or (
            "binding" if graph_id else "personal"
        )
        node_count = int(payload.get("node_count") or 0)
        edge_count = int(payload.get("edge_count") or 0)
        salient: dict[str, Any] = {
            "graph_id": graph_id,
            "source": source,
            "label": _clip(payload.get("label") or "", 120),
            "priority": payload.get("priority"),
            "node_count": node_count,
            "edge_count": edge_count,
            "block_preview": _clip(payload.get("block") or "", CLIP_GRAPH_BLOCK),
        }
        if tool_name == "search_memory_graph":
            salient["query"] = _clip(payload.get("query") or args.get("query") or "", 160)
        obs["salient"] = salient
        obs["fingerprint"] = (
            f"{tool_name}:{source}:{graph_id or 'personal'}:"
            f"{salient.get('query') or 'load'}"
        )
        return obs

    if tool_name == "find_markets":
        limit_raw = args.get("limit")
        # Must not be tighter than find_markets' own ceiling, or the observation
        # quietly discards markets the tool actually returned and the ids never
        # reach the registry — making them ungroundable for a follow-up call.
        try:
            cap = max(1, min(_FIND_MARKETS_CAP, int(limit_raw))) if limit_raw is not None else 25
        except (TypeError, ValueError):
            cap = 25
        rows = [_market_row(r) for r in _rows_from_data(data) if isinstance(r, dict)][:cap]
        obs["salient"] = {"markets": rows, "query": args.get("query")}
        obs["condition_ids"] = [r["condition_id"] for r in rows if r.get("condition_id")]
        obs["fingerprint"] = (
            "find:" + ",".join(obs["condition_ids"][:5])
            if obs["condition_ids"]
            else empty_search_fingerprint(args)
        )
        return obs

    if tool_name == "scan_smart_activity":
        payload = data if isinstance(data, dict) else {}
        raw_rows = payload.get("markets") if isinstance(payload.get("markets"), list) else []
        rows = []
        for raw in raw_rows[:_FIND_MARKETS_CAP]:
            if not isinstance(raw, dict):
                continue
            rows.append(
                {
                    "condition_id": str(raw.get("condition_id") or "").strip(),
                    "question": _clip(raw.get("title") or "", CLIP_QUESTION),
                    "slug": str(raw.get("market_slug") or "").strip(),
                    "smart_wallet_count": raw.get("smart_wallet_count"),
                    "smart_volume": raw.get("smart_volume"),
                    "smart_realized_pnl": raw.get("smart_realized_pnl"),
                    "avg_smart_roi": raw.get("avg_smart_roi"),
                    "net_buyers_pct": raw.get("net_buyers_pct"),
                    **{
                        key: raw[key]
                        for key in ("smart_yes_wallets", "smart_no_wallets", "smart_value_usd")
                        if raw.get(key) is not None
                    },
                }
            )
        obs["salient"] = {
            "window": payload.get("window") or args.get("window") or "7d",
            "smart_wallet_criteria": payload.get("smart_wallet_criteria") or {},
            "markets": rows,
        }
        if payload.get("source"):
            obs["salient"]["source"] = payload["source"]
        obs["condition_ids"] = [row["condition_id"] for row in rows if row["condition_id"]]
        obs["fingerprint"] = "smart_activity:" + ",".join(obs["condition_ids"][:5])
        return obs

    if tool_name == "get_event_bundle":
        payload = data if isinstance(data, dict) else {}
        raw_events = payload.get("events") if isinstance(payload.get("events"), list) else []
        events: list[dict[str, Any]] = []
        condition_ids: list[str] = []
        for event in raw_events[:20]:
            if not isinstance(event, dict):
                continue
            markets = [
                _market_row(row)
                for row in (event.get("markets") or [])[:_FIND_MARKETS_CAP]
                if isinstance(row, dict)
            ]
            condition_ids.extend(
                row["condition_id"] for row in markets if row.get("condition_id")
            )
            events.append(
                {
                    "event_slug": _clip(event.get("event_slug") or "", 100),
                    "title": _clip(event.get("title") or "", CLIP_QUESTION),
                    "category": _clip(event.get("category") or "", 48),
                    "tags": [
                        _clip(tag, 40)
                        for tag in (event.get("tags") or [])[:8]
                        if _clip(tag, 40)
                    ],
                    "markets": markets,
                }
            )
        obs["salient"] = {
            "query": payload.get("query") or args.get("query"),
            "event_slug": payload.get("event_slug") or args.get("event_slug"),
            "tag": payload.get("tag") or args.get("tag"),
            "events": events,
        }
        obs["condition_ids"] = list(dict.fromkeys(condition_ids))
        obs["fingerprint"] = "events:" + ",".join(obs["condition_ids"][:5])
        return obs

    if tool_name == "get_market_snapshot":
        market = data.get("market") if isinstance(data, dict) else None
        if not isinstance(market, dict) and isinstance(data, dict):
            market = data
        row = _snapshot_market_row(market if isinstance(market, dict) else {})
        partial_errors: list[str] = []
        if isinstance(data, dict):
            partial_errors = [
                str(item)
                for item in (data.get("partial_errors") or [])
                if str(item).strip()
            ][:8]
        # Market data only. Positioning, holders and the leaderboard belong to
        # get_smart_money_context; summarising them here too made two tools look
        # interchangeable and doubled what the window carried for one market.
        salient: dict[str, Any] = {
            "market": row,
            "condition_id": (
                str(data.get("condition_id") or "").strip()
                if isinstance(data, dict)
                else ""
            )
            or row.get("condition_id")
            or "",
        }
        if partial_errors:
            salient["partial_errors"] = partial_errors
        obs["salient"] = salient
        if row.get("condition_id"):
            obs["condition_ids"] = [row["condition_id"]]
        obs["fingerprint"] = f"snap:{row.get('condition_id') or row.get('slug')}"
        return obs

    # ``twitter_websearch`` used to be handled here as a news-shaped tool. It
    # flattened tweets into generic ``items`` rows, which put their ids under a
    # key ``register_ids`` does not walk — so a tweet found here could never
    # ground the follow-up lookup. It has its own branch below.
    if tool_name in {
        "search_news_advanced",
        "get_news_by_signal",
        "websearch",
    }:
        batch = args.get("queries") if isinstance(args, dict) else None
        batch = (
            [str(term) for term in batch if str(term or "").strip()]
            if isinstance(batch, list)
            else []
        )
        from_batch = tool_name == "websearch" and bool(batch)
        batched = tool_name == "websearch" and len(batch) > 1
        news_cap = (
            min(CLIP_NEWS_BATCH_ITEMS, CLIP_NEWS_ITEMS * len(batch))
            if batched
            else CLIP_NEWS_ITEMS
        )
        items = _rows_from_data(data)[:news_cap]
        compact = []
        fps = []
        for item in items:
            if not isinstance(item, dict):
                continue
            title = item.get("title") or item.get("text") or item.get("headline") or ""
            url = item.get("url") or item.get("link") or ""
            tid = item.get("id") or item.get("tweet_id") or ""
            compact.append(
                {
                    "title": _clip(title, CLIP_NEWS_TITLE),
                    "source": _clip(item.get("source") or item.get("user") or "", 40),
                    "url": _clip(url, 120),
                    "id": str(tid)[:64],
                    "score": item.get("score"),
                }
            )
            if tool_name == "websearch":
                excerpt = _clip(item.get("content") or "", CLIP_WEBSEARCH_EXCERPT)
                if excerpt:
                    compact[-1]["content"] = excerpt
                published = _clip(item.get("published_date") or "", 32)
                if published:
                    compact[-1]["published_date"] = published
            fps.append(str(url or tid or title)[:120].lower())
        salient: dict[str, Any] = {"items": compact}
        if from_batch:
            # ``prepare_arguments`` drops ``query`` from a batch, so reading it
            # here would label the whole result ``None`` — including a batch
            # that dedupe trimmed back down to one surviving question.
            salient["queries"] = [_clip(term, CLIP_QUESTION) for term in batch]
        else:
            salient["query"] = args.get("query")
        obs["salient"] = salient
        obs["fingerprint"] = f"{tool_name}:" + "|".join(fps[:3])
        return obs

    if tool_name == "get_twitter_tweet_by_id":
        if isinstance(data, dict):
            tid = str(data.get("id") or args.get("tweet_id") or "")
            obs["salient"] = {
                "tweet_id": tid,
                "text": _clip(data.get("text") or "", 280),
                "user": data.get("user") or data.get("username"),
            }
            obs["fingerprint"] = f"tweet:{tid}"
        return obs

    if tool_name == "get_twitter_user":
        # One tool, three unrelated payloads: profile/kol_followers return a raw
        # profile object, the four tweet modes return a tweet list, and
        # follower_events returns follower records. A single 300-char json dump
        # of whichever arrived was not readable as any of them.
        mode = str(args.get("mode") or "profile").strip().lower()
        salient: dict[str, Any] = {
            "mode": mode,
            "username": args.get("username") or args.get("from_user"),
            "keywords": args.get("keywords"),
        }
        rows = [r for r in _rows_from_data(data) if isinstance(r, dict)]
        if mode in {"user_tweets", "deleted_tweets", "search", "search_advanced"}:
            salient["tweets_n"] = len(rows)
            salient["tweets"] = [
                {
                    "id": str(_first(r, "id", "tweet_id") or "")[:32],
                    "text": _clip(_first(r, "text", "full_text") or "", 280),
                    "user": _clip(_first(r, "user", "username", "screen_name") or "", 40),
                    "created_at": _clip(_first(r, "created_at", "ts") or "", 32),
                    "likes": _first(r, "likes", "favorite_count"),
                    "retweets": _first(r, "retweets", "retweet_count"),
                }
                for r in rows[:8]
            ]
        elif mode == "follower_events":
            salient["followers_n"] = len(rows)
            salient["followers"] = [
                {
                    "user": _clip(_first(r, "user", "username") or "", 40),
                    "name": _clip(_first(r, "name",) or "", 48),
                    "followers": _first(r, "followers", "followers_count"),
                    "description": _clip(_first(r, "description", "bio") or "", 160),
                }
                for r in rows[:8]
            ]
        else:
            profile = rows[0] if len(rows) == 1 else (data if isinstance(data, dict) else {})
            profile = profile if isinstance(profile, dict) else {}
            salient["profile"] = {
                "username": _clip(_first(profile, "username", "screen_name") or "", 40),
                "name": _clip(_first(profile, "name") or "", 48),
                "followers": _first(profile, "followers", "followers_count"),
                "following": _first(profile, "following", "friends_count"),
                "verified": _first(profile, "verified", "is_verified"),
                "description": _clip(_first(profile, "description", "bio") or "", 280),
            }
        obs["salient"] = salient
        obs["fingerprint"] = (
            f"twuser:{mode}:{args.get('username')}:{args.get('keywords')}"
        )
        return obs

    if tool_name == "twitter_websearch":
        # Two possible payloads behind one tool. The 6551 ``/open/websearch``
        # surface returns link-shaped hits; when it is unavailable the tool
        # falls back to X keyword search and returns a LIST of tweets. Without
        # a branch here both shapes fell through to the generic
        # ``{"preview": "<json string>"}`` at the bottom of this function,
        # which stringified every tweet id and made them unreadable to the
        # model and unregisterable by ``register_ids``.
        rows = [r for r in _rows_from_data(data) if isinstance(r, dict)]
        salient: dict[str, Any] = {"query": _clip(args.get("query") or "", 160)}
        note = ""
        if isinstance(data, dict):
            note = _clip(data.get("note") or "", 120)
        # A tweet row always carries an id plus text; a websearch hit carries a
        # url. Decide on the rows themselves rather than trusting the note.
        tweet_rows = [r for r in rows if _first(r, "id", "tweet_id") and _first(r, "text", "full_text")]
        if tweet_rows:
            salient["source"] = "x_keyword_search"
            salient["tweets_n"] = len(tweet_rows)
            salient["tweets"] = [
                {
                    "id": str(_first(r, "id", "tweet_id") or "")[:32],
                    "text": _clip(_first(r, "text", "full_text") or "", 280),
                    "user": _clip(_first(r, "user", "userScreenName", "username", "screen_name") or "", 40),
                    "created_at": _clip(_first(r, "created_at", "createdAt", "ts") or "", 32),
                    "likes": _first(r, "likes", "favoriteCount", "favorite_count"),
                    "retweets": _first(r, "retweets", "retweetCount", "retweet_count"),
                }
                for r in tweet_rows[:8]
            ]
        else:
            salient["source"] = "websearch"
            salient["hits_n"] = len(rows)
            salient["hits"] = [
                {
                    "title": _clip(_first(r, "title", "name") or "", 140),
                    "url": _clip(_first(r, "url", "link") or "", 200),
                    "snippet": _clip(_first(r, "snippet", "content", "description") or "", 240),
                }
                for r in rows[:8]
            ]
        if note:
            salient["note"] = note
        obs["salient"] = salient
        # Fingerprint on what came back, not on what was asked: two differently
        # worded queries that surface the same posts are the same evidence.
        head = ""
        if salient.get("tweets"):
            head = "|".join(t["id"] for t in salient["tweets"][:3])
        elif salient.get("hits"):
            head = "|".join(h["url"] for h in salient["hits"][:3])
        obs["fingerprint"] = f"twsearch:{head or _clip(args.get('query') or '', 80)}"
        return obs

    if tool_name == "get_smart_money_context":
        payload = data if isinstance(data, dict) else {}
        positioning = payload.get("positioning") or payload.get("smart_money") or payload
        holders_list = _listed(
            payload.get("top_holders") or payload.get("holders"),
            "holders",
            "entries",
            "items",
            "results",
        )
        smart_compact = _compact_smart_money(
            positioning if isinstance(positioning, dict) else payload
        )
        holder_rows = [
            _compact_holder_row(h) for h in holders_list if isinstance(h, dict)
        ][:8]
        cid = str(
            args.get("condition_id")
            or payload.get("condition_id")
            or ""
        ).strip()
        leaderboard_rows = [
            _compact_leaderboard_row(r)
            for r in _listed(
                payload.get("market_leaderboard"),
                "entries",
                "leaderboard",
                "items",
                "results",
            )
            if isinstance(r, dict)
        ][:5]
        obs["salient"] = {
            "condition_id": cid,
            "window": args.get("window") or payload.get("window"),
            "smart_money": smart_compact,
            "smart_money_present": bool(smart_compact),
            "holders_n": len(holders_list),
            "holders": holder_rows,
            "market_leaderboard": leaderboard_rows,
        }
        if cid:
            obs["condition_ids"] = [cid]
        obs["fingerprint"] = f"smart:{cid or 'unknown'}:{args.get('window') or 'all'}"
        return obs

    if tool_name == "get_wallet_overview":
        payload = data if isinstance(data, dict) else {}
        identity = payload.get("identity") if isinstance(payload.get("identity"), dict) else {}
        profile = payload.get("profile") if isinstance(payload.get("profile"), dict) else {}
        address = str(
            args.get("address")
            or payload.get("address")
            or identity.get("address")
            or profile.get("address")
            or ""
        ).strip()
        positions = payload.get("positions") or payload.get("open_positions") or []
        if not isinstance(positions, list):
            positions = []
        activity = payload.get("activity") or payload.get("recent_activity") or []
        if not isinstance(activity, list):
            activity = []
        similar = payload.get("similar_wallets") or payload.get("similar") or []
        if not isinstance(similar, list):
            similar = []
        pnl = (
            payload.get("pnl")
            or payload.get("performance")
            or profile.get("pnl")
            or identity.get("pnl")
        )
        pnl_compact: dict[str, Any] = {}
        windows = payload.get("windows")
        if isinstance(windows, dict):
            for label, stats in windows.items():
                if isinstance(stats, dict):
                    pnl_compact[_clip(label, 16)] = {
                        key: stats[key]
                        for key in ("total_pnl", "roi", "win_rate")
                        if stats.get(key) is not None
                    }
        if isinstance(pnl, dict):
            for key in (
                "one_day",
                "seven_day",
                "thirty_day",
                "one_year",
                "all_time",
                "realized_pnl",
                "unrealized_pnl",
                "total_pnl",
                "roi",
                "win_rate",
            ):
                if pnl.get(key) is not None:
                    pnl_compact[key] = pnl.get(key)
        position_rows = []
        for row in positions[:6]:
            if not isinstance(row, dict):
                continue
            position_rows.append(
                {
                    "title": _clip(
                        row.get("title") or row.get("question") or row.get("market") or "",
                        100,
                    ),
                    "side": _clip(row.get("side") or row.get("outcome") or "", 24),
                    "size": row.get("size") or row.get("amount") or row.get("shares"),
                    "value": row.get("value") or row.get("usd_value") or row.get("current_value"),
                    "pnl": row.get("pnl") or row.get("realized_pnl"),
                }
            )
        similar_rows = [
            {
                "address": _clip(
                    r.get("address") or r.get("wallet") or "",
                    64,
                ),
                "name": _clip(r.get("name") or r.get("username") or "", 48),
                "similarity": r.get("similarity") or r.get("score"),
            }
            for r in similar[:5]
            if isinstance(r, dict)
        ]
        cluster = payload.get("wallet_cluster") if isinstance(payload.get("wallet_cluster"), dict) else {}
        obs["salient"] = {
            "address": _clip(address, 64),
            "name": _clip(
                identity.get("display_name")
                or identity.get("name")
                or identity.get("username")
                or profile.get("name")
                or payload.get("name")
                or "",
                64,
            ),
            "pnl": pnl_compact or None,
            "positions_n": len(positions),
            "positions": position_rows,
            "activity_n": len(activity),
            "activity_preview": [
                {
                    "type": _clip(a.get("type") or a.get("action") or "", 32),
                    "title": _clip(a.get("title") or a.get("question") or "", 80),
                    "side": _clip(a.get("side") or "", 16),
                    "amount": _first(a, "amount_usd", "amount", "size", "usdcSize"),
                }
                for a in activity[:5]
                if isinstance(a, dict)
            ],
            "similar_wallets": similar_rows,
            "partial_errors": [
                _clip(item, 80)
                for item in (payload.get("partial_errors") or [])[:4]
                if str(item).strip()
            ],
            "wallet_cluster": (
                {
                    "cluster_id": _clip(cluster.get("cluster_id") or "", 64) or None,
                    "status": _clip(cluster.get("status") or "", 32) or None,
                    "retry_after_seconds": cluster.get("retry_after_seconds"),
                    "member_count": cluster.get("member_count"),
                    "members": [
                        _clip(member.get("address") or "", 64)
                        for member in (cluster.get("members") or [])[:8]
                        if isinstance(member, dict) and _clip(member.get("address") or "", 64)
                    ],
                }
                if cluster
                else None
            ),
            "insights": _clip(
                payload.get("insights")
                or payload.get("trading_insights")
                or payload.get("summary")
                or "",
                240,
            )
            or None,
        }
        obs["fingerprint"] = f"wallet:{address.lower() or 'unknown'}"
        return obs

    if tool_name in {"get_crypto_holdings", "get_crypto_holding_changes"}:
        payload = _unwrap(data)
        rows = (
            _listed(payload, "holdings", "changes", "rows", "items", "results")
            if isinstance(payload, dict)
            else _rows_from_data(payload)
        )[:12]
        compact = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            compact.append(
                {
                    "address": _clip(
                        row.get("address") or args.get("address") or "",
                        64,
                    ),
                    "institution": _clip(
                        row.get("institution_name")
                        or row.get("institution")
                        or args.get("institution")
                        or "",
                        64,
                    ),
                    "chain": _clip(row.get("chain") or args.get("chain") or "", 32),
                    "token": _clip(
                        row.get("token_symbol")
                        or row.get("symbol")
                        or row.get("token")
                        or args.get("token_symbol")
                        or "",
                        24,
                    ),
                    "token_address": _clip(
                        row.get("token_address") or row.get("contract") or "",
                        64,
                    ),
                    "balance": _first(row, "amount", "balance", "quantity", "holdings"),
                    "usd_value": _first(row, "usd_value", "value", "value_usd"),
                    "change_type": _clip(
                        row.get("change_type") or row.get("type") or "",
                        24,
                    ),
                    "change_amount": _first(
                        row, "amount_delta", "change_amount", "delta", "change"
                    ),
                }
            )
        obs["salient"] = {
            "query": {
                "address": _clip(args.get("address") or "", 64),
                "institution": _clip(args.get("institution") or "", 64),
                "chain": _clip(args.get("chain") or "", 32),
                "token_symbol": _clip(args.get("token_symbol") or "", 24),
            },
            "holdings_n": len(rows),
            "holdings": compact,
        }
        addr = str(args.get("address") or "").strip().lower()
        obs["fingerprint"] = (
            f"{tool_name}:{addr or args.get('institution') or 'unknown'}:"
            f"{args.get('chain') or ''}:{args.get('token_symbol') or ''}"
        )
        return obs

    if tool_name == "list_news_types":
        rows = _rows_from_data(data)
        pairs: list[str] = []
        for row in rows:
            if isinstance(row, dict):
                engine = _clip(_first(row, "engine_type", "engine", "type") or "", 32)
                source = _clip(_first(row, "news_type", "source", "code", "Name") or "", 48)
                token = ":".join(p for p in (engine, source) if p)
            else:
                token = _clip(row, 48)
            if token and token not in pairs:
                pairs.append(token)
        obs["salient"] = {
            "codes_n": len(pairs),
            # These are argument values, not prose. The whole point of the call is
            # to learn the exact strings search_news_advanced's engine_types will
            # accept, so a truncated list is a call that has to be made twice.
            "codes": pairs[:120],
        }
        obs["fingerprint"] = f"{tool_name}:{len(pairs)}:{','.join(pairs[:5])}"
        return obs

    if tool_name in {"search_companies", "get_company_info"}:
        payload = _unwrap(data)
        if not payload:
            rows = []
        elif tool_name == "get_company_info" and isinstance(payload, dict):
            company = payload.get("company") if isinstance(payload.get("company"), dict) else {}
            rows = [company] if company else []
            # get_company_info's whole job is to say which report_name /
            # accession values get_company_report_text will accept.
            rows += [
                r for r in _listed(payload, "available_reports") if isinstance(r, dict)
            ][:12]
        elif isinstance(payload, dict) and not any(
            isinstance(payload.get(key), list) for key in ("companies", "results", "items")
        ):
            rows = [payload]
        else:
            rows = _listed(payload, "companies", "results", "items") or _rows_from_data(payload)
        total = len(rows)
        compact = []
        for row in rows[:20]:
            if not isinstance(row, dict):
                continue
            compact.append(
                {
                    "name": _clip(_first(row, "company_name", "name", "title") or "", 80),
                    "ticker": _clip(_first(row, "ticker", "symbol") or "", 16),
                    "cik": _clip(_first(row, "cik", "cik_str") or "", 16),
                    "report_name": _clip(
                        _first(row, "report_name", "form_type", "form", "slug") or "", 48
                    ),
                    "accession": _clip(_first(row, "accession", "accession_no") or "", 32),
                    "filed": _clip(_first(row, "filed_at", "filing_date", "date") or "", 24),
                }
            )
            compact[-1] = {k: v for k, v in compact[-1].items() if v}
        obs["salient"] = {
            "query": args.get("keyword") or args.get("company"),
            "rows_n": total,
            "rows": compact,
        }
        obs["fingerprint"] = (
            f"{tool_name}:{args.get('keyword') or args.get('company') or ''}:{len(compact)}"
        )
        return obs

    if tool_name == "get_company_report_text":
        payload = _unwrap(data)
        raw_sections = (
            _listed(payload, "sections") if isinstance(payload, dict) else _rows_from_data(payload)
        )
        rows = [r for r in raw_sections if isinstance(r, dict)][:6]
        sections = []
        for row in rows:
            body = _first(row, "section_text", "text", "content", "body") or ""
            sections.append(
                {
                    "section": _clip(
                        _first(row, "section_key", "section", "item", "title") or "", 80
                    ),
                    # Filing prose is the evidence here, not metadata about it. The
                    # provider already hard-cuts each field at 12k; clipping again
                    # at a few hundred chars left the agent reading a table of
                    # contents and calling it a 10-K.
                    "text": _clip(body, CLIP_REPORT_TEXT),
                }
            )
        if not sections and isinstance(payload, dict) and payload.get("full_text"):
            sections.append(
                {"section": "full_text", "text": _clip(payload["full_text"], CLIP_REPORT_TEXT)}
            )
        obs["salient"] = {
            "company": args.get("company"),
            "report_name": args.get("report_name"),
            "section_key": args.get("section_key") or None,
            "text_search": args.get("text_search") or None,
            "sections_n": len(raw_sections),
            "sections": sections,
        }
        obs["fingerprint"] = (
            f"report:{args.get('company')}:{args.get('report_name')}:"
            f"{args.get('section_key') or args.get('text_search') or ''}"
        )
        return obs

    obs["salient"] = {"preview": _clip(json.dumps(data, default=str), 1200)}
    obs["fingerprint"] = f"{tool_name}:{hash(obs['salient']['preview']) & 0xFFFFFFFF:x}"
    return obs
