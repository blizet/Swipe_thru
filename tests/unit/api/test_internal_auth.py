"""Service-to-service auth fails closed when no token is configured.

Covers the shared check, the nine control-plane routes that used to allow every
caller, and the worker and dispatcher guards.
"""
from __future__ import annotations

import importlib
import sys

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from contracts.security.service_auth import (
    OPT_OUT_ENV,
    AuthResult,
    check_bearer,
)

INTERNAL_ROUTES = [
    "/api/internal/reconcile-routes",
    "/api/internal/orchestrator-runs/check-batch",
    "/api/internal/orchestrator-runs/event-1",
    "/api/internal/trading/paper-intents",
    "/api/internal/trading/resolve-market",
    "/api/internal/trading/orders",
    "/api/internal/trading/orders/cancel",
    "/api/internal/trading/orders/get",
    "/api/internal/trading/redeem",
]


@pytest.fixture(autouse=True)
def _no_opt_out(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(OPT_OUT_ENV, raising=False)


# -- the shared check ----------------------------------------------------------


def test_an_unset_token_is_unconfigured() -> None:
    assert check_bearer("", "Bearer x") is AuthResult.UNCONFIGURED
    assert check_bearer(None) is AuthResult.UNCONFIGURED


def test_the_opt_out_allows_an_unset_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(OPT_OUT_ENV, "1")
    assert check_bearer("") is AuthResult.OK


def test_the_opt_out_does_not_loosen_a_configured_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(OPT_OUT_ENV, "1")
    assert check_bearer("tok", "Bearer nope") is AuthResult.DENIED


def test_either_header_may_carry_the_token() -> None:
    assert check_bearer("tok", None, "Bearer tok") is AuthResult.OK
    assert check_bearer("tok", "Bearer tok", None) is AuthResult.OK
    assert check_bearer("tok", "tok", "Bearer other") is AuthResult.DENIED


# -- control plane -------------------------------------------------------------


@pytest.fixture
def client() -> TestClient:
    from api.server import app

    return TestClient(app)


@pytest.mark.parametrize("path", INTERNAL_ROUTES)
def test_internal_routes_refuse_when_no_token_is_set(
    monkeypatch: pytest.MonkeyPatch, client: TestClient, path: str
) -> None:
    monkeypatch.delenv("CONDUENCE_WAKE_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("BL_API_KEY", raising=False)
    resp = client.post(path, json={})
    assert resp.status_code == 503


@pytest.mark.parametrize("path", INTERNAL_ROUTES)
def test_internal_routes_refuse_a_wrong_token(
    monkeypatch: pytest.MonkeyPatch, client: TestClient, path: str
) -> None:
    monkeypatch.setenv("CONDUENCE_WAKE_AUTH_TOKEN", "right")
    resp = client.post(path, json={}, headers={"Authorization": "Bearer wrong"})
    assert resp.status_code == 401


@pytest.mark.parametrize("path", INTERNAL_ROUTES)
def test_internal_routes_refuse_a_missing_header(
    monkeypatch: pytest.MonkeyPatch, client: TestClient, path: str
) -> None:
    monkeypatch.setenv("CONDUENCE_WAKE_AUTH_TOKEN", "right")
    assert client.post(path, json={}).status_code == 401


def test_the_opt_out_opens_the_control_plane_for_a_local_run(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    monkeypatch.delenv("CONDUENCE_WAKE_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("BL_API_KEY", raising=False)
    monkeypatch.setenv(OPT_OUT_ENV, "1")
    resp = client.post("/api/internal/orchestrator-runs/check-batch", json={"pairs": []})
    assert resp.status_code == 200


# -- worker --------------------------------------------------------------------


def test_the_worker_refuses_with_no_token(monkeypatch: pytest.MonkeyPatch) -> None:
    import worker

    monkeypatch.setattr(worker, "WAKE_AUTH_TOKEN", "")
    with pytest.raises(HTTPException) as err:
        worker._authorize("Bearer anything", None)
    assert err.value.status_code == 503


def test_the_worker_checks_both_headers(monkeypatch: pytest.MonkeyPatch) -> None:
    import worker

    monkeypatch.setattr(worker, "WAKE_AUTH_TOKEN", "tok")
    worker._authorize(None, "Bearer tok")
    worker._authorize("Bearer tok", None)
    with pytest.raises(HTTPException) as err:
        worker._authorize("Bearer nope", None)
    assert err.value.status_code == 401


def test_the_worker_opt_out(monkeypatch: pytest.MonkeyPatch) -> None:
    import worker

    monkeypatch.setattr(worker, "WAKE_AUTH_TOKEN", "")
    monkeypatch.setenv(OPT_OUT_ENV, "1")
    assert worker._authorize(None, None) is None


def test_a_service_with_no_token_says_so_at_startup(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every route of such a service answers 503, which from outside looks like
    the service being down; the startup log is where the cause is named."""
    from contracts.security.service_auth import startup_problem

    monkeypatch.delenv(OPT_OUT_ENV, raising=False)
    assert "no service token" in (startup_problem("worker (WAKE_AUTH_TOKEN)", "") or "")
    assert "WAKE_AUTH_TOKEN" in (startup_problem("worker (WAKE_AUTH_TOKEN)", "  ") or "")
    assert startup_problem("worker", "tok") is None
    monkeypatch.setenv(OPT_OUT_ENV, "1")
    assert startup_problem("worker", "") is None


# -- dispatcher ----------------------------------------------------------------


@pytest.fixture
def dispatcher_main(monkeypatch: pytest.MonkeyPatch):
    # Several Blaxel services expose a top-level ``main``; pick the dispatcher's.
    monkeypatch.syspath_prepend("services/event-dispatcher/src")
    monkeypatch.delitem(sys.modules, "main", raising=False)
    return importlib.import_module("main")


def test_the_dispatcher_refuses_with_no_token(
    monkeypatch: pytest.MonkeyPatch, dispatcher_main
) -> None:
    monkeypatch.setattr(dispatcher_main, "AUTH_TOKEN", "")
    with pytest.raises(HTTPException) as err:
        dispatcher_main._authorize("Bearer anything", None)
    assert err.value.status_code == 503


def test_the_dispatcher_checks_both_headers(
    monkeypatch: pytest.MonkeyPatch, dispatcher_main
) -> None:
    monkeypatch.setattr(dispatcher_main, "AUTH_TOKEN", "tok")
    dispatcher_main._authorize(None, "Bearer tok")
    with pytest.raises(HTTPException) as err:
        dispatcher_main._authorize("Bearer nope", "Bearer nope")
    assert err.value.status_code == 401


def test_the_control_plane_says_so_at_startup_when_it_has_no_token(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import api.deps as deps

    monkeypatch.delenv("CONDUENCE_WAKE_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("BL_API_KEY", raising=False)
    with caplog.at_level("ERROR"):
        deps._log_internal_auth_problem()
    assert any("503" in r.getMessage() for r in caplog.records)

    caplog.clear()
    monkeypatch.setenv("CONDUENCE_WAKE_AUTH_TOKEN", "tok")
    with caplog.at_level("ERROR"):
        deps._log_internal_auth_problem()
    assert caplog.records == []
