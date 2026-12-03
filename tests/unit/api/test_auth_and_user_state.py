"""Supabase auth resolution and per-user runtime state."""
from __future__ import annotations

import time

import jwt as pyjwt
import pytest
from fastapi import HTTPException

from agents.access import AgentAccessStore, access_status, is_default_access_email, require_agent_access

import chat.user_state as user_state
from providers.supabase_auth import (
    AuthedUser,
    AuthError,
    auth_enabled,
    resolve_user_from_token,
    verify_supabase_token,
)

SECRET = "test-jwt-secret"


def test_only_the_two_named_accounts_bypass_agent_approval() -> None:
    assert is_default_access_email(" DEMO@conduence.xyz ") is True
    assert is_default_access_email("test@conduence.xyz") is True
    assert is_default_access_email("trader@example.com") is False
    demo = AuthedUser(user_id="demo-id", email="demo@conduence.xyz")
    assert require_agent_access(demo) is demo


def test_the_tool_library_schema_is_readable_without_signing_in() -> None:
    from fastapi.testclient import TestClient

    from api.server import app

    response = TestClient(app).get("/api/agents/schema")

    assert response.status_code == 200
    tools = (response.json().get("catalog") or {}).get("tools")
    assert tools, "the library page lists the public tool catalog before sign-in"


def test_the_agent_list_still_requires_sign_in() -> None:
    from fastapi.testclient import TestClient

    from api.server import app

    response = TestClient(app).get("/api/agents")

    assert response.status_code == 401


def test_an_unapproved_user_cannot_reach_agent_apis(monkeypatch) -> None:
    state = {"status": "pending"}

    class Store:
        def get(self, user_id):
            assert user_id == "user-1"
            return state

    monkeypatch.setattr("agents.access.get_agent_access_store", lambda: Store())
    user = AuthedUser(user_id="user-1", email="trader@example.com")
    assert access_status(user) == "pending"
    with pytest.raises(HTTPException) as exc:
        require_agent_access(user)
    assert exc.value.status_code == 403
    state["status"] = "rejected"
    with pytest.raises(HTTPException) as rejected:
        require_agent_access(user)
    assert rejected.value.status_code == 403
    state["status"] = "approved"
    assert require_agent_access(user) is user


@pytest.mark.parametrize("decision", ["approved", "rejected"])
def test_access_decisions_do_not_issue_an_extra_grant(monkeypatch, decision) -> None:
    from fastapi.testclient import TestClient

    import api.routers.agent_access as routes
    import billing.service as billing
    from api.server import app

    class Store:
        def decide(self, request_id, chosen):
            return {"request_id": request_id, "user_id": "user-1", "status": chosen,
                    "name": "Trader", "email": "trader@example.com"}

    calls: list[str] = []
    monkeypatch.setattr(routes, "verify_review_token", lambda _token, _secret: ("req-1", decision))
    monkeypatch.setattr(routes, "review_secret", lambda: "secret")
    monkeypatch.setattr(routes, "get_agent_access_store", lambda: Store())
    monkeypatch.setattr(routes, "resend_api_key", lambda: "")
    monkeypatch.setattr(billing, "grant_access_cp", lambda user_id: calls.append(user_id) or object())

    response = TestClient(app).post(
        "/api/agent-access/decision",
        content="token=signed",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )

    assert response.status_code == 200
    assert calls == []
    assert "grant failed" not in response.text


def test_approval_does_not_attempt_the_old_access_grant(monkeypatch) -> None:
    from fastapi.testclient import TestClient

    import api.routers.agent_access as routes
    import billing.service as billing
    from api.server import app

    class Store:
        def decide(self, request_id, chosen):
            return {"request_id": request_id, "user_id": "user-1", "status": chosen,
                    "name": "Trader", "email": "trader@example.com"}

    monkeypatch.setattr(routes, "verify_review_token", lambda _token, _secret: ("req-1", "approved"))
    monkeypatch.setattr(routes, "review_secret", lambda: "secret")
    monkeypatch.setattr(routes, "get_agent_access_store", lambda: Store())
    monkeypatch.setattr(routes, "resend_api_key", lambda: "")
    monkeypatch.setattr(billing, "grant_access_cp", lambda _user_id: None)

    response = TestClient(app).post(
        "/api/agent-access/decision",
        content="token=signed",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )

    assert response.status_code == 200
    assert "Decision saved" in response.text
    assert "grant failed" not in response.text


def test_agent_approval_only_transitions_a_pending_request() -> None:
    import httpx

    seen = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=[{"request_id": "req-1", "status": "approved"}])

    store = AgentAccessStore("https://supabase.example", "service-key", transport=httpx.MockTransport(handle))
    row = store.decide("req-1", "approved")

    assert row == {"request_id": "req-1", "status": "approved"}
    assert len(seen) == 1
    assert seen[0].method == "PATCH"
    assert seen[0].url.params["status"] == "eq.pending"


def _token(sub: str = "11111111-2222-3333-4444-555555555555", **overrides) -> str:
    claims = {
        "sub": sub,
        "aud": "authenticated",
        "email": "trader@example.com",
        "exp": int(time.time()) + 3600,
        "user_metadata": {"full_name": "Ada Lovelace"},
    }
    claims.update(overrides)
    return pyjwt.encode(claims, SECRET, algorithm="HS256")


@pytest.fixture
def supabase_env(monkeypatch):
    monkeypatch.setenv("SUPABASE_JWT_SECRET", SECRET)
    monkeypatch.delenv("AUTH_DISABLED", raising=False)
    monkeypatch.delenv("SUPABASE_URL", raising=False)


def test_auth_disabled_without_config(monkeypatch) -> None:
    monkeypatch.delenv("SUPABASE_JWT_SECRET", raising=False)
    monkeypatch.delenv("SUPABASE_URL", raising=False)
    assert auth_enabled() is False
    with pytest.raises(AuthError):
        resolve_user_from_token(None)


def test_valid_hs256_token_resolves_user(supabase_env) -> None:
    user = verify_supabase_token(_token())
    assert user.user_id == "11111111-2222-3333-4444-555555555555", (
        "AuthedUser.user_id must be the raw auth uuid — v2 DB columns and "
        "FKs are uuid-typed; the sb- projection belongs to the Zep boundary "
        "(zep_user_id_for_sub)"
    )
    assert user.email == "trader@example.com"
    assert user.first_name == "Ada"
    assert user.last_name == "Lovelace"


def test_expired_token_rejected(supabase_env) -> None:
    with pytest.raises(AuthError):
        verify_supabase_token(_token(exp=int(time.time()) - 120))


def test_wrong_signature_rejected(supabase_env) -> None:
    bad = pyjwt.encode(
        {"sub": "x", "aud": "authenticated", "exp": int(time.time()) + 60},
        "some-other-secret",
        algorithm="HS256",
    )
    with pytest.raises(AuthError):
        verify_supabase_token(bad)


def test_sessions_are_isolated_per_user() -> None:
    user_state.drop_session("sb-user-a")
    user_state.drop_session("sb-user-b")
    a = user_state.get_session("sb-user-a")
    b = user_state.get_session("sb-user-b")
    a.conversation_history.append({"role": "user", "content": "hello from a"})
    a.pending_market_selection = {"original_message": "btc markets"}
    assert b.conversation_history == []
    assert b.pending_market_selection is None
    assert user_state.get_session("sb-user-a").conversation_history == [
        {"role": "user", "content": "hello from a"}
    ]


def test_background_refresh_does_not_target_auth_uuid(monkeypatch) -> None:
    """Regression: auth uuids are not Zep users — refreshing them 404s.

    The session graph cache must resolve active auth users to their library
    graph ``zep_user_id`` before calling Zep.
    """
    from graph import session_graph_cache as cache

    auth = "d5eb0726-580b-41d1-ae96-696f7e6a76f4"
    graph_id = "0caa68b4-0e9e-496e-a3c2-9fb39a71024a"
    zep_uid = f"sb-{auth}-orchestrator-graph-{graph_id}"

    class _Graph:
        zep_user_id = zep_uid
        description = "Funding beliefs"

    monkeypatch.setattr(user_state, "active_user_ids", lambda within_s=0: [auth])
    monkeypatch.setattr(
        "chat.selected_graph.get_active_graph_id", lambda user_id: graph_id
    )
    monkeypatch.setattr(
        "graph.store.get_user_graph", lambda user_id, gid: _Graph()
    )
    with cache._lock:
        cache._entries.clear()

    ids = cache._zep_user_ids_to_refresh(None)
    assert auth not in ids, "auth uuid must never be passed to Zep as a user id"
    assert ids == [zep_uid]


def test_background_refresh_skips_auth_user_without_library_graph(
    monkeypatch,
) -> None:
    """Active auth users with no selected memory graph contribute no refresh ids."""
    from graph import session_graph_cache as cache

    auth = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    monkeypatch.setattr(user_state, "active_user_ids", lambda within_s=0: [auth])
    monkeypatch.setattr(
        "chat.selected_graph.get_active_graph_id", lambda user_id: ""
    )
    with cache._lock:
        cache._entries.clear()

    assert cache._zep_user_ids_to_refresh(None) == []


def test_fetch_user_graph_404_returns_empty_snapshot() -> None:
    """A missing Zep user must not fail the turn — empty graph is fine."""
    from zep_cloud.core.api_error import ApiError

    from graph.graph_snapshot import fetch_user_graph

    class _Nodes:
        def get_by_user_id(self, **kwargs):
            raise ApiError(status_code=404, body={"message": "not found"})

    class _Edges:
        def get_by_user_id(self, **kwargs):
            raise AssertionError("edges must not be fetched after nodes 404")

    class _Graph:
        node = _Nodes()
        edge = _Edges()

    class _Zep:
        graph = _Graph()

    payload = fetch_user_graph(_Zep(), "missing-user")
    assert payload == {
        "has_graph": False,
        "node_count": 0,
        "edge_count": 0,
        "nodes": [],
        "edges": [],
    }
