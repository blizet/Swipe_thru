"""Exa Auto web search for the ``websearch`` tool (Unified MCP and the control plane).

Raw retrieval: one Exa ``type="auto"`` call per question with
``contents={"highlights": True}``. The orchestrator reasons over the
returned excerpts; this module does not synthesize findings.

``queries`` is kept for planner compatibility. Exa has no batch-query
parameter, so each distinct question is one search. Shared URLs are
de-duplicated. Query fan-out and the aggregate item list are both
capped so a large model-issued batch cannot unbounded-request.
"""
from __future__ import annotations

import asyncio
import os
import re
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from vendors.envelope import err, ok
from vendors.transport import observed

EXA_API_KEY_ENV = "EXA_API_KEY"
EXA_API_KEY_MISSING = f"{EXA_API_KEY_ENV} is not configured on this service"
EXA_NO_SOURCES = "web search returned no usable sources"
EXA_REQUEST_FAILED = "web search request failed"
EXA_REQUEST_TIMED_OUT = "web search request timed out"
_MAX_RESULTS = 20
_DEFAULT_LIMIT = 5
_MAX_QUERIES = 5
_CLIP_EXCERPT = 400
_CLIP_TITLE = 160
_CLIP_DATE = 32

_exa_client: Any = None
_exa_client_key = ""


def _clamp_int(raw: Any, *, default: int, lo: int, hi: int) -> int:
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return default
    return max(lo, min(value, hi))


def exa_api_key() -> str:
    return os.getenv(EXA_API_KEY_ENV, "").strip()


def exa_http_timeout_s() -> float:
    try:
        value = float(os.getenv("EXA_HTTP_TIMEOUT_S") or 10.0)
    except ValueError:
        value = 10.0
    return max(0.5, value)


def _bounded_limit(limit: Any, default: int = _DEFAULT_LIMIT) -> int:
    return _clamp_int(limit, default=default, lo=1, hi=_MAX_RESULTS)


def clean_queries(raw: Any) -> list[str]:
    """Ordered, whitespace-normalised, case-insensitively de-duplicated terms.

    Accepts a list or a bare string so the planner cannot break the call by
    sending ``queries`` as one string.
    """
    if isinstance(raw, str):
        values: list[Any] = [raw]
    elif isinstance(raw, (list, tuple)):
        values = list(raw)
    else:
        return []
    terms: list[str] = []
    seen: set[str] = set()
    for value in values:
        text = re.sub(r"\s+", " ", str(value or "")).strip()
        if not text:
            continue
        key = text.lower()
        if key in seen:
            continue
        seen.add(key)
        terms.append(text)
    return terms


def bounded_query_list(raw: Any) -> list[str]:
    """Distinct questions that will actually be sent to Exa."""
    return clean_queries(raw)[:_MAX_QUERIES]


def aggregate_source_cap(limit: Any, n: int) -> int:
    per = _bounded_limit(limit)
    if n <= 1:
        return per
    return max(1, min(_MAX_RESULTS, per * n))


def _clip(text: Any, n: int) -> str:
    raw = re.sub(r"\s+", " ", str(text or "")).strip()
    return raw if len(raw) <= n else raw[: n - 1] + "…"


def _sanitize_error(exc: BaseException) -> str:
    """Map a provider failure to the MCP envelope without echoing the body.

    Status codes and timeout class are safe to surface. ``str(exc)`` is not:
    Exa errors can carry URLs, request ids, or key-shaped tokens.
    """
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
        return EXA_REQUEST_TIMED_OUT
    response = getattr(exc, "response", None)
    status = getattr(response, "status_code", None)
    if isinstance(status, int) and status > 0:
        return f"{EXA_REQUEST_FAILED} (HTTP {status})"
    return EXA_REQUEST_FAILED


def _source_from_url(url: str) -> str:
    if not url:
        return ""
    try:
        host = urlparse(url).netloc.lower()
    except Exception:
        return ""
    if host.startswith("www."):
        host = host[4:]
    return host


def _canonical_url(url: str) -> str:
    raw = str(url or "").strip()
    try:
        parsed = urlparse(raw)
    except Exception:
        return ""
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return ""
    host = parsed.netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    query_pairs = [
        (key, value)
        for key, value in parse_qsl(parsed.query, keep_blank_values=True)
        if not key.lower().startswith("utm_")
    ]
    path = parsed.path.rstrip("/") or "/"
    return urlunparse((parsed.scheme.lower(), host, path, "", urlencode(query_pairs), ""))


def _field(obj: Any, name: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def search_request_kwargs(*, limit: int) -> dict[str, Any]:
    """Literal Exa Search arguments besides the query itself."""
    return {
        "type": "auto",
        "num_results": _bounded_limit(limit),
        "contents": {"highlights": True},
    }


def _highlights_text(raw: Any) -> str:
    if isinstance(raw, str):
        values = [raw]
    elif isinstance(raw, (list, tuple)):
        values = list(raw)
    else:
        return ""
    parts = [_clip(item, _CLIP_EXCERPT) for item in values if str(item or "").strip()]
    return _clip(" ".join(parts), _CLIP_EXCERPT)


def rows_from_exa_response(response: Any, *, query: str = "") -> list[dict[str, Any]]:
    """Flatten one Exa Search response into source dicts."""
    found: list[dict[str, Any]] = []
    results = _field(response, "results")
    if not isinstance(results, list):
        return found
    for item in results:
        url = _canonical_url(str(_field(item, "url") or ""))
        if not url:
            continue
        published = str(
            _field(item, "published_date") or _field(item, "publishedDate") or ""
        ).strip()
        row: dict[str, Any] = {
            "title": str(_field(item, "title") or "").strip(),
            "url": url,
            "content": _highlights_text(_field(item, "highlights")),
            "score": _field(item, "score"),
        }
        if published:
            row["published_date"] = _clip(published, _CLIP_DATE)
        if query:
            row["query"] = query
        found.append(row)
    return found


def _source_item(url: str, row: dict[str, Any] | None = None) -> dict[str, Any]:
    title = ""
    content = ""
    score = None
    published = ""
    query = ""
    if isinstance(row, dict):
        title = str(row.get("title") or "")
        content = str(row.get("content") or "")
        score = row.get("score")
        published = str(row.get("published_date") or "").strip()
        query = str(row.get("query") or "").strip()
    item: dict[str, Any] = {
        "title": _clip(title or _source_from_url(url), _CLIP_TITLE),
        "url": url,
        "content": _clip(content, _CLIP_EXCERPT),
        "source": _source_from_url(url),
        "score": score,
    }
    if published:
        item["published_date"] = _clip(published, _CLIP_DATE)
    if query:
        item["query"] = _clip(query, _CLIP_TITLE)
    return item


def normalize_search_package(
    *,
    query: str = "",
    queries: Any = None,
    results: list[dict[str, Any]] | None = None,
    limit: int = _DEFAULT_LIMIT,
) -> dict[str, Any]:
    """Canonicalise URLs, de-duplicate, and clamp the aggregate item list."""
    terms = clean_queries(queries) or clean_queries(query)
    batched = len(terms) > 1
    cap = aggregate_source_cap(limit, len(terms))
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in results or []:
        if not isinstance(row, dict):
            continue
        url = _canonical_url(str(row.get("url") or ""))
        if not url or url in seen:
            continue
        seen.add(url)
        item = _source_item(url, row)
        if not batched:
            item.pop("query", None)
        items.append(item)
        if len(items) >= cap:
            break

    package: dict[str, Any] = {
        "query": terms[0] if terms else "",
        "summary": "",
        "findings": [],
        "conflicts": [],
        "open_questions": [],
        "items": items,
    }
    if batched:
        package["queries"] = terms
    return package


def _shared_exa_client(api_key: str):
    global _exa_client, _exa_client_key
    from exa_py import Exa

    if _exa_client is None or _exa_client_key != api_key:
        _exa_client = Exa(api_key=api_key)
        _exa_client_key = api_key
    return _exa_client


def _exa_search_sync(client: Any, query: str, *, limit: int) -> Any:
    return client.search(query, **search_request_kwargs(limit=limit))


async def _exa_search(client: Any, query: str, *, limit: int) -> Any:
    async def send(_request_id: str) -> Any:
        return await asyncio.wait_for(
            asyncio.to_thread(_exa_search_sync, client, query, limit=limit),
            timeout=exa_http_timeout_s(),
        )

    return await observed("exa", "search", send)


async def websearch(
    *,
    query: str = "",
    q: str = "",
    keywords: str = "",
    queries: Any = None,
    limit: int = 5,
) -> dict[str, Any]:
    """Independent web search via Exa Auto + highlights.

    ``queries`` runs one Exa search per distinct question, then merges sources.
    """
    tool = "websearch"
    terms = bounded_query_list(queries) or bounded_query_list(
        str(query or q or keywords or "")
    )
    if not terms:
        return err(tool, "query is required")

    api_key = exa_api_key()
    if not api_key:
        return err(tool, EXA_API_KEY_MISSING)

    bounded = _bounded_limit(limit)
    try:
        client = _shared_exa_client(api_key)
        gathered = await asyncio.gather(
            *[_exa_search(client, term, limit=bounded) for term in terms],
            return_exceptions=True,
        )
    except Exception as exc:
        return err(tool, _sanitize_error(exc), exc=exc)

    rows: list[dict[str, Any]] = []
    errors: list[BaseException] = []
    succeeded = 0
    for term, outcome in zip(terms, gathered):
        if isinstance(outcome, BaseException):
            errors.append(outcome)
            continue
        succeeded += 1
        rows.extend(rows_from_exa_response(outcome, query=term))

    if not rows:
        if succeeded == 0 and errors:
            return err(tool, _sanitize_error(errors[0]), exc=errors[0])
        return err(tool, EXA_NO_SOURCES)

    package = normalize_search_package(
        queries=terms,
        results=rows,
        limit=bounded,
    )
    if not package["items"]:
        return err(tool, EXA_NO_SOURCES)
    return ok(tool, package)
