"""NewsLiquid trigger create client (shared platform token).

Creates triggers via ``POST /news-platform/v2/strategies`` using
``NEWSLIQUID_APP_TOKEN`` (NewsLiquid app JWT). End users never supply tokens.
"""
from __future__ import annotations

import logging
import os
import re
import uuid
from typing import Any

import httpx
from core import http_pool

logger = logging.getLogger(__name__)

SOURCE_TYPES = ("market", "news", "twitter", "wallet")

# Scope item modes. "exclude" is live-verified: a create carrying both an include
# and an exclude coin item round-trips unchanged on read-back.
SCOPE_MODE_INCLUDE = "include"
SCOPE_MODE_EXCLUDE = "exclude"

# Live-verified NewsLiquid news engine source codes (from GET /open/news_type).
NEWS_SOURCES: tuple[str, ...] = (
    "6551News",
    "6551Tradfi",
    "BWEnews",
    "Bloomberg",
    "Reuters",
    "jin10",
    "A16Z",
    "AGGRNEWS",
    "Velo",
    "BBC",
    "Binance",
    "Blockworks",
    "Business Insider",
    "Chainwire",
    "CNBC",
    "CNN",
    "Coindesk",
    "Cointelegraph",
    "Crypto Narratives",
    "Decrypt",
    "DlNews",
    "FT",
    "Interfax",
    "Medium",
    "MS NOW",
    "Politico",
    "PRNewswire",
    "Techcrunch",
    "Techinasia",
    "Telegram",
    "Telegraph",
    "The Big Whale",
    "The Block",
    "The Verge",
    "Token Relations",
    "Treasury",
    "Truth Social",
    "Twitter",
    "Twitter Profile",
    "USTR",
    "Weibo",
    "Wired",
    "Coinbase",
    "GlobeNewswire",
    "Business Wire",
    "Crypto in America",
    "Fox Business",
    "TASS",
    "Welt",
    "Handelsblatt",
    "Ambrey",
    "ECB",
    "Adweek",
    "Puck",
    "Washington Examiner",
    "The Sun",
    "Dailywire",
    "Breitbart",
    "LBC",
    "Google",
    "MMSnews",
    "mlmonchain",
    "farsna",
)

# Major coins for Symbol / Related Coins (no public coin-list API; product major set).
MAJOR_COINS: tuple[str, ...] = (
    "BTC",
    "ETH",
    "WETH",
    "SOL",
    "BNB",
    "XRP",
    "DOGE",
    "ADA",
    "AVAX",
    "LINK",
    "DOT",
    "MATIC",
    "ARB",
    "OP",
    "SUI",
    "TON",
    "TRX",
    "LTC",
    "UNI",
    "AAVE",
    "APT",
    "NEAR",
    "FIL",
    "ATOM",
    "PEPE",
    "SHIB",
    "WIF",
    "BONK",
    "HYPE",
)

# Screenshot CEX list (verified on create).
MARKET_CEX: tuple[str, ...] = (
    "binance",
    "okx",
    "bybit",
    "hyperliquid",
    "aster",
)

# Screenshot market metrics (verified on create).
_MARKET_METRICS: tuple[tuple[str, str], ...] = (
    ("price_rise_pct", "Price rise percentage"),
    ("price_drop_pct", "Price drop percentage"),
    ("price_move_pct", "Price move percentage (either direction)"),
    ("oi_rise_pct", "Open interest rise percentage"),
    ("oi_drop_pct", "Open interest drop percentage"),
    ("oi_move_pct", "Open interest move percentage (either direction)"),
    ("open_interest_value", "Open interest value (USD)"),
    ("funding_rate_high", "Funding rate high (longs pay shorts)"),
    ("funding_rate_low", "Funding rate low (shorts pay longs)"),
    ("funding_rate_abs", "Funding rate absolute value (either direction)"),
    ("volume_rise_pct", "Volume rise percentage"),
    ("volume_fall_pct", "Volume drop percentage"),
    ("volume_move_pct", "Volume move percentage (either direction)"),
    ("volume_24h", "24h trading volume (USD)"),
    ("whale_total_position_rise_pct", "Whale total position rise percentage"),
    ("whale_total_position_drop_pct", "Whale total position drop percentage"),
    ("whale_total_position_move_pct", "Whale total position move percentage"),
    ("whale_position_rise_pct", "Whale total position rise percentage (alt)"),
    ("whale_oi_ratio", "Whale OI ratio"),
)

# UI platform names only (verified: polymarket / hyperliquid).
_WALLET_PLATFORMS = (
    ("polymarket", "Polymarket"),
    ("hyperliquid", "Perps"),
)

# From OpenTwitter / twitter_wss docs + add_twitter_watch flags.
TWITTER_EVENT_TYPES: tuple[tuple[str, str], ...] = (
    ("NEW_TWEET", "New Tweet"),
    ("NEW_TWEET_REPLY", "New Reply"),
    ("NEW_TWEET_QUOTE", "New Quote"),
    ("NEW_RETWEET", "Retweet"),
    ("NEW_FOLLOWER", "New Follower"),
    ("NEW_UNFOLLOWER", "Unfollower"),
    ("UPDATE_NAME", "Name Update"),
    ("UPDATE_DESCRIPTION", "Description Update"),
    ("UPDATE_AVATAR", "Avatar Update"),
    ("UPDATE_BANNER", "Banner Update"),
    ("CA", "CA"),
    ("TWEET_TOPPING", "Pinned Tweet"),
    ("DELETE", "Deleted Tweet"),
)


class NewsLiquidTriggerError(Exception):
    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


def newsliquid_app_token() -> str:
    return (os.getenv("NEWSLIQUID_APP_TOKEN") or "").strip()


def newsliquid_api_base() -> str:
    return (
        os.getenv("NEWSLIQUID_API_BASE") or os.getenv("OPENNEWS_API_BASE") or "https://ai.6551.io"
    ).rstrip("/")


def _headers() -> dict[str, str]:
    token = newsliquid_app_token()
    if not token:
        raise NewsLiquidTriggerError(
            "NEWSLIQUID_APP_TOKEN is not configured on the server.",
            status_code=503,
        )
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json, text/plain, */*",
        "Content-Type": "application/json",
        "Origin": "https://app.newsliquid.com",
        "Referer": "https://app.newsliquid.com/",
        "Accept-Language": "en",
        "X-Language": "en",
    }


def _split_csv(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(v).strip() for v in value if str(v).strip()]
    text = str(value or "").strip()
    if not text:
        return []
    return [part.strip() for part in re.split(r"[,;\n]+", text) if part.strip()]


def _clean_handle(value: str) -> str:
    return value.strip().lstrip("@")


def _new_group_id() -> str:
    return f"g-{uuid.uuid4().hex[:8]}"


def _normalize_condition_item(raw: dict[str, Any], *, source_type: str) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    item_type = str(raw.get("type") or "").strip().lower()
    if item_type in {"event_type", "eventtype", "event"}:
        events = _split_csv(
            raw.get("eventTypes")
            or raw.get("event_types")
            or raw.get("values")
            or raw.get("keywords")
            or ""
        )
        if not events:
            return None
        return {"type": "event_type", "operator": "", "eventTypes": events}
    if item_type == "keyword":
        keywords = _split_csv(raw.get("keywords") or raw.get("keyword") or "")
        match_type = str(raw.get("matchType") or raw.get("match_type") or "contains").lower()
        if match_type not in {"contains", "exact"}:
            match_type = "contains"
        # Empty keywords allowed for twitter (optional filter).
        item = {
            "type": "keyword",
            "operator": str(raw.get("operator") or "hit"),
            "matchType": match_type,
        }
        if keywords:
            item["keywords"] = keywords
        elif source_type != "twitter":
            return None
        else:
            item["keywords"] = []
        return item
    if item_type == "metric":
        metric = str(raw.get("metric") or "").strip()
        if not metric:
            return None
        item: dict[str, Any] = {
            "type": "metric",
            "metric": metric,
            "operator": str(raw.get("operator") or ">="),
            "value": raw.get("value", 0),
        }
        if raw.get("window") is not None and str(raw.get("window")).strip() != "":
            try:
                item["window"] = int(raw["window"])
            except (TypeError, ValueError):
                pass
        if raw.get("valueUnit") or raw.get("value_unit"):
            item["valueUnit"] = str(raw.get("valueUnit") or raw.get("value_unit"))
        if source_type == "news" and metric == "news_score":
            item.pop("window", None)
        return item
    return None


def _normalize_groups(raw_groups: Any, *, source_type: str) -> list[dict[str, Any]]:
    groups_in = raw_groups if isinstance(raw_groups, list) else []
    groups: list[dict[str, Any]] = []
    for raw in groups_in:
        if not isinstance(raw, dict):
            continue
        items_in = raw.get("items") if isinstance(raw.get("items"), list) else []
        items = [
            item
            for item in (_normalize_condition_item(i, source_type=source_type) for i in items_in)
            if item
        ]
        if not items:
            continue
        groups.append(
            {
                "id": str(raw.get("id") or _new_group_id()),
                "logic": str(raw.get("logic") or "and").lower() or "and",
                "items": items,
            }
        )
    return groups


def _default_groups(source_type: str, form: dict[str, Any]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    if source_type == "news":
        try:
            score_val = float(form.get("news_score", form.get("min_score", 50)))
        except (TypeError, ValueError):
            score_val = 50
        items.append({"type": "metric", "metric": "news_score", "operator": ">=", "value": score_val})
        keywords = _split_csv(form.get("keywords") or form.get("keyword") or "")
        if keywords:
            items.append(
                {
                    "type": "keyword",
                    "operator": "hit",
                    "matchType": "contains",
                    "keywords": keywords,
                }
            )
    elif source_type == "market":
        metric = str(form.get("metric") or "price_rise_pct").strip() or "price_rise_pct"
        try:
            window = int(form.get("window") or 300)
        except (TypeError, ValueError):
            window = 300
        try:
            value = float(
                form.get("threshold") if form.get("threshold") is not None else form.get("value") or 5
            )
        except (TypeError, ValueError):
            value = 5
        items.append(
            {
                "type": "metric",
                "metric": metric,
                "window": window,
                "operator": str(form.get("operator") or ">="),
                "value": value,
            }
        )
    elif source_type == "twitter":
        keywords = _split_csv(form.get("keywords") or form.get("keyword") or "")
        if keywords:
            items.append(
                {
                    "type": "keyword",
                    "operator": "hit",
                    "matchType": "contains",
                    "keywords": keywords,
                }
            )
    elif source_type == "wallet":
        try:
            value = float(
                form.get("threshold") if form.get("threshold") is not None else form.get("value") or 100000
            )
        except (TypeError, ValueError):
            value = 100000
        items.append(
            {
                "type": "metric",
                "metric": str(form.get("metric") or "transfer_usd"),
                "operator": str(form.get("operator") or ">="),
                "value": value,
            }
        )
    if not items:
        return []
    return [{"id": "default", "logic": "and", "items": items}]


def _has_scope_item(items: list[dict[str, Any]], typ: str, mode: str) -> bool:
    """Whether ``items`` already scopes ``typ`` in that direction.

    Keyed on (type, mode), not type alone: an exclude item must not suppress the
    include shorthand, which would silently drop the user's Related Coins.
    """
    return any(
        str(i.get("type") or "") == typ
        and str(i.get("mode") or SCOPE_MODE_INCLUDE) == mode
        for i in items
    )


def _scoped_in(items: list[dict[str, Any]], typ: str) -> set[str]:
    """Values already scoped *in* under ``typ``, upper-cased for comparison."""
    out: set[str] = set()
    for item in items:
        if str(item.get("type") or "") != typ:
            continue
        if str(item.get("mode") or SCOPE_MODE_INCLUDE) != SCOPE_MODE_INCLUDE:
            continue
        out.update(str(v).strip().upper() for v in (item.get("values") or []))
    return out


def _append_excluded_coins(items: list[dict[str, Any]], raw_values: Any) -> None:
    """Append a coin/exclude item, minus anything already scoped in.

    A coin on both lists can never match, so the positive scope wins. Call this
    *after* the include append so the subtraction sees it. Order is preserved
    rather than set-derived, which would randomize the payload run to run.
    """
    if _has_scope_item(items, "coin", SCOPE_MODE_EXCLUDE):
        return
    scoped_in = _scoped_in(items, "coin")
    values: list[str] = []
    for coin in _split_csv(raw_values):
        upper = coin.upper()
        if upper not in scoped_in and upper not in values:
            values.append(upper)
    if values:
        items.append({"type": "coin", "mode": SCOPE_MODE_EXCLUDE, "values": values})


def _build_scope(source_type: str, form: dict[str, Any]) -> dict[str, Any]:
    items: list[dict[str, Any]] = []
    scope_in = form.get("scope") if isinstance(form.get("scope"), dict) else {}
    raw_items = scope_in.get("items") if isinstance(scope_in.get("items"), list) else []
    for raw in raw_items:
        if not isinstance(raw, dict):
            continue
        values = _split_csv(raw.get("values") or [])
        typ = str(raw.get("type") or "").strip()
        if not typ or not values:
            continue
        if typ in {"twitter", "handle", "account", "username", "tw_account", "twAccount"}:
            values = [_clean_handle(v) for v in values]
            typ = "tw_account" if source_type == "twitter" else typ
        mode = str(raw.get("mode") or SCOPE_MODE_INCLUDE).strip().lower()
        items.append({"type": typ, "mode": mode, "values": values})

    if source_type == "news":
        coins = _split_csv(form.get("coins") or form.get("symbols") or "")
        if coins and not _has_scope_item(items, "coin", SCOPE_MODE_INCLUDE):
            items.append(
                {"type": "coin", "mode": SCOPE_MODE_INCLUDE, "values": [c.upper() for c in coins]}
            )
        _append_excluded_coins(
            items, form.get("excluded_coins") or form.get("excluded_symbols") or ""
        )
        news_types = _split_csv(
            form.get("news_types")
            or form.get("news_sources")
            or form.get("sources")
            or ""
        )
        if news_types and not _has_scope_item(items, "news_type", SCOPE_MODE_INCLUDE):
            items.append(
                {"type": "news_type", "mode": SCOPE_MODE_INCLUDE, "values": news_types}
            )
    elif source_type == "market":
        symbols = _split_csv(form.get("symbols") or form.get("coins") or "")
        if symbols and not _has_scope_item(items, "coin", SCOPE_MODE_INCLUDE):
            items.append(
                {"type": "coin", "mode": SCOPE_MODE_INCLUDE, "values": [s.upper() for s in symbols]}
            )
        _append_excluded_coins(
            items, form.get("excluded_symbols") or form.get("excluded_coins") or ""
        )
        exchanges = _split_csv(form.get("exchanges") or form.get("cex") or "")
        if exchanges and not _has_scope_item(items, "exchange", SCOPE_MODE_INCLUDE):
            items.append(
                {
                    "type": "exchange",
                    "mode": SCOPE_MODE_INCLUDE,
                    "values": [e.lower() for e in exchanges],
                }
            )
    elif source_type == "twitter":
        handles = [
            _clean_handle(h)
            for h in _split_csv(
                form.get("twitter_accounts") or form.get("accounts") or form.get("handles") or ""
            )
        ]
        if handles and not _has_scope_item(items, "tw_account", SCOPE_MODE_INCLUDE):
            items.append(
                {"type": "tw_account", "mode": SCOPE_MODE_INCLUDE, "values": handles}
            )
    elif source_type == "wallet":
        wallets = _split_csv(
            form.get("wallets") or form.get("wallet_address") or form.get("address") or ""
        )
        platform = str(form.get("platform") or "polymarket").strip().lower() or "polymarket"
        if wallets and not _has_scope_item(items, "wallet", SCOPE_MODE_INCLUDE):
            items.append({"type": "wallet", "mode": SCOPE_MODE_INCLUDE, "values": wallets})
        if wallets and not _has_scope_item(items, "platform", SCOPE_MODE_INCLUDE):
            items.append(
                {"type": "platform", "mode": SCOPE_MODE_INCLUDE, "values": [platform]}
            )

    scope: dict[str, Any] = {"logic": str(scope_in.get("logic") or "and")}
    if items:
        scope["items"] = items
    return scope


def build_trigger_payload(form: dict[str, Any]) -> dict[str, Any]:
    source_type = str(form.get("sourceType") or form.get("source_type") or "news").strip().lower()
    if source_type not in SOURCE_TYPES:
        raise NewsLiquidTriggerError(f"Unsupported trigger type: {source_type}", status_code=400)

    name = str(form.get("name") or "").strip()
    if not name:
        raise NewsLiquidTriggerError("Trigger name is required.", status_code=400)

    groups = _normalize_groups(
        form.get("condition_groups") or form.get("groups"), source_type=source_type
    )
    if not groups:
        conditions_in = form.get("conditions") if isinstance(form.get("conditions"), dict) else {}
        groups = _normalize_groups(conditions_in.get("groups"), source_type=source_type)
    if not groups:
        groups = _default_groups(source_type, form)

    # Allow top-level twitter event_types to be merged into the first group.
    if source_type == "twitter":
        top_events = _split_csv(form.get("event_types") or form.get("eventTypes") or "")
        if top_events:
            evt_item = {"type": "event_type", "operator": "", "eventTypes": top_events}
            if groups:
                existing = groups[0].setdefault("items", [])
                if not any(i.get("type") == "event_type" for i in existing):
                    existing.insert(0, evt_item)
            else:
                groups = [{"id": "default", "logic": "and", "items": [evt_item]}]

    if not groups:
        raise NewsLiquidTriggerError("Add at least one trigger condition group.", status_code=400)

    scope = _build_scope(source_type, form)
    if source_type == "twitter":
        has_account = any(
            str(i.get("type") or "") == "tw_account"
            and str(i.get("mode") or SCOPE_MODE_INCLUDE) == SCOPE_MODE_INCLUDE
            and (i.get("values") or [])
            for i in (scope.get("items") or [])
        )
        if not has_account:
            raise NewsLiquidTriggerError(
                "Twitter tracker triggers require at least one monitor account.",
                status_code=400,
            )
    if source_type == "wallet":
        has_wallet = any(
            i.get("type") == "wallet"
            and str(i.get("mode") or SCOPE_MODE_INCLUDE) == SCOPE_MODE_INCLUDE
            and i.get("values")
            for i in (scope.get("items") or [])
        )
        has_platform = any(
            i.get("type") == "platform"
            and str(i.get("mode") or SCOPE_MODE_INCLUDE) == SCOPE_MODE_INCLUDE
            and i.get("values")
            for i in (scope.get("items") or [])
        )
        if not (has_wallet and has_platform):
            raise NewsLiquidTriggerError(
                "Wallet triggers require a wallet address and platform.",
                status_code=400,
            )

    try:
        interval = int(
            form.get("intervalSeconds")
            or form.get("interval_seconds")
            or (60 if source_type != "market" else 300)
        )
    except (TypeError, ValueError):
        interval = 300

    notify_in = form.get("notifyConfig") if isinstance(form.get("notifyConfig"), dict) else {}
    try:
        sound_id = int(
            notify_in.get("soundId")
            if notify_in.get("soundId") is not None
            else form.get("sound_id") or 0
        )
    except (TypeError, ValueError):
        sound_id = 0
    try:
        cooldown = int(
            notify_in.get("cooldownSeconds")
            if notify_in.get("cooldownSeconds") is not None
            else form.get("cooldown_seconds") or 0
        )
    except (TypeError, ValueError):
        cooldown = 0
    bg = str(notify_in.get("bgColor") or form.get("bg_color") or "#3b82f6").strip() or "#3b82f6"

    enabled = form.get("enabled")
    if enabled is None:
        enabled = True
    # Triggers are always private; visibility is not user-configurable.
    visibility = "private"

    return {
        "name": name,
        "nameEn": str(form.get("nameEn") or form.get("name_en") or name).strip(),
        "description": str(form.get("description") or "").strip(),
        "sourceType": source_type,
        "visibility": visibility,
        "enabled": bool(enabled),
        "scope": scope,
        "intervalSeconds": max(30, interval),
        "conditions": {"logic": "or", "groups": groups},
        "notifyConfig": {
            "soundId": sound_id,
            "cooldownSeconds": max(0, cooldown),
            "bgColor": bg,
        },
    }


def create_trigger(form: dict[str, Any]) -> dict[str, Any]:
    payload = build_trigger_payload(form)
    url = f"{newsliquid_api_base()}/news-platform/v2/strategies"
    try:
        resp = http_pool.post(url, headers=_headers(), json=payload, timeout=30.0)
    except httpx.HTTPError as exc:
        raise NewsLiquidTriggerError(f"Trigger service request failed: {exc}", status_code=502) from exc

    try:
        body = resp.json()
    except Exception:  # noqa: BLE001
        body = {}

    if resp.status_code >= 400 or not (isinstance(body, dict) and body.get("success")):
        err = ""
        if isinstance(body, dict):
            err = str(body.get("error") or body.get("message") or "")
        raise NewsLiquidTriggerError(
            err or f"Trigger create failed (HTTP {resp.status_code})",
            status_code=resp.status_code if resp.status_code >= 400 else 502,
        )

    data = body.get("data")
    if not isinstance(data, dict) or data.get("id") is None:
        raise NewsLiquidTriggerError("Trigger create returned no trigger id.", status_code=502)
    return data


def update_trigger(strategy_id: str, form: dict[str, Any]) -> dict[str, Any]:
    """Replace a NewsLiquid strategy in place.

    The product UI edits with ``POST /news-platform/v2/strategies/{id}``
    (the same body as create). PUT and PATCH are not registered on that path.
    """
    sid = str(strategy_id or "").strip()
    if not sid:
        raise NewsLiquidTriggerError("Trigger update requires a strategy id.", status_code=400)
    payload = build_trigger_payload(form)
    url = f"{newsliquid_api_base()}/news-platform/v2/strategies/{sid}"
    try:
        resp = http_pool.post(url, headers=_headers(), json=payload, timeout=30.0)
    except httpx.HTTPError as exc:
        raise NewsLiquidTriggerError(f"Trigger service request failed: {exc}", status_code=502) from exc

    try:
        body = resp.json()
    except Exception:  # noqa: BLE001
        body = {}

    if resp.status_code >= 400 or not (isinstance(body, dict) and body.get("success")):
        err = ""
        if isinstance(body, dict):
            err = str(body.get("error") or body.get("message") or "")
        raise NewsLiquidTriggerError(
            err or f"Trigger update failed (HTTP {resp.status_code})",
            status_code=resp.status_code if resp.status_code >= 400 else 502,
        )

    data = body.get("data")
    if not isinstance(data, dict) or data.get("id") is None:
        raise NewsLiquidTriggerError("Trigger update returned no trigger id.", status_code=502)
    return data


def set_trigger_enabled(strategy_id: str, enabled: bool) -> dict[str, Any]:
    """Flip NewsLiquid's Enable Strategy switch without rewriting the form.

    The product UI uses ``POST .../strategies/{id}/enable`` and ``.../disable``.
    Create/edit still send ``enabled`` in the full strategy body; pause/resume
    must use this path so matching (and billing) stop without a full replace.
    """
    sid = str(strategy_id or "").strip()
    if not sid:
        raise NewsLiquidTriggerError(
            "Trigger enable requires a strategy id.", status_code=400
        )
    action = "enable" if enabled else "disable"
    url = f"{newsliquid_api_base()}/news-platform/v2/strategies/{sid}/{action}"
    try:
        resp = http_pool.post(url, headers=_headers(), json={}, timeout=15.0)
    except httpx.HTTPError as exc:
        raise NewsLiquidTriggerError(
            f"Trigger {action} request failed: {exc}", status_code=502
        ) from exc

    try:
        body = resp.json()
    except Exception:  # noqa: BLE001
        body = {}

    if resp.status_code >= 400 or not (isinstance(body, dict) and body.get("success")):
        err = ""
        if isinstance(body, dict):
            err = str(body.get("error") or body.get("message") or "")
        raise NewsLiquidTriggerError(
            err or f"Trigger {action} failed (HTTP {resp.status_code})",
            status_code=resp.status_code if resp.status_code >= 400 else 502,
        )

    data = body.get("data")
    if not isinstance(data, dict) or data.get("id") is None:
        raise NewsLiquidTriggerError(
            f"Trigger {action} returned no trigger id.", status_code=502
        )
    return data


def delete_trigger(trigger_id: str) -> None:
    """Delete a remote trigger; a prior successful delete is idempotent."""
    url = f"{newsliquid_api_base()}/news-platform/v2/strategies/{trigger_id}"
    try:
        resp = http_pool.delete(url, headers=_headers(), timeout=15.0)
    except httpx.HTTPError as exc:
        raise NewsLiquidTriggerError(f"Trigger delete failed: {exc}", status_code=502) from exc
    # Treat not-found as already deleted so a failed local cleanup can be
    # retried without leaving a stale Conduence record forever.
    if resp.status_code >= 400 and resp.status_code != 404:
        raise NewsLiquidTriggerError(
            f"Trigger delete returned HTTP {resp.status_code}",
            status_code=resp.status_code,
        )


def trigger_form_schema() -> dict[str, Any]:
    return {
        "source_types": [
            {"value": "market", "label": "Market"},
            {"value": "news", "label": "News"},
            {"value": "twitter", "label": "Twitter"},
            {"value": "wallet", "label": "Wallet"},
        ],
        "news_sources": [{"value": s, "label": s} for s in NEWS_SOURCES],
        "major_coins": [{"value": c, "label": c} for c in MAJOR_COINS],
        "market_cex": [{"value": c, "label": c.upper()} for c in MARKET_CEX],
        "market_metrics": [{"value": m, "label": label} for m, label in _MARKET_METRICS],
        "wallet_platforms": [{"value": p, "label": label} for p, label in _WALLET_PLATFORMS],
        "twitter_event_types": [
            {"value": code, "label": label} for code, label in TWITTER_EVENT_TYPES
        ],
        "match_types": [
            {"value": "contains", "label": "Contains"},
            {"value": "exact", "label": "Exact"},
        ],
        "windows": [{"value": m * 60, "label": f"{m} min"} for m in range(1, 19)],
        "operators": [">=", ">", "<=", "<", "=="],
        "defaults": {
            "sourceType": "news",
            "visibility": "private",
            "enabled": True,
            "telegram_notify": True,
            "intervalSeconds": 60,
            "bg_color": "#3b82f6",
            "cooldown_seconds": 0,
            "sound_id": 0,
            "platform": "polymarket",
        },
        "notes": {
            "groups": "All conditions in a group must match; any group can trigger.",
            "twitter": "Twitter tracker requires at least one Watch Account (tw_account).",
            "wallet": "Wallet triggers require an address and a monitor platform.",
        },
    }
