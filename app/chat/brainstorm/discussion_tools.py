"""Parallel live-data fetch + prompt formatting for discussion mode.

No deadline is set here: each vendor call is bounded by its own HTTP client
timeout and retried at most once in ``clients.vendor_tools``.
"""
from __future__ import annotations

import asyncio
import functools
import html
import json
import logging
import re
from datetime import UTC, datetime
from typing import Any, Awaitable, Callable

from chat.brainstorm import prep_timing
from chat.brainstorm.discussion_query import DiscussionTurn, parse_discussion_turn
from chat.brainstorm.discussion_router import (
    DiscussionTool,
    market_detail_requested,
    market_order_flow_requested,
    resolve_discussion_tool_selection,
)
from chat.brainstorm.provider_adapters import (
    call_brainstorm_provider,
    extract_condition_id,
    fetch_market_detail_context,
    market_search_query,
    fetch_markets_context,
    fetch_opennews_context,
    fetch_opentwitter_context,
    fetch_smart_money_context,
    fetch_web_context,
)
from chat.brainstorm.tool_registry import BRAINSTORM_TOOL_FAMILIES
from chat.brainstorm.working_set import (
    WorkingSet,
    condition_ids_in,
    render_for_planner,
    resolve_market,
    smart_money_market,
    with_subject,
)
from chat.brainstorm.tool_policy import (
    display_family_for_tool,
    plan_brainstorm_calls,
    postprocess_planned_calls,
)
from core.config import Settings, load_settings

logger = logging.getLogger(__name__)

Fetcher = Callable[..., Awaitable[dict[str, Any]]]

_FETCHERS: dict[DiscussionTool, Fetcher] = {
    DiscussionTool.OPENNEWS: fetch_opennews_context,
    DiscussionTool.OPENTWITTER: fetch_opentwitter_context,
    DiscussionTool.WEB: fetch_web_context,
    DiscussionTool.MARKETS: fetch_markets_context,
    DiscussionTool.SMART_MONEY: fetch_smart_money_context,
}

_TOOL_USAGE_LABELS = {
    "opennews": "News",
    "opentwitter": "X / Twitter",
    "web": "Web",
    "markets": "Markets",
    "smart_money": "Smart money",
    "companies": "Companies",
    "holdings": "Holdings",
    "wallets": "Wallets",
}


def tool_display_label(family: str) -> str:
    """Human label for a live-data family ("opennews" -> "News")."""
    return _TOOL_USAGE_LABELS.get(family, family)


def _call_key(tool: str, arguments: dict[str, Any]) -> str:
    """Identity of one planned call, so a plan naming it twice runs it once."""
    try:
        args_repr = json.dumps(arguments, sort_keys=True, default=str)
    except (TypeError, ValueError):
        args_repr = repr(sorted(arguments.items()))
    return f"{tool}\x00{args_repr}"


# A progress reporter is called as each live-data source resolves so a
# streaming caller can show "News · 8 headlines" the moment it lands instead of
# only after the whole fan-out finishes. Signature: (display_tool, envelope).
ToolProgress = Callable[[str, dict[str, Any]], None]


def _report(progress: ToolProgress | None, display_tool: str, envelope: dict[str, Any]) -> None:
    if progress is None:
        return
    try:
        progress(display_tool, envelope)
    except Exception:  # noqa: BLE001 — progress is decoration, never fatal
        logger.debug("brainstorm tool progress callback failed", exc_info=True)


def _format_usd(value: Any) -> str:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "n/a"
    if number >= 1_000_000_000:
        return f"${number / 1_000_000_000:.2f}B"
    if number >= 1_000_000:
        return f"${number / 1_000_000:.2f}M"
    if number >= 1_000:
        return f"${number / 1_000:.2f}K"
    return f"${number:,.2f}"


def _primary_yes_price(item: dict[str, Any]) -> str:
    def _percent(value: Any) -> str:
        return f"{float(value) * 100:.2f}".rstrip("0").rstrip(".") + "%"

    prices = item.get("outcomePrices") or item.get("outcome_prices")
    if isinstance(prices, list) and prices:
        try:
            return _percent(prices[0])
        except (TypeError, ValueError):
            pass
    if item.get("probability") is not None:
        try:
            return _percent(item["probability"])
        except (TypeError, ValueError):
            pass
    if item.get("yes_price") is not None:
        try:
            return _percent(item["yes_price"])
        except (TypeError, ValueError):
            pass
    return ""


def _format_opennews(data: list[dict[str, Any]]) -> list[str]:
    lines: list[str] = []
    for item in data[:6]:
        # Finance-enhance rows (companies / holdings) lack article titles.
        if item.get("kind") == "whale_trade" or item.get("action"):
            action = item.get("action") or ""
            asset = item.get("asset") or ""
            size = item.get("size") or ""
            price = item.get("price") or ""
            pnl = item.get("pnl")
            wallet = str(item.get("wallet") or "")
            short_wallet = f"{wallet[:8]}…{wallet[-4:]}" if len(wallet) > 14 else wallet
            bits = [b for b in (action, asset, size) if b]
            line = " ".join(bits)
            if price:
                line += f" @ {price}"
            if pnl not in (None, ""):
                line += f", PNL {pnl}"
            source = str(item.get("source") or "")
            engine = str(item.get("engine") or "")
            src = f" ({source}" + (f"/{engine}" if engine else "") + ")" if source or engine else ""
            if short_wallet:
                line += f" [{short_wallet}]"
            lines.append(f"{line}{src}")
            continue
        if item.get("title") or item.get("summary") or item.get("source"):
            title = str(item.get("title") or "Untitled")
            source = str(item.get("source") or "")
            engine = str(item.get("engine") or "")
            score = item.get("score")
            signal = item.get("signal")
            grade = item.get("grade")
            rating = ""
            if score is not None:
                rating = f" [impact {score}"
                if grade:
                    rating += f"/{grade}"
                rating += f", signal {signal}]" if signal else "]"
            summary = str(item.get("summary") or "").strip()
            summary = summary[:180] + ("…" if len(summary) > 180 else "")
            src = f" ({source}" + (f"/{engine}" if engine else "") + ")" if source or engine else ""
            line = f"{title}{src}{rating}"
            if summary:
                line += f": {summary}"
            lines.append(line)
            continue
        if item.get("name") or item.get("ticker") or item.get("cik"):
            label = item.get("name") or item.get("ticker") or item.get("cik")
            ticker = item.get("ticker")
            bits = [str(label)]
            if ticker and str(ticker) != str(label):
                bits.append(str(ticker))
            lines.append(" — ".join(bits))
            continue
        if item.get("symbol") or item.get("token_symbol") or item.get("balance"):
            sym = item.get("token_symbol") or item.get("symbol") or "token"
            bal = item.get("balance") or item.get("amount") or item.get("value")
            lines.append(f"{sym}: {bal}" if bal is not None else str(sym))
            continue
        # Generic finance / report blob
        preview = str(
            item.get("report_name")
            or item.get("form_type")
            or item.get("text")
            or item.get("content")
            or ""
        ).strip()
        if preview:
            lines.append(preview[:220] + ("…" if len(preview) > 220 else ""))
    if not data:
        lines.append("No news results returned.")
    return lines


def _format_opentwitter(data: list[dict[str, Any]]) -> list[str]:
    lines: list[str] = []
    for item in data[:10]:
        user = str(
            item.get("user")
            or item.get("username")
            or item.get("screenName")
            or item.get("userScreenName")
            or ""
        ).strip() or "unknown"
        # Profile / follower-event rows often have name + description, no tweet text.
        if item.get("followersCount") is not None or item.get("followers") is not None:
            name = str(item.get("name") or "").strip()
            followers = item.get("followersCount")
            if followers is None:
                followers = item.get("followers")
            bio = str(item.get("description") or item.get("text") or "").strip()
            bio = bio[:160] + ("…" if len(bio) > 160 else "")
            label = f"@{user}"
            if name:
                label += f" ({name})"
            if followers is not None:
                label += f" — {followers} followers"
            if bio:
                label += f": {bio}"
            lines.append(label)
            continue
        text = str(item.get("text") or item.get("description") or "").strip()
        text = text[:220] + ("…" if len(text) > 220 else "")
        likes = item.get("likes")
        engagement = f", {int(likes)} likes" if likes is not None else ""
        created = str(item.get("created_at") or item.get("createdAt") or "")[:16]
        time_text = f" [{created}]" if created else ""
        tweet_id = str(item.get("id") or "").strip()
        id_text = f" id={tweet_id}" if tweet_id.isdigit() else ""
        lines.append(f"@{user}{engagement}{time_text}{id_text}: {text}")
    if not data:
        lines.append("No tweets returned.")
    return lines


def _format_markets(data: list[dict[str, Any]]) -> list[str]:
    lines: list[str] = []
    for item in data[:6]:
        title = str(item.get("question") or item.get("title") or "Market")
        odds = _primary_yes_price(item)
        cid = str(item.get("conditionId") or item.get("condition_id") or "")[:18]
        vol = item.get("volume24hr")
        bits = [title]
        if odds:
            bits.append(f"yes {odds}")
        if vol is not None:
            bits.append(f"24h vol {_format_usd(vol)}")
        if item.get("liquidity") is not None:
            bits.append(f"liquidity {_format_usd(item['liquidity'])}")
        if cid:
            bits.append(f"id {cid}…")
        lines.append(" — ".join(bits) if len(bits) > 1 else bits[0])
        book = item.get("order_book")
        if isinstance(book, dict):
            if book.get("error"):
                lines.append(f"YES order book unavailable: {book['error']}")
            else:
                for side in ("bids", "asks"):
                    levels = book.get(side) or []
                    summary = ", ".join(
                        f"{float(level['price']):g} × {float(level['size']):g} shares"
                        for level in levels[:5] if isinstance(level, dict)
                    )
                    lines.append(f"YES {side}: {summary or 'no resting size'}")
        trades = item.get("recent_trades")
        if isinstance(trades, list):
            if not trades:
                lines.append("Recent trades: none returned")
            for trade in trades[:5]:
                if not isinstance(trade, dict):
                    continue
                lines.append(
                    "Recent trade: "
                    f"{trade.get('timestamp') or 'time unavailable'} "
                    f"{trade.get('side') or 'side unavailable'} "
                    f"{trade.get('outcome') or 'outcome unavailable'} "
                    f"{trade.get('size') or 'size unavailable'} shares "
                    f"at {trade.get('price') or 'price unavailable'}"
                )
        if item.get("recent_trades_error"):
            lines.append(f"Recent trades unavailable: {item['recent_trades_error']}")
    if not data:
        lines.append("No markets returned.")
    return lines


def _format_smart_money(data: list[dict[str, Any]]) -> list[str]:
    lines: list[str] = []
    for item in data[:4]:
        if "error" in item and len(item) == 1:
            lines.append(str(item["error"]))
            continue
        if item.get("title") and item.get("smart_wallet_count") is not None:
            # scan_smart_activity: one ranked market per row.
            bits = [str(item["title"]), f"{item['smart_wallet_count']} smart wallets"]
            if item.get("smart_volume") is not None:
                bits.append(f"smart volume {_format_usd(item['smart_volume'])}")
            pct = item.get("net_buyers_pct")
            if isinstance(pct, (int, float)):
                bits.append(f"{round(float(pct) * 100)}% net buyers")
            if item.get("smart_yes_wallets") is not None or item.get("smart_no_wallets") is not None:
                # The public fallback counts sides instead of net flow.
                bits.append(
                    f"{item.get('smart_yes_wallets') or 0} hold YES, "
                    f"{item.get('smart_no_wallets') or 0} hold NO"
                )
            lines.append(" — ".join(bits))
            continue
        net = item.get("net_flow") or item.get("smart_money") or item
        if isinstance(net, dict):
            buyers = net.get("net_buyers") or net.get("buyers")
            sellers = net.get("net_sellers") or net.get("sellers")
            window = net.get("window") or item.get("window") or ""
            line = "Smart money positioning"
            if window:
                line += f" ({window})"
            if buyers is not None or sellers is not None:
                line += f": buyers={buyers}, sellers={sellers}"
            lines.append(line)
            holders = item.get("top_holders") or net.get("top_holders") or []
            if isinstance(holders, list):
                for holder in holders[:3]:
                    if not isinstance(holder, dict):
                        continue
                    addr = str(holder.get("address") or holder.get("wallet") or "")[:12]
                    side = holder.get("side") or holder.get("outcome") or ""
                    size = holder.get("size") or holder.get("amount")
                    lines.append(f"  holder {addr}… {side} {size}".strip())
        else:
            lines.append(str(item)[:200])
    if not data:
        lines.append("No smart-money data returned.")
    return lines


def _format_web(data: list[dict[str, Any]]) -> list[str]:
    lines: list[str] = []
    for item in data[:6]:
        title = str(item.get("title") or item.get("content") or "Untitled").strip()
        source = str(item.get("source") or "").strip()
        url = str(item.get("url") or "").strip()
        content = str(item.get("content") or "").strip()
        content = content[:180] + ("…" if len(content) > 180 else "")
        src = f" ({source})" if source else ""
        line = f"{title}{src}"
        if content and content != title:
            line += f": {content}"
        if url:
            line += f" — {url}"
        lines.append(line)
    if not data:
        lines.append("No web results returned.")
    return lines


# Fields that name a row, tried in order, for families without a dedicated
# formatter (companies, holdings, wallets).
_GENERIC_TITLE_KEYS = (
    "title", "name", "company", "entity_name", "institution", "question",
    "report_name", "token_symbol", "symbol", "address",
)
_GENERIC_MAX_FIELDS = 8
_GENERIC_MAX_VALUE_CHARS = 160


def _generic_title_key(item: dict[str, Any]) -> str | None:
    for key in _GENERIC_TITLE_KEYS:
        value = item.get(key)
        if isinstance(value, (str, int, float)) and str(value).strip():
            return key
    return None


def _generic_title(item: dict[str, Any]) -> str:
    key = _generic_title_key(item)
    return str(item[key]).strip() if key else ""


def _generic_fields(item: dict[str, Any]) -> str:
    """The row's own fields as ``key: value``, nested data as a count."""
    title_key = _generic_title_key(item)
    parts: list[str] = []
    for key, value in item.items():
        if len(parts) >= _GENERIC_MAX_FIELDS:
            break
        if value is None or value == "" or key == title_key:
            continue
        if isinstance(value, (list, tuple)):
            parts.append(f"{key}: {len(value)} items")
        elif isinstance(value, dict):
            parts.append(f"{key}: {len(value)} fields")
        else:
            text = " ".join(str(value).split())
            if len(text) > _GENERIC_MAX_VALUE_CHARS:
                text = text[: _GENERIC_MAX_VALUE_CHARS - 1] + "…"
            parts.append(f"{key}: {text}")
    return "; ".join(parts)


def _format_generic(data: list[dict[str, Any]]) -> list[str]:
    lines: list[str] = []
    for item in data[:6]:
        title = _generic_title(item)
        fields = _generic_fields(item)
        lines.append(" — ".join(part for part in (title, fields) if part) or "(empty row)")
    if not data:
        lines.append("No rows returned.")
    return lines


_FORMATTERS: dict[str, Callable[[list[dict[str, Any]]], list[str]]] = {
    "opennews": _format_opennews,
    "opentwitter": _format_opentwitter,
    "web": _format_web,
    "markets": _format_markets,
    "smart_money": _format_smart_money,
    "companies": _format_generic,
    "holdings": _format_generic,
    "wallets": _format_generic,
}


def _normalize_headline_key(text: str) -> str:
    """Collapse near-identical OpenNews headlines for dedupe."""
    value = html.unescape(str(text or "")).lower()
    value = re.sub(r"<[^>]+>", " ", value)
    value = re.sub(r"https?://\S+", " ", value)
    value = re.sub(r"^reply\s+", "", value.strip())
    value = re.sub(r"[^\w\s]+", " ", value, flags=re.UNICODE)
    return re.sub(r"\s+", " ", value).strip()


def _opennews_dedupe_key(item: dict[str, Any], index: int) -> str:
    if item.get("kind") == "whale_trade" or item.get("action"):
        parts = [
            str(item.get("wallet") or "").strip().lower(),
            str(item.get("action") or "").strip().lower(),
            str(item.get("asset") or "").strip().lower(),
            str(item.get("size") or "").strip().lower(),
            str(item.get("price") or "").strip().lower(),
        ]
        key = "|".join(parts)
        if any(parts):
            return f"whale:{key}"
    raw_title = str(
        item.get("title")
        or item.get("text")
        or item.get("description")
        or item.get("content")
        or item.get("summary")
        or ""
    )
    key = _normalize_headline_key(raw_title)
    # Short/empty titles are too weak to merge — keep them distinct.
    if len(key) < 24:
        item_id = str(item.get("id") or "").strip()
        return f"unique:{item_id or index}:{key}"
    return f"headline:{key}"


def _opennews_rank(item: dict[str, Any]) -> tuple[float, int, int, int]:
    """Higher tuple wins when choosing among duplicate headlines."""
    rating = item.get("aiRating") if isinstance(item.get("aiRating"), dict) else {}
    score = item.get("score")
    if score is None:
        score = rating.get("score")
    try:
        score_n = float(score)
    except (TypeError, ValueError):
        score_n = -1.0

    engine = str(item.get("engine") or item.get("engineType") or "").strip().lower()
    source = str(item.get("source") or item.get("newsType") or "").strip().lower()
    engine_rank = 2 if engine == "news" else (0 if engine == "meme" else 1)
    social = bool(re.search(r"\b(?:twitter|x\.com|t\.co)\b", source)) or source in {
        "twitter",
        "x",
    }
    source_rank = 0 if social else 1
    url = str(item.get("url") or item.get("link") or "").strip()
    has_url = 1 if re.match(r"^https?://", url, re.I) else 0
    return (score_n, engine_rank, source_rank, has_url)


def _dedupe_opennews_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep one row per near-identical headline (best score / preferred source)."""
    best: dict[str, tuple[tuple[float, int, int, int], int, dict[str, Any]]] = {}
    for index, item in enumerate(items):
        key = _opennews_dedupe_key(item, index)
        rank = _opennews_rank(item)
        previous = best.get(key)
        if previous is None or rank > previous[0]:
            # Preserve the first-seen cluster position when upgrading the winner.
            first_index = previous[1] if previous is not None else index
            best[key] = (rank, first_index, item)
    return [row for _, _, row in sorted(best.values(), key=lambda entry: entry[1])]


def _format_tool_result(result: dict[str, Any]) -> list[str]:
    tool = str(result.get("tool") or "")
    lines: list[str] = [f"[{tool}]"]

    if not result.get("success"):
        error = result.get("error") or "unavailable"
        lines.append(f"Data unavailable: {error}")
        return lines

    data = [row for row in (result.get("data") or []) if isinstance(row, dict)]
    if tool == "opennews":
        data = _dedupe_opennews_items(data)
    formatter = _FORMATTERS.get(tool)
    if formatter is None:
        lines.append("(unrecognized tool output)")
        return lines
    if not data:
        lines.extend(formatter(data))
        return lines
    for index, row in enumerate(data[:8], start=1):
        evidence_id = f"{tool}:{index}"
        rendered = formatter([row])
        lines.extend(f"[{evidence_id}] {line}" for line in rendered)
    return lines


def _trim_opennews_item(item: dict[str, Any]) -> dict[str, Any]:
    """Compact an OpenNews row for Evidence UI — always preserve openable URLs."""
    url = str(item.get("url") or item.get("link") or "").strip() or None
    blob = " ".join(
        str(item.get(k) or "")
        for k in ("title", "summary", "text", "description", "content")
    )
    for match in re.finditer(r"https?://[^\s)\]>\"']+", blob, re.I):
        candidate = match.group(0).rstrip(".,;:!?)]}>\"'")
        if not candidate:
            continue
        # Prefer publisher URLs over social status mirrors when both exist.
        social = bool(re.search(r"(?:twitter\.com|x\.com|t\.co)\b", (url or ""), re.I))
        candidate_social = bool(
            re.search(r"(?:twitter\.com|x\.com|t\.co)\b", candidate, re.I)
        )
        if not url or (social and not candidate_social):
            url = candidate
            if not social or not candidate_social:
                break
    if not url:
        match = re.search(r"https?://[^\s)\]>\"']+", blob, re.I)
        if match:
            url = match.group(0).rstrip(".,;:!?)]}>\"'")

    detail_text = _detail_text(
        item.get("content"),
        item.get("text"),
        item.get("summary"),
        item.get("description"),
        item.get("title"),
    )
    if item.get("kind") == "whale_trade" or item.get("action"):
        return {
            "kind": "whale_trade",
            "title": item.get("title"),
            "action": item.get("action"),
            "asset": item.get("asset"),
            "size": item.get("size"),
            "price": item.get("price"),
            "pnl": item.get("pnl"),
            "side": item.get("side"),
            "wallet": item.get("wallet"),
            "source": item.get("source") or item.get("newsType"),
            "engine": item.get("engine") or item.get("engineType"),
            "url": url,
            "detail_text": detail_text,
        }

    title = item.get("title")
    if not title:
        raw_text = str(item.get("text") or item.get("description") or item.get("content") or "")
        if raw_text:
            # Mirror OpenNews normalize: strip light HTML for Evidence headlines.
            title = re.sub(r"<[^>]+>", " ", raw_text)
            title = re.sub(r"\s+", " ", title).strip()[:220] or None
    source = item.get("source") or item.get("newsType")
    engine = item.get("engine") or item.get("engineType")
    rating = item.get("aiRating") if isinstance(item.get("aiRating"), dict) else {}

    if title or item.get("summary") or source or rating:
        return {
            "title": title,
            "source": source,
            "engine": engine,
            "score": item.get("score") if item.get("score") is not None else rating.get("score"),
            "grade": item.get("grade") if item.get("grade") is not None else rating.get("grade"),
            "signal": item.get("signal") if item.get("signal") is not None else rating.get("signal"),
            "summary": (str(item.get("summary") or rating.get("enSummary") or "").strip()[:120] or None),
            "coins": item.get("coins") or [],
            "url": url,
            "detail_text": detail_text,
        }

    # Finance / holdings / company rows — pass a compact subset.
    keep_keys = (
        "name",
        "company_name",
        "ticker",
        "cik",
        "company",
        "exchange",
        "match_kind",
        "match_score",
        "report_name",
        "form_type",
        "symbol",
        "token_symbol",
        "balance",
        "amount",
        "value",
        "chain",
        "address",
        "change_type",
    )
    trimmed = {k: item.get(k) for k in keep_keys if item.get(k) is not None}
    if url:
        trimmed["url"] = url
    if item.get("text") or item.get("content"):
        text = str(item.get("text") or item.get("content") or "")
        trimmed["text"] = text[:400] + ("…" if len(text) > 400 else "")
    if detail_text:
        trimmed["detail_text"] = detail_text
    return trimmed or {"raw": str(item)[:200]}


def _detail_text(*values: Any, max_chars: int = 2_000) -> str:
    """Bound a provider payload to plain text safe for the evidence reader."""
    for value in values:
        text = html.unescape(str(value or ""))
        text = re.sub(r"<[^>]+>", " ", text)
        text = re.sub(r"\s+", " ", text).strip()
        text = re.sub(r"\s+([,.;:!?])", r"\1", text)
        if not text:
            continue
        return text[:max_chars] + ("…" if len(text) > max_chars else "")
    return ""


def _trim_opentwitter_item(item: dict[str, Any]) -> dict[str, Any]:
    slice_name = str(item.get("_slice") or item.get("slice") or "").strip()
    text = html.unescape(str(item.get("text") or item.get("description") or "").strip())
    detail_text = _detail_text(item.get("text"), item.get("description"), item.get("name"))
    name = html.unescape(str(item.get("name") or "").strip())
    followers = item.get("followers")
    if followers is None:
        followers = item.get("followersCount")
    likes = item.get("likes")
    if likes is None:
        likes = item.get("favorite_count") or item.get("favoriteCount") or item.get("likeCount")

    if slice_name == "profile":
        parts: list[str] = []
        if name:
            parts.append(name)
        if followers is not None:
            try:
                parts.append(f"{int(followers):,} followers")
            except (TypeError, ValueError):
                parts.append(f"{followers} followers")
        bio = text
        text = " · ".join(parts) if parts else bio
    elif not text and (name or followers is not None):
        parts = []
        if name:
            parts.append(name)
        if followers is not None:
            try:
                parts.append(f"{int(followers):,} followers")
            except (TypeError, ValueError):
                parts.append(f"{followers} followers")
        text = " · ".join(parts)
    if slice_name == "deleted_tweets" and not text:
        text = "(deleted tweet)"
    if slice_name == "retweeters" and not text:
        text = name or "Retweeter"

    trimmed: dict[str, Any] = {
        "user": item.get("user") or item.get("username") or item.get("screenName"),
        "text": text[:280] + ("…" if len(text) > 280 else ""),
        "likes": likes,
        "created_at": item.get("created_at") or item.get("createdAt"),
        "url": str(item.get("url") or item.get("link") or item.get("profile_url") or "").strip()
        or None,
        "detail_text": detail_text,
    }
    if item.get("id"):
        trimmed["id"] = item.get("id")
    if slice_name:
        trimmed["slice"] = slice_name
    if followers is not None:
        trimmed["followers"] = followers
    if name:
        trimmed["name"] = name
    if slice_name == "profile":
        bio = html.unescape(str(item.get("description") or "").strip())
        if bio:
            trimmed["summary"] = bio[:200]
    return trimmed


def _trim_markets_item(item: dict[str, Any]) -> dict[str, Any]:
    prices = item.get("outcomePrices") or item.get("outcome_prices")
    yes_price = None
    if isinstance(prices, list) and prices:
        try:
            yes_price = float(prices[0])
        except (TypeError, ValueError):
            yes_price = None
    elif item.get("yes_price") is not None:
        try:
            yes_price = float(item["yes_price"])
        except (TypeError, ValueError):
            yes_price = None
    return {
        "question": item.get("question") or item.get("title"),
        "condition_id": item.get("conditionId") or item.get("condition_id"),
        "yes_price": yes_price,
        "volume": item.get("volume") or item.get("volume24hr"),
        "liquidity": item.get("liquidity"),
        "detail_text": "\n".join(_format_markets([item])),
    }


def _trim_smart_money_item(item: dict[str, Any]) -> dict[str, Any]:
    nested = item.get("smart_money") if isinstance(item.get("smart_money"), dict) else {}
    positioning = item.get("positioning") if isinstance(item.get("positioning"), dict) else {}
    holders = item.get("top_holders")
    if not isinstance(holders, list):
        holders = positioning.get("top_holders")
    if not isinstance(holders, list):
        holders = nested.get("top_holders") if isinstance(nested.get("top_holders"), list) else []
    return {
        "title": item.get("title") or positioning.get("title"),
        "smart_wallet_count": item.get("smart_wallet_count")
        if item.get("smart_wallet_count") is not None
        else positioning.get("smart_wallet_count"),
        "smart_volume": item.get("smart_volume"),
        "net_buyers_pct": item.get("net_buyers_pct")
        if item.get("net_buyers_pct") is not None
        else positioning.get("net_buyers_pct"),
        "window": item.get("window") or positioning.get("window") or nested.get("window"),
        "net_buyers": item.get("net_buyers")
        if item.get("net_buyers") is not None
        else positioning.get("net_buyers", nested.get("net_buyers")),
        "net_sellers": item.get("net_sellers")
        if item.get("net_sellers") is not None
        else positioning.get("net_sellers", nested.get("net_sellers")),
        "top_holders": holders[:5],
        "condition_id": item.get("condition_id") or item.get("conditionId"),
    }


def _trim_web_item(item: dict[str, Any]) -> dict[str, Any]:
    content = str(item.get("content") or "").strip()
    return {
        "title": item.get("title") or "",
        "url": item.get("url") or item.get("link") or "",
        "source": item.get("source") or "",
        "summary": content[:240] if content else "",
        "score": item.get("score"),
        "detail_text": _detail_text(content, item.get("summary"), item.get("title")),
    }


def _trim_generic_item(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "title": _generic_title(item),
        "summary": _generic_fields(item),
        "url": str(item.get("url") or item.get("link") or "").strip() or None,
    }


_UI_TRIMMERS: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
    "opennews": _trim_opennews_item,
    "opentwitter": _trim_opentwitter_item,
    "web": _trim_web_item,
    "markets": _trim_markets_item,
    "smart_money": _trim_smart_money_item,
    "companies": _trim_generic_item,
    "holdings": _trim_generic_item,
    "wallets": _trim_generic_item,
}


def summarize_tool_usage(
    results: list[dict[str, Any]],
    *,
    unavailable: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Return compact, user-facing status for tool families considered this turn."""
    usage: list[dict[str, Any]] = []
    seen: set[str] = set()

    for result in results:
        tool = str(result.get("tool") or "").strip()
        if not tool or tool in seen:
            continue
        seen.add(tool)
        rows = [row for row in (result.get("data") or []) if isinstance(row, dict)]
        success = bool(result.get("success"))
        usage.append(
            {
                "tool": tool,
                "label": _TOOL_USAGE_LABELS.get(tool, tool.replace("_", " ").title()),
                "status": "success" if success and rows else ("empty" if success else "failed"),
                "count": len(rows),
                "error": None if success else str(result.get("error") or "Unavailable"),
            }
        )

    for tool in unavailable or []:
        if tool in seen:
            continue
        seen.add(tool)
        usage.append(
            {
                "tool": tool,
                "label": _TOOL_USAGE_LABELS.get(tool, tool.replace("_", " ").title()),
                "status": "unavailable",
                "count": 0,
                "error": "Not configured",
            }
        )
    return usage


def _market_card_from_row(item: dict[str, Any]) -> dict[str, Any] | None:
    """Normalize planner and snapshot market rows to the existing chat card shape."""
    nested = item.get("market") if isinstance(item.get("market"), dict) else item
    if not isinstance(nested, dict):
        return None
    title = str(nested.get("question") or nested.get("title") or "").strip()
    if not title:
        return None

    card = dict(nested)
    card["question"] = title
    if not card.get("conditionId") and not card.get("condition_id"):
        condition_id = item.get("condition_id") or item.get("conditionId")
        if condition_id:
            card["condition_id"] = condition_id
    return card


def build_market_cards(results: list[dict[str, Any]], *, limit: int = 4) -> list[dict[str, Any]]:
    """Extract a small, deduplicated market-card set from actual tool output."""
    cards: list[dict[str, Any]] = []
    seen: set[str] = set()
    for result in results:
        if str(result.get("tool") or "") != DiscussionTool.MARKETS.value:
            continue
        if not result.get("success"):
            continue
        for item in result.get("data") or []:
            if not isinstance(item, dict):
                continue
            card = _market_card_from_row(item)
            if card is None:
                continue
            key = str(
                card.get("conditionId")
                or card.get("condition_id")
                or card.get("slug")
                or card.get("market_slug")
                or card.get("question")
            ).strip().casefold()
            if not key or key in seen:
                continue
            seen.add(key)
            cards.append(card)
            if len(cards) >= limit:
                return cards
    return cards


def to_live_sources(results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Map adapter envelopes to a UI-friendly live_sources payload."""
    sources: list[dict[str, Any]] = []
    retrieved_at = datetime.now(UTC).isoformat()
    for result in results:
        tool = str(result.get("tool") or "")
        trimmer = _UI_TRIMMERS.get(tool)
        raw_items = [row for row in (result.get("data") or []) if isinstance(row, dict)]
        if tool == "opennews":
            raw_items = _dedupe_opennews_items(raw_items)
        items: list[dict[str, Any]] = []
        for index, row in enumerate(raw_items[:8], start=1):
            item = trimmer(row) if trimmer else dict(row)
            item["evidence_id"] = f"{tool}:{index}"
            item["retrieved_at"] = retrieved_at
            items.append(item)
        sources.append(
            {
                "tool": tool,
                "success": bool(result.get("success")),
                "items": items,
                "error": result.get("error"),
                "retrieved_at": retrieved_at,
            }
        )
    return sources


def format_discussion_tool_context(results: list[dict[str, Any]]) -> str:
    """Render tool payloads for injection into the discussion system prompt."""
    if not results:
        return ""

    sections: list[str] = []
    for result in results:
        sections.extend(_format_tool_result(result))

    body = "\n".join(sections)
    tool_names = ", ".join(BRAINSTORM_TOOL_FAMILIES)
    return (
        "<live_data>\n"
        "Live-data source status for this turn. Cite only facts and numbers from this block. "
        "Every evidence row is prefixed with a stable source id such as "
        "[opennews:1]. When you infer or quote a claim from a row, wrap just "
        "that claim as [[source:opennews:1|claim text]]. Never use this markup "
        "for a claim not supported by that exact source id. "
        f"If a source shows unavailable, name the tool ({tool_names}) and say it failed "
        "— do not invent headlines, tweets, market odds, or smart-money flows.\n"
        f"{body}\n"
        "</live_data>"
    )


async def _invoke_fallback(
    tool: DiscussionTool,
    task: str,
    *,
    progress: ToolProgress | None = None,
    condition_id: str | None = None,
) -> dict[str, Any]:
    fetcher = _FETCHERS.get(tool)
    if fetcher is None:
        envelope = {
            "tool": tool.value,
            "success": False,
            "data": [],
            "error": "unknown tool",
        }
        _report(progress, tool.value, envelope)
        return envelope

    # Smart money answers about one market: the one the question refers to.
    extra = {"condition_id": condition_id} if tool == DiscussionTool.SMART_MONEY else {}
    try:
        envelope = await fetcher(message=task, **extra)
    except Exception as exc:  # noqa: BLE001
        envelope = {
            "tool": tool.value,
            "success": False,
            "data": [],
            "error": str(exc),
        }
    _report(progress, tool.value, envelope)
    return envelope


async def _execute_planned_calls(
    calls: list[dict[str, Any]],
    *,
    progress: ToolProgress | None = None,
) -> list[dict[str, Any]]:
    unique: dict[str, dict[str, Any]] = {}
    for call in calls:
        tool = str(call.get("tool") or "")
        args = call.get("arguments") if isinstance(call.get("arguments"), dict) else {}
        unique.setdefault(_call_key(tool, args), {"tool": tool, "arguments": args})
    planned = list(unique.values())

    async def _one(call: dict[str, Any]) -> dict[str, Any]:
        tool = call["tool"]
        display = display_family_for_tool(tool)
        envelope = await call_brainstorm_provider(tool, call["arguments"], display_tool=display)
        _report(progress, display, envelope)
        return envelope

    outcomes = await asyncio.gather(
        *[_one(call) for call in planned],
        return_exceptions=True,
    )
    results: list[dict[str, Any]] = []
    for call, outcome in zip(planned, outcomes, strict=True):
        display = display_family_for_tool(str(call.get("tool") or ""))
        if isinstance(outcome, Exception):
            envelope = {
                "tool": display,
                "success": False,
                "data": [],
                "error": str(outcome),
            }
            _report(progress, display, envelope)
            results.append(envelope)
        else:
            results.append(outcome)
    return results


def _merge_family_results(results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Collapse multiple MCP calls for the same display family into one envelope."""
    merged: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for result in results:
        tool = str(result.get("tool") or "")
        if tool not in merged:
            merged[tool] = {
                "tool": tool,
                "success": False,
                "data": [],
                "error": None,
            }
            order.append(tool)
        bucket = merged[tool]
        if result.get("success"):
            bucket["success"] = True
            bucket["error"] = None
            for row in result.get("data") or []:
                if isinstance(row, dict):
                    bucket["data"].append(row)
        elif not bucket["success"] and result.get("error"):
            bucket["error"] = result.get("error")
    return [merged[name] for name in order]


def _results_have_rows(results: list[dict[str, Any]]) -> bool:
    for result in results:
        if not result.get("success"):
            continue
        for row in result.get("data") or []:
            if isinstance(row, dict):
                return True
    return False


def _family_has_rows(results: list[dict[str, Any]], family: str) -> bool:
    return any(
        str(result.get("tool") or "") == family
        and result.get("success")
        and any(isinstance(row, dict) for row in (result.get("data") or []))
        for result in results
    )


def _replace_family_result(
    results: list[dict[str, Any]], family: str, replacement: dict[str, Any]
) -> list[dict[str, Any]]:
    """Replace a failed or empty family envelope with its recovery result."""
    replaced = False
    updated: list[dict[str, Any]] = []
    for result in results:
        if str(result.get("tool") or "") == family:
            if not replaced:
                updated.append(replacement)
                replaced = True
            continue
        updated.append(result)
    if not replaced:
        updated.append(replacement)
    return updated


async def fetch_discussion_tool_results_with_status(
    message: str,
    *,
    settings: Settings | None = None,
    progress: ToolProgress | None = None,
    on_plan: Callable[[list[dict[str, Any]]], None] | None = None,
    working_set: WorkingSet | None = None,
    planned_calls: list[dict[str, Any]] | None = None,
    subjects: tuple[str, ...] = (),
    wallet_handled: str | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Plan + execute live tools and retain configured-family availability.

    Each vendor call is bounded by its own HTTP timeout and retried at most
    once below this layer. Recovery here is one round each: the OpenNews
    topic split when News came back empty, and the adapter fallback when the
    planner produced nothing usable.

    The user's own words pick the tool families. ``working_set`` supplies
    what a follow-up refers to: the latest subject for a search that names
    none, and the market for a lookup that needs a condition id.

    ``planned_calls`` is a plan the turn classifier already made, used in
    place of the planner call; ``[]`` plans nothing, so the families run
    through the adapters. ``subjects`` are what the classifier said the
    message is about. ``wallet_handled`` is a wallet the turn already looks
    up itself, so a planned lookup of it is not run twice.
    """
    turn = parse_discussion_turn(message)
    tools, unavailable = resolve_discussion_tool_selection(turn)
    if not tools:
        return [], unavailable

    session = working_set or WorkingSet()
    search_task = with_subject(turn.task, [*subjects, *session.subjects])
    referent = resolve_market(session.markets, turn.task)
    # Smart money scans across markets when the question points at none.
    smart_referent = smart_money_market(session.markets, turn.task)
    known_ids = {
        *condition_ids_in(turn.task),
        *(market.condition_id for market in session.markets),
    }

    if DiscussionTool.MARKETS in tools and market_detail_requested(turn.task):
        # A named contract's quote needs two dependent reads: discovery yields
        # the condition id that the live snapshot (and CLOB book) requires.
        # The one-shot planner runs calls concurrently and cannot express this.
        # A market the conversation already found needs only the second.
        condition_id = extract_condition_id(turn.task) or referent
        planned = (
            [{"tool": "get_market_snapshot", "arguments": {"condition_id": condition_id}}]
            if condition_id else [
                {"tool": "find_markets", "arguments": {"query": market_search_query(search_task)}}
            ]
        )
        if on_plan is not None:
            try:
                on_plan(planned)
            except Exception:  # noqa: BLE001
                logger.debug("brainstorm on_plan callback failed", exc_info=True)
        other_tools = [tool for tool in tools if tool != DiscussionTool.MARKETS]

        async def _market_detail() -> dict[str, Any]:
            result = await prep_timing.timed(
                "market_data",
                "market_detail",
                fetch_market_detail_context(
                    message=search_task,
                    include_order_flow=market_order_flow_requested(turn.task),
                    condition_id=condition_id,
                ),
                deadline_s=prep_timing.deadline("market_data"),
                on_timeout=lambda: {
                    "tool": "markets", "success": False, "data": [], "error": "timed out",
                },
            )
            _report(progress, "markets", result)
            return result

        market_result, *other_results = await asyncio.gather(
            _market_detail(),
            *[
                _invoke_fallback(tool, search_task, progress=progress, condition_id=smart_referent)
                for tool in other_tools
            ],
        )
        return [market_result, *other_results], unavailable

    logger.info(
        "discussion tools selected tools=%s message=%r",
        [t.value for t in tools],
        turn.task[:120],
    )

    cfg = settings
    if cfg is None:
        try:
            cfg = load_settings()
        except Exception as exc:  # noqa: BLE001
            logger.warning("brainstorm settings load failed, using fallbacks: %s", exc)
            cfg = None

    planned: list[dict[str, Any]] = []
    if planned_calls is not None:
        # The turn classifier planned this turn with the guardrail; the
        # subjects it named may be what a follow-up refers to, so its search
        # terms may use them.
        planned = postprocess_planned_calls(
            planned_calls,
            turn,
            search_task=" ".join([search_task, *subjects]),
            known_condition_ids=known_ids,
            referent_condition_id=referent,
        )
    elif cfg is not None:
        try:
            # Past its deadline (voice only) the planner is dropped and the
            # families run through the adapters, as for an empty plan.
            planned = await prep_timing.timed(
                "tool_planner",
                "plan_brainstorm_calls",
                asyncio.to_thread(
                    functools.partial(
                        plan_brainstorm_calls,
                        cfg,
                        turn,
                        tools,
                        context=render_for_planner(session),
                        search_task=search_task,
                        known_condition_ids=known_ids,
                        referent_condition_id=referent,
                    )
                ),
                deadline_s=prep_timing.deadline("planner"),
                on_timeout=list,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("brainstorm planner thread failed: %s", exc)
            planned = []

    if wallet_handled:
        planned = [
            call for call in planned
            if not (
                call.get("tool") == "get_wallet_overview"
                and str((call.get("arguments") or {}).get("address") or "").strip().lower()
                == wallet_handled
            )
        ]

    if planned and on_plan is not None:
        try:
            on_plan(planned)
        except Exception:  # noqa: BLE001
            logger.debug("brainstorm on_plan callback failed", exc_info=True)

    if planned:
        planned_families = {
            display_family_for_tool(str(call.get("tool") or ""))
            for call in planned
        }
        # A planner can return a useful market or social result while omitting
        # the reporting sources the router selected. Fetch those alongside the
        # planned calls so a current-events answer has visible evidence.
        required_fallbacks = [
            tool for tool in (DiscussionTool.OPENNEWS, DiscussionTool.WEB)
            if tool in tools and tool.value not in planned_families
        ]
        planned_results, fallback_results = await asyncio.gather(
            _execute_planned_calls(planned, progress=progress),
            asyncio.gather(*[
                _invoke_fallback(tool, search_task, progress=progress, condition_id=smart_referent)
                for tool in required_fallbacks
            ]),
        )
        results = _merge_family_results([*planned_results, *fallback_results])
        # A result in a different family (often X) must not prevent News from
        # recovering. OpenNews treats a multi-subject query as highly
        # restrictive, so retry its empty envelope through the deterministic
        # topic splitter before accepting the turn's partial result.
        if (
            DiscussionTool.OPENNEWS.value in planned_families
            and not _family_has_rows(results, DiscussionTool.OPENNEWS.value)
        ):
            logger.info(
                "brainstorm OpenNews returned no rows; retrying split topic searches"
            )
            recovered_news = await _invoke_fallback(
                DiscussionTool.OPENNEWS, search_task, progress=progress
            )
            if recovered_news.get("success"):
                results = _replace_family_result(
                    results, DiscussionTool.OPENNEWS.value, recovered_news
                )
        if _results_have_rows(results):
            return results, unavailable
        logger.info(
            "brainstorm planner returned empty rows; using adapter fallbacks message=%r",
            turn.task[:120],
        )

    outcomes = await asyncio.gather(
        *[
            _invoke_fallback(tool, search_task, progress=progress, condition_id=smart_referent)
            for tool in tools
        ],
        return_exceptions=True,
    )
    results: list[dict[str, Any]] = []
    for tool, outcome in zip(tools, outcomes, strict=True):
        if isinstance(outcome, Exception):
            results.append(
                {
                    "tool": tool.value,
                    "success": False,
                    "data": [],
                    "error": str(outcome),
                }
            )
        else:
            results.append(outcome)
    return results, unavailable


async def build_discussion_tool_context_with_ui(
    message: str,
    *,
    settings: Settings | None = None,
    progress: ToolProgress | None = None,
    on_plan: Callable[[list[dict[str, Any]]], None] | None = None,
    working_set: WorkingSet | None = None,
    planned_calls: list[dict[str, Any]] | None = None,
    subjects: tuple[str, ...] = (),
    wallet_handled: str | None = None,
) -> tuple[
    str,
    list[dict[str, Any]],
    list[dict[str, Any]],
    list[dict[str, Any]],
    list[dict[str, Any]],
]:
    """Fetch tools and assemble prompt, evidence, and deterministic UI payloads."""
    results, unavailable = await fetch_discussion_tool_results_with_status(
        message,
        settings=settings,
        progress=progress,
        on_plan=on_plan,
        working_set=working_set,
        planned_calls=planned_calls,
        subjects=subjects,
        wallet_handled=wallet_handled,
    )
    unavailable_results = [
        {"tool": tool, "success": False, "data": [], "error": "Not configured"}
        for tool in unavailable
        if not any(result.get("tool") == tool for result in results)
    ]
    evidence_results = [*results, *unavailable_results]
    return (
        format_discussion_tool_context(evidence_results),
        results,
        to_live_sources(evidence_results),
        summarize_tool_usage(results, unavailable=unavailable),
        build_market_cards(results),
    )
