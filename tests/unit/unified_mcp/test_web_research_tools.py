"""Hermetic coverage for Exa Auto websearch normalization and request bounds."""
from __future__ import annotations

import asyncio

from vendors import exa as wrt


def _run(coro):
    return asyncio.run(coro)


class _FakeResponse:
    def __init__(self, results):
        self.results = results


class _FakeExa:
    def __init__(self, responses=None, error=None, capture=None):
        self._responses = list(responses or [])
        self._error = error
        self.capture = capture if capture is not None else {}
        self.calls: list[dict] = []

    def search(self, query, **kwargs):
        call = {"query": query, **kwargs}
        self.calls.append(call)
        self.capture.clear()
        self.capture.update(call)
        self.capture["calls"] = self.calls
        if self._error is not None:
            raise self._error
        if self._responses:
            return self._responses.pop(0)
        return _FakeResponse([])


def test_search_request_is_auto_with_highlights() -> None:
    """Every Exa call must be Auto search with highlights, not synthesis."""
    kwargs = wrt.search_request_kwargs(limit=3)
    assert kwargs == {
        "type": "auto",
        "num_results": 3,
        "contents": {"highlights": True},
    }


def test_exa_timeout_defaults_to_ten_seconds(monkeypatch) -> None:
    monkeypatch.delenv("EXA_HTTP_TIMEOUT_S", raising=False)
    assert wrt.exa_http_timeout_s() == 10.0
    assert wrt.search_request_kwargs(limit=99)["num_results"] == 20
    assert wrt.search_request_kwargs(limit=0)["num_results"] == 1
    assert wrt.search_request_kwargs(limit="nope")["num_results"] == 5


def test_canonical_url_strips_www_and_utm() -> None:
    assert (
        wrt._canonical_url("HTTPS://www.Example.com/Path/?utm_source=x&id=1#frag")
        == "https://example.com/Path?id=1"
    )
    assert wrt._canonical_url("not-a-url") == ""
    assert wrt._canonical_url("ftp://example.com/file") == ""


def test_normalize_dedupes_canonical_urls_and_keeps_highlights() -> None:
    package = wrt.normalize_search_package(
        query="brent",
        results=[
            {
                "title": "OPEC",
                "url": "https://www.opec.org/press/?utm_medium=email",
                "content": "quoted excerpt",
                "published_date": "2026-07-01",
            },
            {
                "title": "Duplicate",
                "url": "https://opec.org/press",
                "content": "later",
            },
            {"title": "bad", "url": "notaurl", "content": "nope"},
            None,
        ],
        limit=5,
    )
    assert [row["url"] for row in package["items"]] == ["https://opec.org/press"]
    assert package["items"][0]["title"] == "OPEC"
    assert package["items"][0]["content"] == "quoted excerpt"
    assert package["items"][0]["source"] == "opec.org"
    assert package["items"][0]["published_date"] == "2026-07-01"
    assert package["summary"] == ""
    assert package["findings"] == []
    assert package["conflicts"] == []
    assert package["open_questions"] == []
    assert "queries" not in package


def test_normalize_skips_empty_sources() -> None:
    package = wrt.normalize_search_package(
        query="brent",
        results=[],
        limit=5,
    )
    assert package["items"] == []
    assert package["query"] == "brent"


def test_websearch_requires_query_and_key(monkeypatch) -> None:
    monkeypatch.delenv("EXA_API_KEY", raising=False)
    missing = _run(wrt.websearch(query="OPEC"))
    assert missing["success"] is False
    assert "EXA_API_KEY" in missing["error"]
    monkeypatch.setenv("EXA_API_KEY", "exa-test")
    empty = _run(wrt.websearch(query=""))
    assert empty == {
        "tool": "websearch",
        "success": False,
        "status": "error",
        "data": None,
        "error": "query is required",
    }


def test_websearch_fails_without_usable_source(monkeypatch) -> None:
    monkeypatch.setenv("EXA_API_KEY", "exa-test")
    client = _FakeExa(responses=[_FakeResponse([{"url": "notaurl", "title": "x"}])])
    monkeypatch.setattr(wrt, "_shared_exa_client", lambda _key: client)
    result = _run(wrt.websearch(query="OPEC"))
    assert result["success"] is False
    assert result["error"] == wrt.EXA_NO_SOURCES


def test_websearch_keeps_highlights_from_exa_results(monkeypatch) -> None:
    monkeypatch.setenv("EXA_API_KEY", "exa-test")
    capture: dict = {}
    client = _FakeExa(
        responses=[
            _FakeResponse(
                [
                    {
                        "title": "OPEC",
                        "url": "https://www.opec.org/press/",
                        "highlights": ["Quota held.", "Supply steady."],
                        "publishedDate": "2026-07-01T00:00:00.000Z",
                        "score": 0.9,
                    }
                ]
            )
        ],
        capture=capture,
    )
    monkeypatch.setattr(wrt, "_shared_exa_client", lambda _key: client)
    result = _run(wrt.websearch(query="OPEC", limit=3))
    assert result["success"] is True
    assert capture["type"] == "auto"
    assert capture["num_results"] == 3
    assert capture["contents"] == {"highlights": True}
    item = result["data"]["items"][0]
    assert item["url"] == "https://opec.org/press"
    assert item["content"] == "Quota held. Supply steady."
    assert item["published_date"] == "2026-07-01T00:00:00.000Z"
    assert result["data"]["findings"] == []
    assert result["data"]["summary"] == ""


def test_websearch_sanitizes_provider_errors(monkeypatch) -> None:
    monkeypatch.setenv("EXA_API_KEY", "exa-test")
    client = _FakeExa(error=RuntimeError("boom https://api.exa.ai/search key=secret"))
    monkeypatch.setattr(wrt, "_shared_exa_client", lambda _key: client)
    result = _run(wrt.websearch(query="OPEC"))
    assert result["success"] is False
    assert result["data"] is None
    assert result["error"] == wrt.EXA_REQUEST_FAILED
    assert "secret" not in result["error"]
    assert "https://" not in result["error"]


def test_sanitize_error_does_not_echo_upstream_bodies() -> None:
    """The MCP envelope may name a class of failure, never the provider body."""
    assert wrt._sanitize_error(RuntimeError("boom key=secret https://api.exa.ai")) == (
        wrt.EXA_REQUEST_FAILED
    )
    assert wrt._sanitize_error(TimeoutError("waited 12s")) == wrt.EXA_REQUEST_TIMED_OUT

    class _HttpError(RuntimeError):
        def __init__(self) -> None:
            super().__init__("401 Unauthorized token=exa_live_abc")
            self.response = type("R", (), {"status_code": 401})()

    assert wrt._sanitize_error(_HttpError()) == f"{wrt.EXA_REQUEST_FAILED} (HTTP 401)"


def test_clean_queries_dedupes_wording_and_accepts_a_bare_string() -> None:
    """A batch is deduped before it is billed, not after."""
    assert wrt.clean_queries(
        ["  Iran   Hormuz ", "iran hormuz", "", None, "Brent crude"]
    ) == ["Iran Hormuz", "Brent crude"]
    assert wrt.clean_queries("lone question") == ["lone question"]
    assert wrt.clean_queries(None) == []


def test_bounded_query_list_caps_fan_out() -> None:
    terms = [f"question {i}" for i in range(8)]
    assert wrt.bounded_query_list(terms) == terms[:5]


def test_websearch_searches_a_queries_list_once_each(monkeypatch) -> None:
    """Several questions are one Exa call each, then merged."""
    monkeypatch.setenv("EXA_API_KEY", "exa-test")
    client = _FakeExa(
        responses=[
            _FakeResponse(
                [{"title": "OPEC", "url": "https://opec.org/press", "highlights": ["quota"]}]
            ),
            _FakeResponse(
                [{"title": "Brent", "url": "https://example.com/brent", "highlights": ["range"]}]
            ),
        ]
    )
    monkeypatch.setattr(wrt, "_shared_exa_client", lambda _key: client)
    result = _run(wrt.websearch(queries=["OPEC quota", "opec quota", "Brent range"]))
    assert result["success"] is True
    assert [call["query"] for call in client.calls] == ["OPEC quota", "Brent range"]
    assert result["data"]["queries"] == ["OPEC quota", "Brent range"]
    assert [row["url"] for row in result["data"]["items"]] == [
        "https://opec.org/press",
        "https://example.com/brent",
    ]


def test_batched_package_dedupes_shared_urls_across_questions() -> None:
    package = wrt.normalize_search_package(
        queries=["Yemen strike", "Iceland referendum"],
        results=[
            {
                "title": "IDF",
                "url": "https://idf.il/a",
                "content": "text",
                "query": "Yemen strike",
            },
            {
                "title": "IDF again",
                "url": "https://www.idf.il/a/",
                "content": "later",
                "query": "Iceland referendum",
            },
        ],
        limit=5,
    )
    assert package["queries"] == ["Yemen strike", "Iceland referendum"]
    assert package["query"] == "Yemen strike"
    assert [row["url"] for row in package["items"]] == ["https://idf.il/a"]
    assert package["items"][0]["query"] == "Yemen strike"


def test_websearch_caps_query_fan_out(monkeypatch) -> None:
    monkeypatch.setenv("EXA_API_KEY", "exa-test")
    client = _FakeExa(
        responses=[
            _FakeResponse(
                [
                    {
                        "title": f"t{i}",
                        "url": f"https://example.com/{i}",
                        "highlights": ["x"],
                    }
                ]
            )
            for i in range(5)
        ]
    )
    monkeypatch.setattr(wrt, "_shared_exa_client", lambda _key: client)
    questions = [f"question {i}" for i in range(8)]
    result = _run(wrt.websearch(queries=questions, limit=5))
    assert result["success"] is True
    assert len(client.calls) == 5
    assert result["data"]["queries"] == questions[:5]


def test_batched_package_clamps_aggregate_items_at_twenty() -> None:
    """Fan-out is bounded in result count, not only in how many Exa calls fire."""
    assert wrt.aggregate_source_cap(20, 5) == 20
    assert wrt.aggregate_source_cap(5, 5) == 20
    results = [
        {"title": f"t{i}", "url": f"https://example.com/{i}", "content": "x"}
        for i in range(25)
    ]
    package = wrt.normalize_search_package(
        queries=["q1", "q2", "q3", "q4", "q5"],
        results=results,
        limit=8,
    )
    assert len(package["items"]) == 20
    assert [row["url"] for row in package["items"]] == [
        f"https://example.com/{i}" for i in range(20)
    ]
