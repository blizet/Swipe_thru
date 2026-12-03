"""OpenNews capability for the unified MCP.

AI-rated market news from the 6551 OpenNews API (85+ sources across 6 engines,
impact score 0-100, long/short/neutral trading signal per article), plus
finance-enhancement tools (company filings and on-chain holdings evidence).

Aligned with https://github.com/6551Team/opennews-mcp tool surface.
"""
from __future__ import annotations

import asyncio
import html
import re
import time
from typing import Any

from vendors.envelope import (
    SIX551_TOKEN_MISSING,
    err,
    ok,
    opennews_max_rows,
    six551_get,
    six551_post,
    six551_token,
)

_NEWS_TYPE_PATH = "/open/news_type"
_NEWS_SEARCH_PATH = "/open/news_search"
_COMPANY_SEARCH_PATH = "/open/finance-enhance/company-search"
_COMPANY_INFO_PATH = "/open/finance-enhance/company-info"
_COMPANY_REPORT_PATH = "/open/finance-enhance/company-report-text"
_CRYPTO_HOLDINGS_PATH = "/open/finance-enhance/crypto-holdings"
_CRYPTO_HOLDING_CHANGES_PATH = "/open/finance-enhance/crypto-holding-changes"

_MAX_ARTICLES = 20


def _article_items(body: Any) -> list[dict[str, Any]]:
    if isinstance(body, list):
        return [item for item in body if isinstance(item, dict)]
    if not isinstance(body, dict):
        return []
    for key in ("data", "articles", "news", "list", "items", "results", "rows"):
        value = body.get(key)
        if isinstance(value, list):
            return [item for item in value if isinstance(item, dict)]
        if isinstance(value, dict):
            nested = _article_items(value)
            if nested:
                return nested
    return []


_HTML_TAG_RE = re.compile(r"<[^>]+>", re.I)
_WHALE_TRADE_RE = re.compile(
    r"(0x[a-fA-F0-9]{8,})\s+"
    r"(?P<action>(?:Open|Add|Reduce|Close|Flip)\s+(?:Long|Short))\s+"
    r"(?P<asset>[A-Za-z0-9._-]{1,24})\s+"
    r"(?P<size>-?\$?[\d.,]+[KMB]?)"
    r"(?:\s*,?\s*Price\s+(?P<price>-?\$?[\d.,]+[KMB]?))?"
    r"(?:\s*,?\s*PNL\s+(?P<pnl>[+\-]?\$?[\d.,]+[KMB]?))?",
    re.I,
)


def _strip_html(text: str) -> str:
    cleaned = _HTML_TAG_RE.sub(" ", html.unescape(text or ""))
    return re.sub(r"\s+", " ", cleaned).strip()


def _parse_whale_trade(raw_html: str) -> dict[str, Any] | None:
    """Parse Hyperliquid whale-trade HTML blobs into structured fields."""
    plain = _strip_html(raw_html)
    match = _WHALE_TRADE_RE.search(plain)
    if not match:
        return None
    action = re.sub(r"\s+", " ", match.group("action")).strip().title()
    side = "sell" if "short" in action.lower() else "buy"
    if "text-sell" in (raw_html or "").lower():
        side = "sell"
    elif "text-buy" in (raw_html or "").lower():
        side = "buy"
    wallet = match.group(1)
    asset = match.group("asset").upper()
    size = match.group("size")
    price = match.group("price")
    pnl = match.group("pnl")
    title_bits = [action, asset]
    if size:
        title_bits.append(size)
    title = " ".join(title_bits)
    if price:
        title = f"{title} @ {price}"
    return {
        "kind": "whale_trade",
        "wallet": wallet,
        "action": action,
        "asset": asset,
        "size": size,
        "price": price,
        "pnl": pnl,
        "side": side,
        "title": title,
    }


_URL_IN_TEXT_RE = re.compile(r"https?://[^\s)\]>\"']+", re.I)
_SOCIAL_HOST_RE = re.compile(r"(?:^|\.)(?:twitter|x|t\.co)\.", re.I)


def _http_url(value: Any) -> str:
    text = str(value or "").strip()
    if text.startswith("http://") or text.startswith("https://"):
        return text
    if text.startswith("www."):
        return f"https://{text}"
    return ""


def _headline_key(text: str) -> str:
    plain = re.sub(r"\s+", " ", _strip_html(str(text or ""))).strip().lower()
    if not plain:
        return ""
    return " ".join(plain.split()[:10])


def _link_quality(url: str) -> int:
    """Prefer publisher article URLs over social mirrors."""
    host = ""
    try:
        from urllib.parse import urlparse

        host = (urlparse(url).hostname or "").lower()
    except Exception:  # noqa: BLE001
        host = url.lower()
    if not host:
        return 0
    if _SOCIAL_HOST_RE.search(host + "."):
        return 1
    return 3


def _pick_better_url(current: str, candidate: str) -> str:
    if not candidate:
        return current
    if not current:
        return candidate
    return candidate if _link_quality(candidate) > _link_quality(current) else current


def _article_url(item: dict[str, Any], *, plain_title: str = "", summary: str = "") -> str:
    """Resolve the openable URL for an OpenNews row (never invent search pages).

    Prefer the API ``link`` field; if the body also contains a publisher URL
    (e.g. bloomberg.com inside a tweet), prefer that over a social status URL.
    """
    best = ""
    for key in (
        "link",
        "url",
        "sourceUrl",
        "source_url",
        "originUrl",
        "origin_url",
        "tweetUrl",
        "tweet_url",
        "permalink",
        "href",
    ):
        best = _pick_better_url(best, _http_url(item.get(key)))

    blob = " ".join(
        part
        for part in (
            plain_title,
            summary,
            str(item.get("text") or ""),
            str(item.get("title") or ""),
            str(item.get("description") or ""),
            str((item.get("aiRating") or {}).get("enSummary") or "")
            if isinstance(item.get("aiRating"), dict)
            else "",
        )
        if part
    )
    for match in _URL_IN_TEXT_RE.finditer(blob):
        candidate = match.group(0).rstrip(".,;:!?)]}>\"'")
        best = _pick_better_url(best, _http_url(candidate))
    return best


def _backfill_raw_links(items: list[dict[str, Any]]) -> None:
    """Copy real links onto empty-link rows that share the same headline in-batch."""
    best: dict[str, str] = {}
    for item in items:
        key = _headline_key(str(item.get("text") or item.get("title") or item.get("description") or ""))
        link = _http_url(item.get("link") or item.get("url"))
        if not key or not link:
            continue
        best[key] = _pick_better_url(best.get(key, ""), link)
    for item in items:
        if _http_url(item.get("link") or item.get("url")):
            continue
        key = _headline_key(str(item.get("text") or item.get("title") or item.get("description") or ""))
        if key and key in best:
            item["link"] = best[key]


def _normalize_article(item: dict[str, Any]) -> dict[str, Any]:
    rating = item.get("aiRating") if isinstance(item.get("aiRating"), dict) else {}
    coin_rows: list[dict[str, Any]] = []
    symbols: list[str] = []
    for coin in item.get("coins") or []:
        if not isinstance(coin, dict):
            continue
        symbol = str(coin.get("symbol") or "").strip().upper()
        if not symbol:
            continue
        symbols.append(symbol)
        coin_rows.append(
            {
                "symbol": symbol,
                "score": coin.get("score"),
                "signal": coin.get("signal"),
                "grade": coin.get("grade"),
            }
        )
    # Prefer top-level aiRating; fall back to highest coin score when present.
    score = rating.get("score")
    if score is None and coin_rows:
        coin_scores = [
            float(row["score"])
            for row in coin_rows
            if isinstance(row.get("score"), (int, float))
        ]
        if coin_scores:
            score = max(coin_scores)
    signal = str(rating.get("signal") or "") or None
    if not signal:
        for row in coin_rows:
            if row.get("signal"):
                signal = str(row["signal"])
                break

    raw_title = str(item.get("text") or item.get("title") or "").strip()
    whale = _parse_whale_trade(raw_title) if raw_title else None
    en_summary = _strip_html(str(rating.get("enSummary") or ""))
    zh_summary = _strip_html(str(rating.get("summary") or ""))
    plain_title = _strip_html(raw_title)

    # Keep source-language titles (Jin10, Weibo, TASS, etc.). Prefer EN summary
    # for agents when present; fall back to ZH / title-derived text.
    if whale:
        title = str(whale["title"])
    elif plain_title:
        title = plain_title
    elif en_summary:
        title = en_summary.split(". ")[0].strip()[:220]
    elif zh_summary:
        title = zh_summary.split(". ")[0].strip()[:220]
    else:
        title = ""

    summary = en_summary or zh_summary

    article: dict[str, Any] = {
        "id": str(item.get("id") or ""),
        "title": title,
        "source": str(item.get("newsType") or item.get("source") or ""),
        "engine": str(item.get("engineType") or item.get("engine") or ""),
        "url": _article_url(item, plain_title=plain_title, summary=summary),
        "score": score,
        "grade": rating.get("grade"),
        "signal": signal,
        "status": str(rating.get("status") or "") or None,
        "summary": summary,
        "coins": symbols[:8],
        "coin_ratings": coin_rows[:8],
        "ts": item.get("ts"),
    }
    if whale:
        article.update(
            {
                "kind": "whale_trade",
                "wallet": whale["wallet"],
                "action": whale["action"],
                "asset": whale["asset"],
                "size": whale["size"],
                "price": whale["price"],
                "pnl": whale["pnl"],
                "side": whale["side"],
            }
        )
    return article


def _bounded_limit(limit: int, *, max_rows: int | None = None) -> int:
    cap = max_rows if max_rows is not None else min(_MAX_ARTICLES, opennews_max_rows())
    return max(1, min(int(limit), cap))


def _clean_coins(coins: list[str] | str | None, *, max_coins: int = 8) -> list[str]:
    if isinstance(coins, str):
        raw = [part.strip() for part in coins.split(",")]
    else:
        raw = list(coins or [])
    return [
        str(coin).strip().upper()
        for coin in raw
        if str(coin or "").strip()
    ][:max_coins]


def _normalize_articles(payload: Any, limit: int) -> list[dict[str, Any]]:
    raw_items = _article_items(payload)
    _backfill_raw_links(raw_items)
    out: list[dict[str, Any]] = []
    for item in raw_items:
        article = _normalize_article(item)
        if not article["title"]:
            continue
        out.append(article)
        if len(out) >= limit:
            break
    return out


async def _resolve_missing_article_urls(
    articles: list[dict[str, Any]],
    *,
    token: str,
    max_lookups: int = 4,
) -> list[dict[str, Any]]:
    """Fill empty URLs by re-querying OpenNews for the same headline.

    Latest/aggregator feeds often return ``link: ""`` even though a keyword
    search for that headline returns the publisher URL (e.g. coindesk.com).
    """
    pending: list[tuple[str, dict[str, Any]]] = []
    seen: set[str] = set()
    for article in articles:
        if _http_url(article.get("url")):
            continue
        key = _headline_key(str(article.get("title") or ""))
        if not key or key in seen:
            continue
        seen.add(key)
        pending.append((key, article))
        if len(pending) >= max_lookups:
            break
    if not pending:
        return articles

    async def _lookup(key: str) -> tuple[str, str]:
        body = {"limit": 8, "page": 1, "q": key[:120]}
        try:
            payload = await six551_post(_NEWS_SEARCH_PATH, body, token)
        except Exception:  # noqa: BLE001
            return key, ""
        best = ""
        for item in _article_items(payload):
            item_key = _headline_key(str(item.get("text") or item.get("title") or ""))
            if item_key and item_key != key and not (
                key.startswith(item_key) or item_key.startswith(key)
            ):
                continue
            link = _article_url(item)
            if link:
                best = _pick_better_url(best, link)
        return key, best

    results = await asyncio.gather(*(_lookup(key) for key, _ in pending))
    found = {key: url for key, url in results if url}
    if not found:
        return articles
    for article in articles:
        if _http_url(article.get("url")):
            continue
        key = _headline_key(str(article.get("title") or ""))
        if key in found:
            article["url"] = found[key]
        else:
            # Prefix match when truncation differs slightly.
            for fkey, furl in found.items():
                if key.startswith(fkey) or fkey.startswith(key):
                    article["url"] = furl
                    break
    return articles


def _engine_types_dict(engine_types: str | dict[str, list[str]] | None) -> dict[str, list[str]] | None:
    """Parse ``engine_types`` into ``{engine: [source, ...]}``.

    Engine names (``news``, ``listing``, ``market``, ``meme``) are lowercase.
    Source codes keep the case they were sent in: the 6551 API matches them
    case-sensitively and the ``news`` engine's codes are capitalised
    (``Bloomberg``, ``Reuters``), while ``listing`` and ``market`` codes are
    lowercase. :func:`_resolve_source_codes` then fixes a wrong case.
    """
    if isinstance(engine_types, dict):
        clean: dict[str, list[str]] = {}
        for engine, sources in engine_types.items():
            engine_name = str(engine or "").strip().lower()
            if not engine_name:
                continue
            clean[engine_name] = [
                str(source).strip() for source in (sources or []) if str(source or "").strip()
            ]
        return clean or None
    if not engine_types:
        return None
    clean = {}
    for part in str(engine_types).split(";"):
        if ":" not in part:
            continue
        engine, sources = part.split(":", 1)
        engine_name = engine.strip().lower()
        if not engine_name:
            continue
        clean[engine_name] = [source.strip() for source in sources.split(",") if source.strip()]
    return clean or None


_SOURCE_CODES_TTL_S = 3600.0
_source_codes: tuple[float, dict[str, dict[str, str]]] | None = None


async def _known_source_codes() -> dict[str, dict[str, str]]:
    """``{engine: {lowercase code: code as the API spells it}}``, cached for an hour."""
    global _source_codes
    now = time.monotonic()
    if _source_codes is not None and now - _source_codes[0] < _SOURCE_CODES_TTL_S:
        return _source_codes[1]
    result = await list_news_types()
    known: dict[str, dict[str, str]] = {}
    if result.get("success"):
        for item in result.get("data") or []:
            if isinstance(item, dict):
                engine = str(item.get("engine_type") or "").strip().lower()
                code = str(item.get("news_type") or "").strip()
                if engine and code:
                    known.setdefault(engine, {})[code.lower()] = code
    if known:
        _source_codes = (now, known)
    return known


async def _resolve_source_codes(engine_types: dict[str, list[str]] | None) -> dict[str, list[str]] | None:
    """Spell each source code the way the API lists it, whatever case was sent.

    An unknown code, or a code list that cannot be fetched, passes through
    unchanged: the API then answers for it exactly as before.
    """
    if not engine_types or not any(engine_types.values()):
        return engine_types
    known = await _known_source_codes()
    if not known:
        return engine_types
    return {
        engine: [known.get(engine, {}).get(code.lower(), code) for code in sources]
        for engine, sources in engine_types.items()
    }


def _unwrap_finance_payload(payload: Any) -> Any:
    if isinstance(payload, dict):
        if payload.get("success") is False:
            raise RuntimeError(str(payload.get("error") or "finance API error"))
        if "data" in payload:
            return payload.get("data")
    return payload


def _normalize_company_row(row: dict[str, Any]) -> dict[str, Any]:
    """Flatten finance-enhance company candidates for prompts / Evidence UI."""
    raw = row.get("raw") if isinstance(row.get("raw"), dict) else {}
    name = (
        row.get("company_name")
        or row.get("name")
        or raw.get("name")
        or ""
    )
    ticker = row.get("ticker") or raw.get("ticker") or ""
    out = dict(row)
    if name:
        out["name"] = str(name)
        out["company_name"] = str(name)
    if ticker:
        out["ticker"] = str(ticker)
    return out


def _as_row_list(data: Any) -> list[dict[str, Any]]:
    if isinstance(data, list):
        return [row for row in data if isinstance(row, dict)]
    if isinstance(data, dict):
        companies = data.get("companies")
        if isinstance(companies, list):
            return [
                _normalize_company_row(row)
                for row in companies
                if isinstance(row, dict)
            ]
        return [data]
    return []


async def _search_opennews(
    *,
    tool: str,
    query: str = "",
    coins: list[str] | str | None = None,
    engine_types: dict[str, list[str]] | None = None,
    has_coin: bool = False,
    score: int | None = None,
    limit: int = 8,
) -> dict[str, Any]:
    token = six551_token()
    if not token:
        return err(tool, SIX551_TOKEN_MISSING)

    bounded = _bounded_limit(limit)
    body: dict[str, Any] = {"limit": bounded, "page": 1}
    q = str(query or "").strip()[:120]
    if q:
        body["q"] = q
    clean_coins = _clean_coins(coins)
    if clean_coins:
        body["coins"] = clean_coins
    if engine_types:
        body["engineTypes"] = engine_types
    if has_coin:
        body["hasCoin"] = True
    if score is not None:
        body["score"] = max(0, min(int(score), 100))

    try:
        payload = await six551_post(_NEWS_SEARCH_PATH, body, token)
    except Exception as exc:  # noqa: BLE001
        return err(tool, str(exc), exc=exc)

    articles = _normalize_articles(payload, bounded)
    articles = await _resolve_missing_article_urls(articles, token=token)
    return ok(tool, articles)


def _english_label(node: dict[str, Any]) -> str:
    """Prefer English display names from OpenNews source metadata."""
    for key in ("EnName", "enName", "en_name", "englishName", "english_name"):
        value = node.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _prefer_english_source_labels(value: Any) -> Any:
    """Rewrite localized Name fields to English when EnName is present."""
    if isinstance(value, list):
        return [_prefer_english_source_labels(item) for item in value]
    if not isinstance(value, dict):
        return value

    out = {k: _prefer_english_source_labels(v) for k, v in value.items()}
    english = _english_label(out)
    if english:
        if "Name" in out:
            out["Name"] = english
        if "name" in out:
            out["name"] = english
        for key in ("EnName", "enName", "en_name", "englishName", "english_name"):
            out.pop(key, None)
    return out


async def get_news_sources() -> dict[str, Any]:
    """Return the OpenNews engine tree with source metadata."""
    token = six551_token()
    if not token:
        return err("get_news_sources", SIX551_TOKEN_MISSING)
    try:
        payload = await six551_get(_NEWS_TYPE_PATH, token)
    except Exception as exc:  # noqa: BLE001
        return err("get_news_sources", str(exc), exc=exc)
    data = payload.get("data") if isinstance(payload, dict) else payload
    return ok("get_news_sources", _prefer_english_source_labels(data))


async def list_news_types() -> dict[str, Any]:
    """Return a flat list of OpenNews engine/source pairs.

    Supports the current 6551 ``/open/news_type`` shape::

        [{"code": "news", "categories": [{"code": "Bloomberg", ...}]}, ...]

    and the legacy ``engineType`` / ``children`` / ``newsType`` tree.
    """
    result = await get_news_sources()
    if not result.get("success"):
        return err("list_news_types", str(result.get("error") or "get_news_sources failed"))

    flat: list[dict[str, str]] = []

    def add(engine: str, source: Any) -> None:
        engine_s = str(engine or "").strip()
        source_s = str(source or "").strip()
        if engine_s and source_s:
            flat.append({"engine_type": engine_s, "news_type": source_s})

    def walk(value: Any, engine: str = "") -> None:
        if isinstance(value, list):
            for item in value:
                walk(item, engine)
            return
        if not isinstance(value, dict):
            return

        # Current API: engine node with categories[] of {code, name, ...}
        categories = value.get("categories")
        if isinstance(categories, list):
            engine_code = str(
                value.get("code")
                or value.get("engineType")
                or value.get("engine")
                or engine
                or ""
            ).strip()
            for cat in categories:
                if isinstance(cat, dict):
                    add(
                        engine_code,
                        cat.get("code") or cat.get("newsType") or cat.get("name"),
                    )
                elif cat:
                    add(engine_code, cat)
            return

        current_engine = str(
            value.get("engineType")
            or value.get("engine")
            or value.get("code")
            or engine
            or ""
        ).strip()

        nested: list[Any] | None = None
        for key in ("children", "sources", "list", "items", "data", "engines"):
            candidate = value.get(key)
            if isinstance(candidate, list):
                nested = candidate
                break
        if nested is not None:
            walk(nested, current_engine)
            return

        # Legacy leaf: {engineType, newsType} (or code as source under a parent engine)
        source = value.get("newsType") or value.get("type")
        if source is None and current_engine and value.get("code") not in (None, current_engine):
            source = value.get("code")
        if source is None:
            source = value.get("name")
        if current_engine and source:
            add(current_engine, source)

    walk(result.get("data"))
    seen: set[tuple[str, str]] = set()
    unique = []
    for item in flat:
        key = (item["engine_type"], item["news_type"])
        if key not in seen:
            seen.add(key)
            unique.append(item)
    return ok("list_news_types", unique)


async def search_news_advanced(
    *,
    coins: list[str] | str | None = None,
    query: str = "",
    keyword: str = "",
    engine_types: str | dict[str, list[str]] | None = None,
    has_coin: bool = False,
    min_score: int = 0,
    limit: int = 10,
) -> dict[str, Any]:
    """Search OpenNews with combined coin, keyword, engine, and score filters.

    Covers latest/broad scans (no filters), keyword or coin deep-dives,
    engine/source filters via ``engine_types``, and min impact score.
    """
    result = await _search_opennews(
        tool="search_news_advanced",
        query=str(query or keyword or "").strip(),
        coins=coins,
        engine_types=await _resolve_source_codes(_engine_types_dict(engine_types)),
        has_coin=has_coin,
        score=min_score if min_score > 0 else None,
        limit=limit,
    )
    if not result.get("success"):
        return result
    if min_score > 0:
        rows = list(result.get("data") or [])
        rows.sort(
            key=lambda row: float(row.get("score") or 0)
            if isinstance(row, dict)
            else 0.0,
            reverse=True,
        )
        return ok("search_news_advanced", rows)
    return result


async def get_news_by_signal(
    *,
    signal: str,
    limit: int = 10,
) -> dict[str, Any]:
    """Get OpenNews items filtered by AI trading signal."""
    clean_signal = str(signal or "").strip().lower()
    if clean_signal not in {"long", "short", "neutral"}:
        return err("get_news_by_signal", "signal must be long, short, or neutral")

    token = six551_token()
    if not token:
        return err("get_news_by_signal", SIX551_TOKEN_MISSING)

    bounded = _bounded_limit(limit)
    fetch_limit = _bounded_limit(bounded * 3, max_rows=opennews_max_rows())
    try:
        payload = await six551_post(
            _NEWS_SEARCH_PATH,
            {"limit": fetch_limit, "page": 1},
            token,
        )
    except Exception as exc:  # noqa: BLE001
        return err("get_news_by_signal", str(exc), exc=exc)

    articles = [
        article
        for article in _normalize_articles(payload, fetch_limit)
        if article.get("signal") == clean_signal
        and (article.get("status") in (None, "", "done"))
    ][:bounded]
    articles = await _resolve_missing_article_urls(articles, token=token)
    return ok("get_news_by_signal", articles)


# Soft failures the 6551 finance API reports inside ``data.status`` while the
# HTTP call succeeded: status -> (envelope code, one line telling the agent what to change).
_SOFT_STATUSES: dict[str, tuple[str, str]] = {
    "invalid_input": ("invalid_input", "an argument is not accepted; check chain, addresses and dates"),
    "no_known_institutional_addresses": ("unsupported", "that institution is not in the registry; look the address up and pass `address`"),
    "section_not_found": ("not_found", "no such section; copy a section_key from a previous result or use text_search"),
    "entity_not_found": ("not_found", "nothing matched; change the arguments (for changes, omit the dates)"),
    "no_holdings": ("no_data", "the address holds nothing on that chain"),
    "no_data": ("no_data", "no data for these arguments"),
}


def _finish(tool: str, rows: list[Any]) -> dict[str, Any]:
    """``ok`` for real rows; the status contract for a soft failure inside them.

    A single row whose ``status`` is a known soft failure is an envelope-level
    outcome (``error`` for bad input, ``empty`` with a code otherwise), never a
    success carrying a failing status the agent has to dig out of ``data``.
    """
    if len(rows) == 1 and isinstance(rows[0], dict):
        status = str(rows[0].get("status") or "").strip().lower()
        soft = _SOFT_STATUSES.get(status)
        if soft is not None:
            code, advice = soft
            if code == "invalid_input":
                return err(tool, advice, code=code)
            return ok(tool, [], status="empty", reason=advice, code=code)
    return ok(tool, rows)


async def search_companies(
    *,
    keyword: str,
    limit: int = 20,
    auto_collect: bool = True,
) -> dict[str, Any]:
    """Search public company candidates by keyword, ticker, CIK, or name."""
    token = six551_token()
    if not token:
        return err("search_companies", SIX551_TOKEN_MISSING)
    q = str(keyword or "").strip()
    if not q:
        return err("search_companies", "keyword is required")
    body = {
        "keyword": q,
        "limit": _bounded_limit(limit, max_rows=100),
        "auto_collect": bool(auto_collect),
    }
    try:
        payload = await six551_post(_COMPANY_SEARCH_PATH, body, token)
        data = _unwrap_finance_payload(payload)
    except Exception as exc:  # noqa: BLE001
        return err("search_companies", str(exc), exc=exc)
    return ok("search_companies", _as_row_list(data)[: body["limit"]])


async def get_company_info(
    *,
    company: str,
    auto_collect: bool = True,
    filing_limit: int = 30,
    fact_limit: int = 0,
    include_all_filings: bool = False,
) -> dict[str, Any]:
    """Resolve a company and list available filings / reports / transcripts."""
    token = six551_token()
    if not token:
        return err("get_company_info", SIX551_TOKEN_MISSING)
    name = str(company or "").strip()
    if not name:
        return err("get_company_info", "company is required")
    body = {
        "company": name,
        "auto_collect": bool(auto_collect),
        "filing_limit": max(1, min(int(filing_limit), 1000)),
        "fact_limit": max(1, min(int(fact_limit), 20000)),
        "include_all_filings": bool(include_all_filings),
    }
    try:
        payload = await six551_post(_COMPANY_INFO_PATH, body, token)
        data = _unwrap_finance_payload(payload)
    except Exception as exc:  # noqa: BLE001
        return err("get_company_info", str(exc), exc=exc)
    return _finish("get_company_info", _as_row_list(data))


async def get_company_report_text(
    *,
    company: str,
    report_name: str,
    accession: str = "",
    form_type: str = "",
    section_key: str = "",
    text_search: str = "",
    auto_collect: bool = True,
    max_section_chars: int = 20000,
    filing_search_limit: int = 300,
    section_limit: int = 50,
) -> dict[str, Any]:
    """Fetch SEC filing, research report, or earnings-call transcript text."""
    token = six551_token()
    if not token:
        return err("get_company_report_text", SIX551_TOKEN_MISSING)
    name = str(company or "").strip()
    report = str(report_name or "").strip()
    if not name or not report:
        return err("get_company_report_text", "company and report_name are required")
    body: dict[str, Any] = {
        "company": name,
        "report_name": report,
        "auto_collect": bool(auto_collect),
        "max_section_chars": max(1, min(int(max_section_chars), 100000)),
        "filing_search_limit": max(1, min(int(filing_search_limit), 1000)),
        "section_limit": max(1, min(int(section_limit), 1000)),
    }
    for key, value in (
        ("accession", accession),
        ("form_type", form_type),
        ("section_key", section_key),
        ("text_search", text_search),
    ):
        if str(value or "").strip():
            body[key] = str(value).strip()
    try:
        payload = await six551_post(_COMPANY_REPORT_PATH, body, token)
        data = _unwrap_finance_payload(payload)
    except Exception as exc:  # noqa: BLE001
        return err("get_company_report_text", str(exc), exc=exc)
    rows = _as_row_list(data)
    # Truncate long text fields for LLM / UI budgets.
    for row in rows:
        for key in ("text", "content", "body"):
            if isinstance(row.get(key), str) and len(row[key]) > 12000:
                row[key] = row[key][:12000] + "…"
    return _finish("get_company_report_text", rows)


async def get_crypto_holdings(
    *,
    institution: str = "",
    address: str = "",
    chain: str = "",
    token_symbol: str = "",
    token_address: str = "",
    as_of: str = "",
    auto_collect: bool = True,
    force_collect: bool = False,
    collect_max_rows: int = 0,
    limit: int = 25,
) -> dict[str, Any]:
    """Query wallet-visible on-chain holdings evidence (not beneficial ownership)."""
    token = six551_token()
    if not token:
        return err("get_crypto_holdings", SIX551_TOKEN_MISSING)
    if not str(address or "").strip() and not str(institution or "").strip():
        return err("get_crypto_holdings", "address or institution is required")
    body: dict[str, Any] = {
        "auto_collect": bool(auto_collect),
        "force_collect": bool(force_collect),
        "limit": _bounded_limit(limit, max_rows=1000),
    }
    optional = {
        "institution": institution,
        "address": address,
        "chain": chain,
        "token_symbol": token_symbol,
        "token_address": token_address,
        "as_of": as_of,
    }
    body.update({k: str(v).strip() for k, v in optional.items() if str(v or "").strip()})
    if collect_max_rows > 0:
        body["collect_max_rows"] = max(1, min(int(collect_max_rows), 10000))
    try:
        payload = await six551_post(_CRYPTO_HOLDINGS_PATH, body, token)
        data = _unwrap_finance_payload(payload)
    except Exception as exc:  # noqa: BLE001
        return err("get_crypto_holdings", str(exc), exc=exc)
    return _finish("get_crypto_holdings", _as_row_list(data)[: body["limit"]])


async def get_crypto_holding_changes(
    *,
    institution: str = "",
    address: str = "",
    chain: str = "",
    token_symbol: str = "",
    token_address: str = "",
    change_types: str | list[str] = "",
    start_date: str = "",
    end_date: str = "",
    include_unchanged: bool = False,
    auto_collect: bool = False,
    force_collect: bool = False,
    collect_max_rows: int = 0,
    limit: int = 25,
) -> dict[str, Any]:
    """Query on-chain holdings changes between adjacent wallet snapshots."""
    token = six551_token()
    if not token:
        return err("get_crypto_holding_changes", SIX551_TOKEN_MISSING)
    if not str(address or "").strip() and not str(institution or "").strip():
        return err("get_crypto_holding_changes", "address or institution is required")
    if isinstance(change_types, str):
        change_list = [part.strip() for part in change_types.split(",") if part.strip()]
    else:
        change_list = [str(part).strip() for part in (change_types or []) if str(part).strip()]
    body: dict[str, Any] = {
        "include_unchanged": bool(include_unchanged),
        "auto_collect": bool(auto_collect),
        "force_collect": bool(force_collect),
        "limit": _bounded_limit(limit, max_rows=1000),
    }
    optional = {
        "institution": institution,
        "address": address,
        "chain": chain,
        "token_symbol": token_symbol,
        "token_address": token_address,
        "start_date": start_date,
        "end_date": end_date,
    }
    body.update({k: str(v).strip() for k, v in optional.items() if str(v or "").strip()})
    if change_list:
        body["change_types"] = change_list
    if collect_max_rows > 0:
        body["collect_max_rows"] = max(1, min(int(collect_max_rows), 10000))
    try:
        payload = await six551_post(_CRYPTO_HOLDING_CHANGES_PATH, body, token)
        data = _unwrap_finance_payload(payload)
    except Exception as exc:  # noqa: BLE001
        return err("get_crypto_holding_changes", str(exc), exc=exc)
    return _finish("get_crypto_holding_changes", _as_row_list(data)[: body["limit"]])
