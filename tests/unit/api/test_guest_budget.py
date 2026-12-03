"""A guest's CP: who a guest is, what a turn is charged, and when it is refused."""
from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

import api.routers.chat as chat_routes
import api.server as server
import core.llm as llm
from billing.rates import millicp_for_tokens
from billing.turn_usage import TurnMeter, metering, record_tool
from chat import guest_access, guest_budget
from chat.brainstorm import agent as brainstorm
from chat.brainstorm import provider_adapters, tool_policy

GUEST_STREAM = "/api/chat/brainstorm/guest/stream"
GUEST_BALANCE = "/api/chat/brainstorm/guest/budget"
MIGRATION = (
    Path(__file__).resolve().parents[3]
    / "supabase/migrations/20261124000001_guest_cp_budget.sql"
)


class FakeLedger:
    """The migration's rules, for one process: hold on every bucket, then settle."""

    def __init__(self) -> None:
        self.spent: dict[str, int] = {}
        self.holds: dict[str, tuple[list[dict], int]] = {}
        self.settled: list[tuple[int, dict]] = []
        self.down = False
        self.settle_failures = 0
        self.calls: list[str] = []

    def _held(self, key: str) -> int:
        return sum(m for buckets, m in self.holds.values() if key in {b["key"] for b in buckets})

    def _left(self, bucket: dict) -> int:
        return bucket["cap_millicp"] - self.spent.get(bucket["key"], 0) - self._held(bucket["key"])

    def remaining(self, buckets: list[dict]) -> int:
        """Spent CP only: a hold is not a balance."""
        return min(
            max(0, b["cap_millicp"] - self.spent.get(b["key"], 0))
            for b in buckets
            if b["name"] != "everyone"
        )

    def rpc(self, name: str, payload: dict):
        self.calls.append(name)
        if self.down:
            raise guest_budget.GuestBudgetUnavailable("down")
        if name == "guest_cp_remaining":
            return self.remaining(payload["p_buckets"])
        if name == "guest_cp_hold":
            buckets = payload["p_buckets"]
            want, floor = payload["p_want_millicp"], payload["p_min_millicp"]
            tightest = min(buckets, key=self._left)
            if self._left(tightest) < floor:
                unheld = tightest["cap_millicp"] - self.spent.get(tightest["key"], 0)
                own = next(b for b in buckets if b["name"] == "guest")
                busy = (
                    self._left(own) < floor
                    and self._held(own["key"]) > 0
                    and own["cap_millicp"] - self.spent.get(own["key"], 0) >= floor
                )
                return {
                    "granted_millicp": 0,
                    "refused": tightest["name"],
                    "busy": busy,
                    "transient": not busy and unheld >= floor,
                }
            granted = min(want, self._left(tightest))
            self.holds[payload["p_hold_id"]] = (buckets, granted)
            return {"granted_millicp": granted, "refused": None, "busy": False, "transient": False}
        if self.settle_failures:
            self.settle_failures -= 1
            raise guest_budget.GuestBudgetUnavailable("connection dropped")
        buckets, _ = self.holds.pop(payload["p_hold_id"])
        for bucket in buckets:
            key = bucket["key"]
            self.spent[key] = self.spent.get(key, 0) + payload["p_actual_millicp"]
        self.settled.append((payload["p_actual_millicp"], payload["p_usage"]))
        return {"remaining_millicp": self.remaining(buckets)}


@pytest.fixture
def ledger(monkeypatch) -> FakeLedger:
    fake = FakeLedger()
    monkeypatch.setattr(guest_budget, "_rpc", fake.rpc)
    monkeypatch.setattr("chat.guest_access._guest_turns", {})
    monkeypatch.setattr(guest_budget, "_RETRY_PAUSE_S", 0.0)
    monkeypatch.setattr(chat_routes, "_GUEST_SETTLE_GRACE_S", 0.0)
    for name in (
        "GUEST_PROXY_HOPS", "GUEST_EDGE_SECRET", "GUEST_CP_LIMIT", "GUEST_DAILY_CP_LIMIT",
        "GUEST_NETWORK_CP_LIMIT",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GUEST_SESSION_SECRET", "test-guest-secret")
    return fake


def _serve(monkeypatch, *, output_tokens: int = 900, on_stream=None) -> dict:
    """The guest route with its model calls replaced; a reply reports its usage."""
    seen: dict = {}

    async def fake_prepare(**kwargs):
        seen["web_offered"] = tool_policy.brainstorm_tool_enabled("web")
        return brainstorm.DiscussionTurnPrep(
            tool_context="<live_data>odds</live_data>", use_live_data=True
        )

    def fake_stream(**kwargs):
        seen["stream"] = kwargs
        observer = llm._call_observer.get()
        observer.call_opened()
        try:
            if on_stream is not None:
                on_stream()
            yield "model reply"
        finally:
            observer.call_closed({"input_tokens": 700, "output_tokens": output_tokens})

    monkeypatch.setattr(chat_routes, "config_status", SimpleNamespace(ready=True, missing_keys=()))
    monkeypatch.setattr(
        chat_routes,
        "_run_chat_input_guardrail",
        AsyncMock(return_value=SimpleNamespace(allowed=True)),
    )
    monkeypatch.setattr(chat_routes, "prepare_discussion_turn", fake_prepare)
    monkeypatch.setattr(chat_routes, "stream_discussion_reply", fake_stream)
    return seen


def _ask(client: TestClient, **headers):
    return client.post(GUEST_STREAM, json={"message": "Fed odds?"}, headers=headers)


def _events(response) -> list[dict]:
    return [
        json.loads(line[5:]) for line in response.text.splitlines() if line.startswith("data:")
    ]


# ---------------------------------------------------------------------------
# The route
# ---------------------------------------------------------------------------


def test_a_turn_is_charged_what_it_measured_and_reports_what_is_left(monkeypatch, ledger) -> None:
    _serve(monkeypatch, output_tokens=900)
    response = _ask(TestClient(server.app))
    assert response.status_code == 200, response.text
    # 700 input tokens = 100 millicp, 900 output = 900.
    assert [millicp for millicp, _ in ledger.settled] == [1_000]
    assert _events(response)[-1] == {
        "type": "guest_cp",
        "balance": {"remaining_cp": 4.0, "limit_cp": 5, "exhausted": False},
    }


def test_a_guest_is_refused_once_the_cp_is_spent(monkeypatch, ledger) -> None:
    _serve(monkeypatch, output_tokens=900)
    client = TestClient(server.app)
    assert [_ask(client).status_code for _ in range(5)] == [200, 200, 200, 200, 429]
    refused = _ask(client).json()
    assert refused["auth_required"] is True
    assert "5 free CP" in refused["error"]
    balance = client.get(GUEST_BALANCE).json()
    assert (balance["remaining_cp"], balance["exhausted"]) == (1.0, True)


def test_clearing_the_cookie_does_not_refill_the_allowance(monkeypatch, ledger) -> None:
    _serve(monkeypatch, output_tokens=2_000)
    client = TestClient(server.app)
    assert [_ask(client).status_code for _ in range(2)] == [200, 200]
    client.cookies.clear()
    assert _ask(client).status_code == 429


def _behind_the_edge(monkeypatch) -> dict[str, str]:
    """Headers the frontend adds, and the settings that make the API believe them."""
    monkeypatch.setenv("GUEST_PROXY_HOPS", "1")
    monkeypatch.setenv("GUEST_EDGE_SECRET", "edge")
    return {"X-Conduence-Edge": "edge"}


def test_the_cookie_still_counts_on_another_network(monkeypatch, ledger) -> None:
    _serve(monkeypatch, output_tokens=2_000)
    edge = _behind_the_edge(monkeypatch)
    client = TestClient(server.app)
    for address in ("203.0.113.1", "203.0.113.2"):
        assert _ask(client, **edge, **{"X-Forwarded-For": address}).status_code == 200
    assert _ask(client, **edge, **{"X-Forwarded-For": "203.0.113.3"}).status_code == 429


def test_a_changed_browser_string_does_not_escape_the_network_limit(monkeypatch, ledger) -> None:
    """Cookie dropped and User-Agent changed each time: only the network is left
    to recognise the visitor by."""
    _serve(monkeypatch, output_tokens=2_000)
    monkeypatch.setenv("GUEST_NETWORK_CP_LIMIT", "3")
    ok = _ask(TestClient(server.app), **{"User-Agent": "one"})
    assert ok.status_code == 200
    refused = _ask(TestClient(server.app), **{"User-Agent": "two"})
    assert refused.status_code == 429
    assert refused.json()["auth_required"] is True
    assert "your network" in refused.json()["error"]


def test_a_forged_forwarded_for_buys_nothing_without_the_frontends_secret(monkeypatch, ledger) -> None:
    """Anyone can write the header on a direct call to the API. Without the secret
    the address is unknown, so there is no device bucket and the one network
    bucket is shared by every such visitor: forging the header picks nothing."""
    seen: list[list[str]] = []
    real = ledger.rpc

    def spy(name, payload):
        if name == "guest_cp_hold":
            seen.append([b["name"] for b in payload["p_buckets"]])
        return real(name, payload)

    monkeypatch.setattr(guest_budget, "_rpc", spy)
    _serve(monkeypatch)
    monkeypatch.setenv("GUEST_PROXY_HOPS", "3")
    forged = {"X-Forwarded-For": "198.51.100.77, 203.0.113.9, 192.0.2.5"}
    _ask(TestClient(server.app), **forged)
    monkeypatch.setenv("GUEST_EDGE_SECRET", "edge")
    _ask(TestClient(server.app), **forged)  # a secret, but not sent
    _ask(TestClient(server.app), **forged, **{"X-Conduence-Edge": "edge"})  # sent
    assert seen == [
        ["guest", "network", "everyone"],
        ["guest", "network", "everyone"],
        ["guest", "device", "network", "everyone"],
    ]


def test_two_visitors_do_not_share_an_allowance(monkeypatch, ledger) -> None:
    _serve(monkeypatch, output_tokens=2_000)
    first, second = TestClient(server.app), TestClient(server.app)
    for _ in range(2):
        assert _ask(first, **{"User-Agent": "one"}).status_code == 200
    assert _ask(first, **{"User-Agent": "one"}).status_code == 429
    assert _ask(second, **{"User-Agent": "two"}).status_code == 200


def test_all_guests_together_stop_at_the_daily_total(monkeypatch, ledger) -> None:
    _serve(monkeypatch, output_tokens=2_000)
    monkeypatch.setenv("GUEST_DAILY_CP_LIMIT", "3")
    assert _ask(TestClient(server.app), **{"User-Agent": "one"}).status_code == 200
    refused = _ask(TestClient(server.app), **{"User-Agent": "two"})
    assert refused.status_code == 429
    assert "full for today" in refused.json()["error"]


def _visitor(cookie_id: str, **headers: str) -> guest_access.GuestIdentity:
    return guest_access.guest_identity(
        headers={"user-agent": "testclient", **headers},
        cookies={guest_access.GUEST_COOKIE: guest_access.sign_cookie(cookie_id)},
        peer_host="testclient",
    )


def test_a_turn_still_running_reads_as_busy_not_spent(monkeypatch, ledger) -> None:
    _serve(monkeypatch)
    mine = "a" * 32
    for _ in range(2):
        assert isinstance(guest_budget.hold(_visitor(mine)), guest_budget.GuestHold)
    cookie = f"{guest_access.GUEST_COOKIE}={guest_access.sign_cookie(mine)}"
    refused = _ask(TestClient(server.app), Cookie=cookie)
    assert refused.status_code == 409
    assert "auth_required" not in refused.json()


def test_another_visitors_running_turns_are_never_called_your_last_question(monkeypatch, ledger) -> None:
    """Two others behind one network hold all of it; a third who sent nothing is
    told the shared limit is busy, not that their own question is."""
    _serve(monkeypatch)
    monkeypatch.setenv("GUEST_NETWORK_CP_LIMIT", "5")
    for other in ("b" * 32, "c" * 32):
        assert isinstance(guest_budget.hold(_visitor(other)), guest_budget.GuestHold)
    refused = _ask(TestClient(server.app))
    assert refused.status_code == 429
    assert "auth_required" not in refused.json()
    assert "busy right now" in refused.json()["error"]


def test_no_database_means_no_guest_turn(monkeypatch, ledger) -> None:
    seen = _serve(monkeypatch)
    ledger.down = True
    client = TestClient(server.app)
    refused = _ask(client)
    assert (refused.status_code, refused.json()["auth_required"]) == (503, True)
    assert client.get(GUEST_BALANCE).status_code == 503
    assert seen == {}


def test_a_failed_turn_still_pays_for_the_tokens_it_used(monkeypatch, ledger) -> None:
    def explode() -> None:
        raise RuntimeError("dropped")

    _serve(monkeypatch, output_tokens=900, on_stream=explode)
    events = _events(_ask(TestClient(server.app)))
    assert [e["type"] for e in events if e["type"] in {"error", "guest_cp"}] == ["error", "guest_cp"]
    assert [millicp for millicp, _ in ledger.settled] == [1_000]


def test_guests_are_answered_without_web_search(monkeypatch, ledger) -> None:
    seen = _serve(monkeypatch)
    # Only the Exa search: X topic search is part of what guests are answered from.
    assert guest_budget.WITHHELD_TOOLS == {"websearch"}
    _ask(TestClient(server.app))
    assert seen["web_offered"] is False
    assert tool_policy.brainstorm_tool_enabled("web") is True


def test_a_hold_is_settled_when_the_reader_leaves_before_the_first_byte(monkeypatch, ledger) -> None:
    """Starlette runs the turn only when it first reads the body. A visitor who
    closes the tab before that left the hold open until it expired, charged in
    full: half the allowance, and 'busy' for fifteen minutes."""
    import json as jsonlib

    from starlette.requests import Request

    _serve(monkeypatch)
    monkeypatch.setattr(chat_routes, "_GUEST_START_GRACE_S", 0.05)
    payload = jsonlib.dumps({"message": "Fed odds?"}).encode()

    async def receive():
        return {"type": "http.request", "body": payload, "more_body": False}

    request = Request(
        {
            "type": "http", "method": "POST", "path": GUEST_STREAM, "query_string": b"",
            "headers": [(b"content-type", b"application/json")], "client": ("203.0.113.1", 1234),
            "scheme": "http", "server": ("test", 80),
        },
        receive,
    )

    async def run() -> None:
        response = await chat_routes.chat_brainstorm_guest_stream(request)
        assert response.status_code == 200  # built, never read
        assert len(ledger.holds) == 1
        for _ in range(100):
            if not ledger.holds:
                return
            await asyncio.sleep(0.05)
        raise AssertionError("the hold was left open")

    asyncio.run(run())
    assert [millicp for millicp, _ in ledger.settled] == [0]


def test_a_stream_that_fails_to_close_still_closes_its_call_on_the_meter() -> None:
    """A call left open keeps the meter from going idle: the settle then waits
    out its whole deadline and charges the hold in full."""
    from core.config import Settings

    closes = {"fails": True}

    class Stream:
        def __iter__(self):
            yield "hi", None

        def close(self) -> None:
            if closes["fails"]:
                raise RuntimeError("connection reset")

    settings = Settings(
        zep_api_key="", llm_provider="openai", model="gpt-5.6",
        azure_api_key="k", azure_endpoint="https://test.openai.azure.com",
    )
    meter = TurnMeter()
    real = (llm._stream_azure_foundry, llm._record_call_stats)
    llm._stream_azure_foundry = lambda *_a, **_kw: Stream()
    try:
        with metering(meter), pytest.raises(RuntimeError, match="connection reset"):
            list(llm.stream_reply(settings, system_prompt="p", messages=[{"role": "user", "content": "q"}]))
        assert meter.idle()
        # A step before the close that fails is no different.
        closes["fails"] = False
        llm._record_call_stats = lambda _stats: (_ for _ in ()).throw(RuntimeError("stats"))
        with metering(meter), pytest.raises(RuntimeError, match="stats"):
            list(llm.stream_reply(settings, system_prompt="p", messages=[{"role": "user", "content": "q"}]))
        assert meter.idle()
    finally:
        llm._stream_azure_foundry, llm._record_call_stats = real


def test_the_balance_does_not_count_a_turn_that_is_still_running(ledger) -> None:
    """A hold is more than the turn will cost; showing it as spent told a guest
    who pressed Stop that they were out of CP while most of it was left."""
    mine = _visitor("d" * 32)
    assert isinstance(guest_budget.hold(mine), guest_budget.GuestHold)
    assert guest_budget.balance(mine) == {"remaining_cp": 5.0, "limit_cp": 5, "exhausted": False}


def test_a_message_too_long_to_pay_for_is_refused_before_any_model_call(monkeypatch, ledger) -> None:
    seen = _serve(monkeypatch)
    client = TestClient(server.app)
    assert client.post(GUEST_STREAM, json={"message": "字" * 1_000}).status_code == 400
    assert ledger.calls == []
    assert client.post(GUEST_STREAM, json={"message": "x" * 4_000}).status_code == 200
    assert "stream" in seen


def test_a_hold_and_a_settle_are_sent_so_that_a_stale_socket_is_retried(monkeypatch) -> None:
    sent: list[dict] = []

    class Reply:
        def __init__(self, body) -> None:
            self.body = body

        def raise_for_status(self) -> None: ...

        def json(self):
            return self.body

    def post(url: str, **kwargs):
        sent.append(kwargs)
        return Reply(
            {"granted_millicp": 0, "refused": "guest"} if url.endswith("guest_cp_hold")
            else {"remaining_millicp": 0} if url.endswith("guest_cp_settle")
            else 0
        )

    monkeypatch.setenv("SUPABASE_URL", "https://db.example")
    monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", "service")
    monkeypatch.setattr(guest_budget.http_pool, "post", post)
    guest_budget.hold(_visitor("e" * 32))
    guest_budget.settle(guest_budget.GuestHold("h", 2_500), millicp=1, usage={})
    guest_budget.balance(_visitor("e" * 32))
    assert [call["idempotent"] for call in sent] == [True, True, True]


def test_a_settle_that_loses_its_connection_is_sent_again(ledger) -> None:
    held = guest_budget.hold(_visitor("f" * 32))
    ledger.settle_failures = 2
    left = guest_budget.settle(held, millicp=600, usage={})
    assert left["remaining_cp"] == 4.4
    assert [millicp for millicp, _ in ledger.settled] == [600]
    held = guest_budget.hold(_visitor("0" * 32))
    ledger.settle_failures = 3
    with pytest.raises(guest_budget.GuestBudgetUnavailable):
        guest_budget.settle(held, millicp=600, usage={})


def test_the_reply_is_capped_at_what_the_hold_can_still_pay(monkeypatch, ledger) -> None:
    seen = _serve(monkeypatch)
    _ask(TestClient(server.app))
    cap = seen["stream"]["output_cap"]
    assert guest_budget.MIN_REPLY_TOKENS <= cap < guest_budget.TURN_MAX_MILLICP


def test_the_cookie_is_signed_httponly_and_secure_behind_https(monkeypatch, ledger) -> None:
    _serve(monkeypatch)
    monkeypatch.setenv("FRONTEND_URL", "https://app.example")
    cookie = _ask(TestClient(server.app)).headers["set-cookie"]
    assert cookie.startswith(f"{guest_access.GUEST_COOKIE}=")
    for attribute in ("HttpOnly", "Secure", "SameSite=lax", "Max-Age=34560000"):
        assert attribute in cookie


def test_a_returning_guest_keeps_the_cookie_they_have(monkeypatch, ledger) -> None:
    _serve(monkeypatch, output_tokens=100)
    client = TestClient(server.app)
    assert "set-cookie" in _ask(client).headers
    assert "set-cookie" not in _ask(client).headers


def test_a_settle_waits_for_a_reply_whose_reader_left(ledger) -> None:
    identity = guest_access.guest_identity(headers={}, cookies={}, peer_host="203.0.113.1")
    held = guest_budget.hold(identity)
    meter = TurnMeter()
    meter.call_opened()

    async def run() -> None:
        settling = asyncio.create_task(chat_routes._settle_guest_turn(held, meter))
        await asyncio.sleep(0)
        assert ledger.settled == []
        meter.call_closed({"output_tokens": 400})
        await settling

    asyncio.run(run())
    assert [millicp for millicp, _ in ledger.settled] == [400]


def test_a_reply_that_never_finishes_is_charged_the_whole_hold(monkeypatch, ledger) -> None:
    monkeypatch.setattr(chat_routes, "_GUEST_SETTLE_WAIT_S", 0.0)
    held = guest_budget.hold(
        guest_access.guest_identity(headers={}, cookies={}, peer_host="203.0.113.1")
    )
    meter = TurnMeter()
    meter.call_opened()
    asyncio.run(chat_routes._settle_guest_turn(held, meter))
    assert [millicp for millicp, _ in ledger.settled] == [held.granted_millicp]


def test_guest_voice_is_closed_unless_switched_on(monkeypatch, ledger) -> None:
    monkeypatch.delenv("GUEST_VOICE_ENABLED", raising=False)
    with TestClient(server.app).websocket_connect("/ws/voice?mode=brainstorm") as socket:
        with pytest.raises(WebSocketDisconnect) as closed:
            socket.receive_text()
    assert (closed.value.code, closed.value.reason) == (4401, "Sign in to use voice.")
    config = TestClient(server.app).get("/api/config").json()
    assert config["guest"] == {"limit_cp": 5, "voice_enabled": False}


# ---------------------------------------------------------------------------
# Who a guest is
# ---------------------------------------------------------------------------


def test_a_cookie_this_server_did_not_sign_is_not_a_guest_id(monkeypatch, ledger) -> None:
    good = guest_access.sign_cookie("a" * 32)
    assert guest_access.read_cookie(good) == "a" * 32
    for forged in (
        None, "", "a" * 32, f"{'b' * 32}.{good.split('.')[1]}", good + "0", "é.é", f"{'a' * 32}.é",
    ):
        assert guest_access.read_cookie(forged) is None
    monkeypatch.setenv("GUEST_SESSION_SECRET", "rotated")
    assert guest_access.read_cookie(good) is None


def test_the_device_key_survives_a_private_window_and_hides_the_address(ledger) -> None:
    def key(address: str, agent: str = "Chrome", language: str = "en-US,en;q=0.9") -> str:
        return guest_access.guest_device_key(
            headers={"user-agent": agent, "accept-language": language}, client_address=address
        )

    # A private window sends only the first language.
    assert key("203.0.113.9") == key("203.0.113.9", language="en-US")
    # One subscriber can pick any address in an IPv6 /64.
    assert key("2001:db8:1:2::1") == key("2001:db8:1:2:aaaa::9")
    assert key("2001:db8:1:2::1") != key("2001:db8:1:3::1")
    assert key("::ffff:203.0.113.9") == key("203.0.113.9")
    assert key("203.0.113.9") != key("203.0.113.10")
    assert key("203.0.113.9") != key("203.0.113.9", agent="Firefox")
    assert re.fullmatch(r"[0-9a-f]{32}", key("203.0.113.9"))


def test_forwarded_for_is_believed_only_from_the_frontend(monkeypatch, ledger) -> None:
    monkeypatch.setenv("GUEST_PROXY_HOPS", "3")
    monkeypatch.setenv("GUEST_EDGE_SECRET", "edge")
    chain = "198.51.100.77, 203.0.113.9, 64.252.67.241, 3.85.135.98"

    def address(**headers) -> str | None:
        return guest_access.trusted_address(
            headers={"x-forwarded-for": chain, **headers}, peer_host="192.0.2.1"
        )

    assert address(**{"x-conduence-edge": "edge"}) == "203.0.113.9"
    assert address(**{"x-conduence-edge": "guess"}) is None
    assert address() is None
    # Fewer entries than hops: whatever the frontend sent, they are not ours.
    short = {"x-forwarded-for": "203.0.113.9", "x-conduence-edge": "edge"}
    assert guest_access.trusted_address(headers=short, peer_host="192.0.2.1") is None
    # An unknown address counts as one shared visitor: not the socket peer, and
    # not the cookie, which a caller can discard to get a fresh allowance.
    unknown = guest_access.guest_identity(
        headers={"x-forwarded-for": chain}, cookies={}, peer_host="192.0.2.1"
    )
    other = guest_access.guest_identity(
        headers={"x-forwarded-for": chain}, cookies={}, peer_host="192.0.2.2"
    )
    assert unknown.cookie_id != other.cookie_id
    assert unknown.network_key == guest_access.UNVERIFIED_NETWORK_KEY == other.network_key
    assert guest_access.brake_key(unknown) == guest_access.brake_key(other)
    # No secret configured: never believed, however well-formed.
    monkeypatch.delenv("GUEST_EDGE_SECRET")
    assert address(**{"x-conduence-edge": "edge"}) is None
    # Nothing in front of the app: the peer is the visitor.
    monkeypatch.delenv("GUEST_PROXY_HOPS")
    assert address() == "192.0.2.1"


def test_guests_with_an_unknown_address_share_one_bounded_brake(monkeypatch, ledger) -> None:
    """With the address unknown (hops set, no edge secret) a script that drops its
    cookie must not get a fresh allowance per request: that drained the whole
    daily pool. Every such guest shares one hourly brake instead."""
    _serve(monkeypatch)
    monkeypatch.setenv("GUEST_PROXY_HOPS", "3")
    monkeypatch.setenv("GUEST_BRAINSTORM_TURNS_PER_HOUR", "2")
    assert [_ask(TestClient(server.app)).status_code for _ in range(5)] == [200, 200, 429, 429, 429]


def test_a_turn_the_budget_refuses_does_not_use_up_the_hour(monkeypatch, ledger) -> None:
    """A double-submit while the first turn streams gets a 409. It made no model
    call, so it must not cost one of the hour's turns."""
    _serve(monkeypatch, output_tokens=100)
    monkeypatch.setenv("GUEST_BRAINSTORM_TURNS_PER_HOUR", "2")
    mine = "9" * 32
    cookie = f"{guest_access.GUEST_COOKIE}={guest_access.sign_cookie(mine)}"
    for _ in range(2):
        assert isinstance(guest_budget.hold(_visitor(mine)), guest_budget.GuestHold)
    client = TestClient(server.app)
    assert [_ask(client, Cookie=cookie).status_code for _ in range(5)] == [409] * 5
    ledger.holds.clear()
    assert [_ask(client, Cookie=cookie).status_code for _ in range(3)] == [200, 200, 429]


def test_guest_voice_needs_an_address_to_count_by(monkeypatch, ledger) -> None:
    """Voice is not metered in CP, so the hourly brake is all that limits a guest.
    A key per session would limit nothing and the socket peer would put every
    guest on one counter: with no known address there is no guest voice."""
    import api.routers.voice as voice_routes

    socket = SimpleNamespace(client=SimpleNamespace(host="10.0.0.1"), headers={})
    monkeypatch.setenv("GUEST_PROXY_HOPS", "3")
    assert voice_routes._voice_guest_client_key(socket) is None
    monkeypatch.delenv("GUEST_PROXY_HOPS")
    assert voice_routes._voice_guest_client_key(socket) == guest_access.guest_network_key("10.0.0.1")

    monkeypatch.setenv("GUEST_VOICE_ENABLED", "1")
    monkeypatch.setenv("GUEST_PROXY_HOPS", "3")
    with TestClient(server.app).websocket_connect("/ws/voice?mode=brainstorm") as opened:
        with pytest.raises(WebSocketDisconnect) as closed:
            opened.receive_text()
    assert (closed.value.code, closed.value.reason) == (4401, "Sign in to use voice.")


def test_a_reply_thread_started_after_the_reader_left_is_still_charged(monkeypatch) -> None:
    """The reply registers its model call only when its worker thread runs. A
    reader that left first used to see an idle meter, settle for the classifier
    alone, and let the reply run for up to the whole hold unpaid."""
    import threading
    from contextlib import suppress

    release = threading.Event()

    def slow_stream(**_kwargs):
        release.wait(5)
        yield "text"

    monkeypatch.setattr(chat_routes, "stream_discussion_reply", slow_stream)
    prep = SimpleNamespace(
        tool_context="", use_live_data=False, briefing_mode=False, graph_context=None,
        focused_context="",
    )
    meter = TurnMeter()

    async def run() -> None:
        with metering(meter):
            task = asyncio.create_task(
                chat_routes._stream_reply(
                    lambda _event: None, prep, user_message="x", conversation_history=[],
                    brainstorm_session_id=None,
                )
            )
            await asyncio.sleep(0)
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        assert not meter.idle()
        release.set()
        for _ in range(100):
            if meter.idle():
                return
            await asyncio.sleep(0.05)
        raise AssertionError("the reply thread never released its call")

    asyncio.run(run())


def test_a_settle_does_not_believe_an_idle_meter_the_moment_it_sees_one(monkeypatch) -> None:
    """A call handed to a worker thread shows on the meter a moment after the
    cancel that handed it over. Idle has to hold for the grace."""
    monkeypatch.setattr(chat_routes, "_GUEST_SETTLE_GRACE_S", 0.15)
    meter = TurnMeter()

    async def run() -> None:
        waiting = asyncio.create_task(chat_routes._wait_for_calls(meter))
        await asyncio.sleep(0.05)
        meter.call_opened()
        await asyncio.sleep(0.3)
        assert not waiting.done()
        meter.call_closed({"output_tokens": 10})
        await asyncio.wait_for(waiting, 3)

    asyncio.run(run())
    assert meter.millicp() == 10


def test_the_network_key_ignores_the_browser_and_hides_the_address(ledger) -> None:
    key = guest_access.guest_network_key
    assert key("2001:db8:1:2::1") == key("2001:db8:1:2:aaaa::9")
    assert key("::ffff:203.0.113.9") == key("203.0.113.9")
    assert key("203.0.113.9") != key("203.0.113.10")
    assert re.fullmatch(r"[0-9a-f]{32}", key("203.0.113.9"))


# ---------------------------------------------------------------------------
# Measuring and fitting
# ---------------------------------------------------------------------------


def test_the_meter_sees_calls_made_in_worker_threads_and_prices_tools() -> None:
    def call() -> None:
        observer = llm._call_observer.get()
        observer.call_opened()
        observer.call_closed({"input_tokens": 7_000, "cache_read_tokens": 7_000})

    async def turn() -> TurnMeter:
        with metering(TurnMeter()) as meter:
            await asyncio.gather(asyncio.to_thread(call), asyncio.to_thread(call))
            await asyncio.create_task(asyncio.to_thread(record_tool, "websearch", {"query": "x", "limit": 5}))
        call_outside = llm._call_observer.get()
        assert call_outside is None
        return meter

    meter = asyncio.run(turn())
    # Two fully cached prompts at 0.1 CP, one web search at 2.4 CP.
    assert meter.millicp() == 2_600
    assert meter.idle()
    assert meter.summary()["tools"] == ["websearch"]


def test_a_stream_cut_off_before_its_usage_is_charged_an_estimate() -> None:
    messages = [{"role": "user", "content": "x" * 400}]
    usage = llm._streamed_usage("gpt-6-sol", {}, "s" * 400, messages, ["y" * 80])
    assert (usage["input_tokens"], usage["output_tokens"]) == (200, 20)
    assert usage["usage_estimated"] is True
    assert llm._streamed_usage("gpt-6-sol", {}, "s", messages, []) is None


def test_a_prompt_is_trimmed_to_leave_room_for_a_reply() -> None:
    history = [
        {"role": "user", "content": "q" * 6_000},
        {"role": "assistant", "content": "a" * 6_000},
        {"role": "user", "content": "latest question"},
        {"role": "assistant", "content": "latest answer"},
    ]
    fitted = guest_budget.fit_reply(
        left_millicp=1_900, fixed_tokens=4_000, history=history,
        tool_context="<live_data>\n" + "row\n" * 2_000 + "</live_data>",
    )
    assert fitted is not None
    assert "a" * 6_000 not in [turn["content"] for turn in fitted.history]
    assert not fitted.history or fitted.history[0]["role"] == "user"
    assert fitted.tool_context.endswith("</live_data>")
    tokens = 4_000 + guest_budget.estimate_tokens(fitted.tool_context) + sum(
        guest_budget.estimate_tokens(t["content"]) for t in fitted.history
    )
    # The reply keeps room for its reasoning, and prompt + reply stay inside what is left.
    assert fitted.output_cap >= guest_budget.MIN_REPLY_TOKENS
    assert millicp_for_tokens(input_tokens=tokens) + fitted.output_cap <= 1_900 + 10


def test_live_data_is_cut_between_rows_and_closes_only_the_blocks_it_opened() -> None:
    """Two blocks, cut inside the second: no half row, no tag the context never
    opened, and the closing text is part of what the reply was priced for."""
    first = "<live_data>\n" + "".join(f"[news:{i}] headline {i}\n" for i in range(40)) + "</live_data>"
    second = "<live_data>\n" + "".join(f"[market:{i}] question {i} 0.5\n" for i in range(400)) + "</live_data>"
    context = f"{first}\n\n{second}"
    fitted = guest_budget.fit_reply(
        left_millicp=1_500, fixed_tokens=4_000, history=[], tool_context=context
    )
    assert fitted is not None and fitted.tool_context != context
    cut = fitted.tool_context
    assert cut.count("<live_data>") == cut.count("</live_data>") == 2
    assert cut.startswith(first)
    body = cut.rsplit("[the rest was left out to fit]", 1)[0]
    assert body.endswith("0.5") or body.endswith("0.5\n"), body[-40:]
    for line in body.splitlines():
        assert line.startswith("[") or line.startswith("<") or not line.strip(), line
    tokens = 4_000 + guest_budget.estimate_tokens(cut)
    assert millicp_for_tokens(input_tokens=tokens) + fitted.output_cap <= 1_500 + 10
    # Untouched live data is passed through exactly.
    small = guest_budget.fit_reply(
        left_millicp=2_400, fixed_tokens=100, history=[], tool_context=first
    )
    assert small is not None and small.tool_context == first


def test_a_prompt_too_big_for_what_is_left_is_not_sent() -> None:
    assert guest_budget.fit_reply(
        left_millicp=800, fixed_tokens=4_000, history=[], tool_context=""
    ) is None


def test_a_history_in_a_script_that_costs_a_token_a_character_is_priced_that_way() -> None:
    """Three characters a token is an English ratio. A forged history of 30,000
    Chinese characters or emoji is ten times what that ratio says."""
    assert guest_budget.estimate_tokens("hello world") <= 4
    assert guest_budget.estimate_tokens("字" * 30_000) >= 30_000
    assert guest_budget.estimate_tokens("😀" * 10_000) >= 30_000
    history = [{"role": "user", "content": "字" * 30_000}, {"role": "assistant", "content": "ok"}]
    fitted = guest_budget.fit_reply(
        left_millicp=2_400, fixed_tokens=4_000, history=history, tool_context=""
    )
    assert fitted is not None and fitted.history == []


def test_the_output_cap_lowers_both_token_limits() -> None:
    _, _, kwargs = brainstorm._build_discussion_request(
        user_message="Fed?", conversation_history=[], extra_system_context="", use_live_data=True,
        briefing_mode=True, graph_context=None, llm_kwargs=None, output_cap=450,
    )
    assert (kwargs["max_tokens"], kwargs["reasoning_max_tokens"]) == (450, 450)


def test_a_withheld_tool_is_refused_at_the_gateway() -> None:
    async def call() -> dict:
        with tool_policy.withhold_tools(frozenset({"websearch"})):
            assert "websearch" not in tool_policy.configured_brainstorm_tools()
            return await provider_adapters.call_brainstorm_provider(
                "websearch", {"query": "x"}, display_tool="web"
            )

    envelope = asyncio.run(call())
    assert envelope["success"] is False


def test_the_migration_takes_the_arguments_the_api_sends() -> None:
    sql = MIGRATION.read_text(encoding="utf-8")
    source = Path(guest_budget.__file__).read_text(encoding="utf-8")
    sent: dict[str, set[str]] = {}
    for match in re.finditer(r'_rpc\(\s*"(guest_cp_\w+)",\s*(\{[^}]*\})', source):
        sent[match.group(1)] = set(re.findall(r'"(p_\w+)":', match.group(2)))
    # The settle is sent from a variable, so it can be sent again unchanged.
    settle = re.search(r"payload = (\{[^}]*\})", source).group(1)
    sent["guest_cp_settle"] = set(re.findall(r'"(p_\w+)":', settle))
    assert set(sent) == {"guest_cp_hold", "guest_cp_settle", "guest_cp_remaining"}
    for name, arguments in sent.items():
        signature = re.search(rf"function public\.{name}\(([^)]*)\)", sql).group(1)
        assert arguments == set(re.findall(r"(p_\w+)", signature)), name
        assert f"revoke all on function public.{name}(" in sql
