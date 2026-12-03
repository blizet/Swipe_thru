"""The API compresses JSON, and never buffers a server-sent-event stream.

Compression is configured once on ``api.deps.app``. The behavior is checked on a
throwaway app built from that exact middleware entry, so this pins our settings
without booting the real app or touching a route body.
"""
from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.testclient import TestClient

from api.deps import app as real_app


def _gzip_entry():
    entries = [m for m in real_app.user_middleware if m.cls is GZipMiddleware]
    assert len(entries) == 1, "the API app must install GZipMiddleware exactly once"
    return entries[0]


@pytest.fixture
def client() -> TestClient:
    entry = _gzip_entry()
    app = FastAPI()
    app.add_middleware(GZipMiddleware, **entry.kwargs)

    @app.get("/big")
    def big():
        return JSONResponse({"rows": [{"market": "Will X happen?", "price": 0.5}] * 400})

    @app.get("/small")
    def small():
        return JSONResponse({"ok": True})

    @app.get("/stream")
    def stream():
        def chunks():
            for _ in range(200):
                yield b"data: " + b"x" * 40 + b"\n\n"

        return StreamingResponse(chunks(), media_type="text/event-stream")

    return TestClient(app)


def test_the_real_app_compresses_only_payloads_worth_compressing() -> None:
    kwargs = _gzip_entry().kwargs
    assert kwargs["minimum_size"] >= 500  # tiny bodies cost more CPU than they save
    assert kwargs["compresslevel"] <= 6  # not the CPU-heavy default of 9


def test_a_large_json_response_is_gzipped(client: TestClient) -> None:
    response = client.get("/big", headers={"Accept-Encoding": "gzip"})

    assert response.headers["content-encoding"] == "gzip"
    assert len(response.json()["rows"]) == 400  # the client still reads it back


def test_a_client_that_does_not_ask_for_gzip_gets_plain_json(client: TestClient) -> None:
    response = client.get("/big", headers={"Accept-Encoding": "identity"})

    assert "content-encoding" not in response.headers


def test_a_small_response_is_left_alone(client: TestClient) -> None:
    response = client.get("/small", headers={"Accept-Encoding": "gzip"})

    assert "content-encoding" not in response.headers


def test_an_event_stream_is_never_compressed(client: TestClient) -> None:
    """Compression buffers; a buffered SSE stream delivers nothing until it ends."""
    response = client.get("/stream", headers={"Accept-Encoding": "gzip"})

    assert "content-encoding" not in response.headers
    assert response.headers["content-type"].startswith("text/event-stream")
