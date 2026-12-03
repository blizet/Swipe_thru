"""Argument validation shared by the MCP server, the control plane and the worker.

Pure and import-light on purpose (standard library only): ``contracts`` is
installed in every image.

    validate_arguments(tool, arguments) -> (clean_arguments, error)

``error`` is ``None`` when the call may go ahead, otherwise one short, bounded,
actionable sentence for the agent (never Python exception text), and the caller
returns it as ``code="invalid_input"``.

The spec below is the single description of every agent tool's parameters: name,
type, range, enum, required and one-of rules. ``unified_mcp.manifest`` carries
the prose the model reads and ``vendors`` the functions that run; a drift test
(``tests/unit/contracts/test_tool_params.py``) holds the three to the same names.

What the validator does, in order:

1. Rejects every name that is not a visible parameter of the tool, hidden
   aliases the functions still accept (``HIDDEN_ALIASES``) included.
2. Coerces and checks each value: numeric strings become numbers, ints and
   floats are clamped to the documented range, enums are matched
   case-insensitively and normalised, ids and dates must have their format.
   ``None`` and empty values are dropped, so the tool's own default applies.
3. Checks required parameters, one-of groups and mode-specific rules.

A tool without a spec (the server-only ``cp_*`` tools, the memory tools) is
passed through unchanged.
"""
from __future__ import annotations

import math
import contextvars
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import date
from typing import Any

WINDOWS = ("1d", "7d", "30d", "all_time")
SMART_SORTS = (
    "smart_volume",
    "smart_wallet_count",
    "smart_realized_pnl",
    "smart_total_pnl",
    "avg_smart_roi",
)
SIGNALS = ("long", "short", "neutral")
CHAINS = ("ethereum", "optimism", "base", "gnosis")
TWITTER_USER_MODES = (
    "profile",
    "user_tweets",
    "kol_followers",
    "follower_events",
    "deleted_tweets",
    "search",
    "search_advanced",
)
TWITTER_TWEET_MODES = ("detail", "quotes", "retweeters")
TWITTER_PRODUCTS = ("Top", "Latest")

_FORMATS: dict[str, tuple[re.Pattern[str], str]] = {
    "condition_id": (
        re.compile(r"^0x[0-9a-fA-F]{64}$"),
        "must be the full market id, 0x followed by 64 hex characters, copied verbatim from an earlier result",
    ),
    "address": (
        re.compile(r"^0x[0-9a-fA-F]{40}$"),
        "must be a 0x address: 0x followed by 40 hex characters",
    ),
    "date": (re.compile(r"^\d{4}-\d{2}-\d{2}$"), "must be a date written YYYY-MM-DD"),
    "tweet_id": (
        re.compile(r"^\d{1,25}$"),
        "must be the numeric id of a post returned by an earlier tool",
    ),
}
#: Id formats a caller may leave to something else to check. The worker grounds
#: every id against what an earlier tool returned, which is stricter than a
#: pattern, so it validates the rest of a call without them.
_ID_FORMATS = frozenset({"condition_id", "address", "tweet_id"})
_check_ids: contextvars.ContextVar[bool] = contextvars.ContextVar("tool_params_check_ids", default=True)
_TRUTHY = {"true", "1", "yes", "y", "on"}
_FALSY = {"false", "0", "no", "n", "off"}
_LIST_SPLIT = re.compile(r"[,\s]+")


@dataclass(frozen=True)
class Param:
    """One parameter. ``kind`` is str | int | float | bool | list[str] | dict | enum."""

    kind: str
    required: bool = False
    default: Any = None
    lo: float | None = None
    hi: float | None = None
    values: tuple[str, ...] = ()
    fmt: str = ""  # a key of _FORMATS
    min_len: int = 0
    split: bool = False  # list[str]: a string is split on commas and whitespace
    max_items: int | None = None
    lstrip: str = ""  # leading characters removed from a str ("@" for handles)
    engines: bool = False  # dict: {engine: [codes]} or "engine:code,code;engine:"


@dataclass(frozen=True)
class ToolSpec:
    params: dict[str, Param]
    # Each group needs at least one member present after cleaning.
    one_of: tuple[tuple[str, ...], ...] = ()
    # Mode-specific rules. May adjust ``clean``; returns an error sentence or None.
    finish: Callable[[dict[str, Any]], str | None] | None = None
    # Parameters shown to the agent, in catalog order, are the keys of ``params``.
    hidden: frozenset[str] = field(default_factory=frozenset)


def _s(**kw: Any) -> Param:
    return Param("str", **kw)


def _i(**kw: Any) -> Param:
    return Param("int", **kw)


def _f(**kw: Any) -> Param:
    return Param("float", **kw)


def _b(**kw: Any) -> Param:
    return Param("bool", **kw)


def _l(**kw: Any) -> Param:
    return Param("list[str]", **kw)


def _e(values: tuple[str, ...], **kw: Any) -> Param:
    return Param("enum", values=values, **kw)


_ADVANCED_ONLY = (
    "to_user",
    "mention_user",
    "exclude_replies",
    "exclude_retweets",
    "min_retweets",
    "min_replies",
    "since_date",
    "until_date",
    "lang",
)
_USERNAME_MODES = ("profile", "kol_followers", "follower_events", "deleted_tweets")


def _twitter_user_rules(clean: dict[str, Any]) -> str | None:
    mode = clean.get("mode", "profile")
    username = clean.get("username")
    if mode in _USERNAME_MODES and not username:
        return f"get_twitter_user mode={mode} requires 'username'"
    if mode == "user_tweets" and not (username or clean.get("from_user")):
        return "get_twitter_user mode=user_tweets requires 'username'"
    if mode == "search":
        if not any(clean.get(k) for k in ("keywords", "hashtag", "from_user", "username")):
            return "get_twitter_user mode=search needs one of: keywords, hashtag, from_user"
        if "limit" in clean:
            clean["limit"] = min(clean["limit"], 50)
    if mode == "search_advanced" and not any(
        clean.get(k) for k in ("keywords", "hashtag", "from_user", "username", "to_user", "mention_user")
    ):
        return (
            "get_twitter_user mode=search_advanced needs one of: keywords, hashtag, "
            "from_user, to_user, mention_user"
        )
    if mode != "search_advanced":
        for name in _ADVANCED_ONLY:
            clean.pop(name, None)
    return None


TOOL_SPECS: dict[str, ToolSpec] = {
    "find_markets": ToolSpec(
        {
            "query": _s(required=True, min_len=3),
            "limit": _i(default=25, lo=1, hi=50),
        },
        hidden=frozenset({"tags", "sort"}),
    ),
    "get_market_snapshot": ToolSpec(
        {
            "condition_id": _s(fmt="condition_id"),
            "slug": _s(),
            "title": _s(),
        },
        one_of=(("condition_id", "slug", "title"),),
    ),
    "get_market_snapshots": ToolSpec(
        {"condition_ids": _l(required=True, fmt="condition_id", split=True)},
    ),
    "get_smart_money_context": ToolSpec(
        {
            "condition_id": _s(required=True, fmt="condition_id"),
            "window": _e(WINDOWS, default="all_time"),
        },
    ),
    "scan_smart_activity": ToolSpec(
        {
            "window": _e(WINDOWS, default="7d"),
            "min_realized_pnl": _f(default=10000, lo=5000),
            "sort_by": _e(SMART_SORTS, default="smart_volume"),
            "limit": _i(default=25, lo=1, hi=50),
        },
    ),
    "get_event_bundle": ToolSpec(
        {
            "query": _s(min_len=3),
            "event_slug": _s(),
            "tag": _s(),
            "limit": _i(default=3, lo=1, hi=20),
            "markets_per_event": _i(default=8, lo=1, hi=50),
        },
        one_of=(("query", "event_slug", "tag"),),
    ),
    "get_wallet_overview": ToolSpec(
        {
            "address": _s(required=True, fmt="address"),
            "include_cluster": _b(default=False),
        },
    ),
    "list_news_types": ToolSpec({}),
    "search_news_advanced": ToolSpec(
        {
            "query": _s(),
            "coins": _l(split=True, max_items=8),
            "engine_types": Param("dict", engines=True),
            "has_coin": _b(default=False),
            "min_score": _i(default=0, lo=0, hi=100),
            "limit": _i(default=10, lo=1, hi=20),
        },
        hidden=frozenset({"keyword"}),
    ),
    "get_news_by_signal": ToolSpec(
        {
            "signal": _e(SIGNALS, required=True),
            "limit": _i(default=10, lo=1, hi=20),
        },
    ),
    "search_companies": ToolSpec(
        {
            "keyword": _s(required=True),
            "limit": _i(default=20, lo=1, hi=100),
            "auto_collect": _b(default=True),
        },
    ),
    "get_company_info": ToolSpec(
        {
            "company": _s(required=True),
            "auto_collect": _b(default=True),
            "filing_limit": _i(default=30, lo=1, hi=1000),
            "fact_limit": _i(default=0, lo=0, hi=20000),
            "include_all_filings": _b(default=False),
        },
    ),
    "get_company_report_text": ToolSpec(
        {
            "company": _s(required=True),
            "report_name": _s(required=True),
            "form_type": _s(),
            "accession": _s(),
            "section_key": _s(),
            "text_search": _s(),
            "max_section_chars": _i(default=20000, lo=1, hi=100000),
            "section_limit": _i(default=50, lo=1, hi=1000),
            "auto_collect": _b(default=True),
        },
        hidden=frozenset({"filing_search_limit"}),
    ),
    "get_crypto_holdings": ToolSpec(
        {
            "address": _s(fmt="address"),
            "institution": _s(),
            "chain": _e(CHAINS),
            "token_symbol": _s(),
            "token_address": _s(fmt="address"),
            "as_of": _s(fmt="date"),
            "auto_collect": _b(default=True),
            "force_collect": _b(default=False),
            "limit": _i(default=25, lo=1, hi=1000),
        },
        one_of=(("address", "institution"),),
        hidden=frozenset({"collect_max_rows"}),
    ),
    "get_crypto_holding_changes": ToolSpec(
        {
            "address": _s(fmt="address"),
            "institution": _s(),
            "chain": _e(CHAINS),
            "token_symbol": _s(),
            "token_address": _s(fmt="address"),
            "change_types": _l(split=True),
            "start_date": _s(fmt="date"),
            "end_date": _s(fmt="date"),
            "include_unchanged": _b(default=False),
            "auto_collect": _b(default=False),
            "force_collect": _b(default=False),
            "limit": _i(default=25, lo=1, hi=1000),
        },
        one_of=(("address", "institution"),),
        hidden=frozenset({"collect_max_rows"}),
    ),
    "get_twitter_user": ToolSpec(
        {
            "mode": _e(TWITTER_USER_MODES, default="profile"),
            "username": _s(lstrip="@"),
            "keywords": _s(),
            "is_follow": _b(default=True),
            "from_user": _s(lstrip="@"),
            "to_user": _s(lstrip="@"),
            "mention_user": _s(lstrip="@"),
            "hashtag": _s(lstrip="#"),
            "min_likes": _i(default=0, lo=0),
            "exclude_replies": _b(default=False),
            "exclude_retweets": _b(default=False),
            "min_retweets": _i(default=0, lo=0),
            "min_replies": _i(default=0, lo=0),
            "since_date": _s(fmt="date"),
            "until_date": _s(fmt="date"),
            "lang": _s(),
            "product": _e(TWITTER_PRODUCTS, default="Top"),
            "limit": _i(default=20, lo=1, hi=100),
        },
        finish=_twitter_user_rules,
    ),
    "get_twitter_tweet_by_id": ToolSpec(
        {
            "mode": _e(TWITTER_TWEET_MODES, default="detail"),
            "tweet_id": _s(required=True, fmt="tweet_id"),
            "limit": _i(default=20, lo=1, hi=100),
            "cursor": _s(),
        },
        hidden=frozenset({"tw_id"}),
    ),
    "twitter_websearch": ToolSpec(
        {
            "query": _s(required=True),
            "limit": _i(default=10, lo=1, hi=100),
        },
        hidden=frozenset({"q", "keywords"}),
    ),
    "websearch": ToolSpec(
        {
            "queries": _l(max_items=5),
            "query": _s(),
            "limit": _i(default=5, lo=1, hi=20),
        },
        one_of=(("queries", "query"),),
        hidden=frozenset({"q", "keywords"}),
    ),
}

#: Names the tool functions still accept but the catalog never shows. They are
#: rejected like any unknown name; the drift test pins this table to the
#: function signatures.
HIDDEN_ALIASES: dict[str, frozenset[str]] = {
    name: spec.hidden for name, spec in TOOL_SPECS.items() if spec.hidden
}


def tool_parameter_names(tool: str) -> tuple[str, ...] | None:
    """The visible parameter names of a tool, in catalog order (None: no spec)."""
    spec = TOOL_SPECS.get(str(tool or "").strip())
    return tuple(spec.params) if spec else None


class _Invalid(Exception):
    """Internal: carries the bounded sentence returned to the caller."""


def _label(name: object) -> str:
    return " ".join(str(name).split())[:40]


def _scalar_text(name: str, value: Any, what: str) -> str:
    if isinstance(value, bool):
        raise _Invalid(f"{name} must be {what}")
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float) and math.isfinite(value) and value.is_integer():
        return str(int(value))
    raise _Invalid(f"{name} must be {what}")


def _whole(name: str, value: Any) -> int:
    message = f"{name} must be a whole number"
    if isinstance(value, bool):
        raise _Invalid(message)
    if isinstance(value, int):
        return value
    number: float
    if isinstance(value, float):
        number = value
    elif isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            try:
                number = float(value.strip())
            except ValueError:
                raise _Invalid(message) from None
    else:
        raise _Invalid(message)
    if not math.isfinite(number) or not number.is_integer():
        raise _Invalid(message)
    return int(number)


def _number(name: str, value: Any) -> float:
    message = f"{name} must be a number"
    if isinstance(value, bool):
        raise _Invalid(message)
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str):
        try:
            number = float(value.strip())
        except ValueError:
            raise _Invalid(message) from None
    else:
        raise _Invalid(message)
    if not math.isfinite(number):
        raise _Invalid(message)
    return number


def _clamp(value: float, param: Param) -> float:
    if param.lo is not None and value < param.lo:
        return param.lo
    if param.hi is not None and value > param.hi:
        return param.hi
    return value


def _boolean(name: str, value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        text = value.strip().lower()
        if text in _TRUTHY:
            return True
        if text in _FALSY:
            return False
    raise _Invalid(f"{name} must be true or false")


def _format_applies(fmt: str) -> bool:
    return _check_ids.get() or fmt not in _ID_FORMATS


def _text(name: str, value: Any, param: Param) -> str:
    text = _scalar_text(name, value, "a string")
    if param.lstrip:
        text = text.lstrip(param.lstrip).strip()
    if text and param.fmt and _format_applies(param.fmt):
        pattern, rule = _FORMATS[param.fmt]
        if not pattern.match(text):
            raise _Invalid(f"{name} {rule}")
        if param.fmt == "date":
            try:
                date.fromisoformat(text)
            except ValueError:
                raise _Invalid(f"{name} {rule}") from None
    if text and len(text) < param.min_len:
        raise _Invalid(f"{name} must be at least {param.min_len} characters")
    return text


def _enum(name: str, value: Any, param: Param) -> str:
    text = _scalar_text(name, value, "text")
    key = re.sub(r"[\s-]+", "_", text.lower())
    for allowed in param.values:
        if key == allowed.lower():
            return allowed
    raise _Invalid(f"{name} must be one of {', '.join(param.values)}")


def _string_list(name: str, value: Any, param: Param) -> list[str]:
    message = f"{name} must be a list of strings"
    if isinstance(value, str):
        raw: list[Any] = _LIST_SPLIT.split(value.strip()) if param.split else [value]
    elif isinstance(value, (list, tuple, set, frozenset)):
        raw = list(value)
    else:
        raise _Invalid(message)
    items: list[str] = []
    for item in raw:
        if isinstance(item, (list, tuple, set, dict)) or item is None:
            raise _Invalid(message)
        text = _scalar_text(name, item, "a list of strings")
        if not text:
            continue
        if param.fmt and _format_applies(param.fmt):
            pattern, rule = _FORMATS[param.fmt]
            if not pattern.match(text):
                raise _Invalid(f"{name} entries {rule}")
        if text not in items:
            items.append(text)
    if param.max_items is not None:
        items = items[: param.max_items]
    return items


def _codes(name: str, value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        raw: list[Any] = value.split(",")
    elif isinstance(value, (list, tuple, set)):
        raw = list(value)
    else:
        raise _Invalid(f"{name} source codes must be strings")
    codes: list[str] = []
    for item in raw:
        code = _scalar_text(name, item, "a string").strip()
        if code and code not in codes:
            codes.append(code)
    return codes


def _engine_types(name: str, value: Any) -> dict[str, list[str]]:
    """Engine names are lowercased; source codes keep the caller's case."""
    hint = f"{name} must be a dict {{engine: [codes]}} or a string like 'listing:upbit,bithumb;market:funding_rate'"
    pairs: list[tuple[Any, Any]] = []
    if isinstance(value, Mapping):
        pairs = list(value.items())
    elif isinstance(value, str):
        for part in value.split(";"):
            if not part.strip():
                continue
            engine, _, sources = part.partition(":")
            pairs.append((engine, sources))
    else:
        raise _Invalid(hint)
    clean: dict[str, list[str]] = {}
    for engine, sources in pairs:
        if not isinstance(engine, str):
            raise _Invalid(hint)
        engine_name = engine.strip().lower()
        if not engine_name:
            continue
        clean[engine_name] = _codes(name, sources)
    return clean


def _empty(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    return isinstance(value, (list, tuple, set, frozenset, dict)) and not value


def _coerce(name: str, value: Any, param: Param) -> Any:
    kind = param.kind
    if kind == "str":
        return _text(name, value, param)
    if kind == "int":
        return int(_clamp(_whole(name, value), param))
    if kind == "float":
        return _clamp(_number(name, value), param)
    if kind == "bool":
        return _boolean(name, value)
    if kind == "enum":
        return _enum(name, value, param)
    if kind == "list[str]":
        return _string_list(name, value, param)
    if kind == "dict":
        return _engine_types(name, value)
    raise _Invalid(f"{name} has an unsupported type")


def validate_arguments(
    tool: str, arguments: Mapping[str, Any] | None, *, check_ids: bool = True
) -> tuple[dict[str, Any], str | None]:
    """Coerce and check one call's arguments.

    Returns ``(clean_arguments, None)`` to go ahead, or ``(arguments, error)``
    with one bounded sentence the caller returns as ``code="invalid_input"``.
    Tools without a spec pass through unchanged. ``check_ids=False`` skips the
    id patterns (condition id, address, tweet id) for a caller that checks ids
    another way.
    """
    token = _check_ids.set(check_ids)
    try:
        return _validate(tool, arguments)
    finally:
        _check_ids.reset(token)


def _validate(tool: str, arguments: Mapping[str, Any] | None) -> tuple[dict[str, Any], str | None]:
    name = str(tool or "").strip()
    received = dict(arguments) if isinstance(arguments, Mapping) else {}
    spec = TOOL_SPECS.get(name)
    if spec is None:
        return received, None
    for key in received:
        if key not in spec.params:
            valid = ", ".join(spec.params) or "(none)"
            return received, f"unknown parameter '{_label(key)}' for {name}; valid: {valid}"
    clean: dict[str, Any] = {}
    try:
        for key, param in spec.params.items():
            if key not in received or _empty(received[key]):
                continue
            value = _coerce(key, received[key], param)
            if not _empty(value):
                clean[key] = value
    except _Invalid as exc:
        return received, str(exc)
    for key, param in spec.params.items():
        if param.required and key not in clean:
            return received, f"missing required parameter '{key}' for {name}"
    for group in spec.one_of:
        if not any(key in clean for key in group):
            return received, f"{name} needs one of: {', '.join(group)}"
    if spec.finish is not None:
        problem = spec.finish(clean)
        if problem:
            return received, problem
    return clean, None
