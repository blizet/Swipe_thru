"""POST /api/internal/agents/{id}/unservable — the dispatcher's pause report.

The dispatcher reads the same tables this handler does, so its claim is a
hint. These tests pin the two things that make acting on a hint safe: the
handler re-derives the claim and refuses when it disagrees, and it never
writes an agent's config blob while tearing it down.
"""
from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

pytestmark = pytest.mark.asyncio


class _Request:
    def __init__(self, body: dict[str, Any] | None = None, token: str = "t0k") -> None:
        self._body = body if body is not None else {}
        self.headers = {"Authorization": f"Bearer {token}"} if token else {}

    async def json(self) -> dict[str, Any]:
        return self._body


class _Store:
    def __init__(self, owners: list[str], *, disable_raises: bool = False) -> None:
        self.owners = owners
        self.disabled: list[tuple[str, str]] = []
        self.paused: list[tuple[str, str]] = []
        self._disable_raises = disable_raises

    def user_ids_for_agent_routes(self, agent_id: str) -> list[str]:
        return list(self.owners)

    def disable_agent_routes(self, user_id: str, agent_id: str) -> int:
        if self._disable_raises:
            from fleet.route_store import RouteStoreError

            raise RouteStoreError("postgrest down")
        self.disabled.append((user_id, agent_id))
        return 2

    def mark_agent_paused(self, user_id: str, agent_id: str) -> bool:
        self.paused.append((user_id, agent_id))
        return True


def _agent(**kw: Any) -> SimpleNamespace:
    base = {
        "agent_id": "a1",
        "user_id": "u1",
        "name": "",
        "user_prompt": "",
        "model": "",
        "graphs": [],
        "status": "Active",
    }
    base.update(kw)
    return SimpleNamespace(**base)


@pytest.fixture
def wired(monkeypatch):
    """Patch the handler's late imports; return the recorders."""
    monkeypatch.setenv("CONDUENCE_WAKE_AUTH_TOKEN", "t0k")

    import api.routers.internal_runtime as mod
    import agents.lifecycle as lifecycle
    import fleet.ingestion_client as ingestion
    import fleet.route_store as route_store

    rec: dict[str, Any] = {"pushes": [], "strategies": [], "updated": []}
    monkeypatch.setattr(
        ingestion, "refresh_ingestion", lambda payload: rec["pushes"].append(payload) or True
    )
    monkeypatch.setattr(
        lifecycle,
        "delete_agent_provider_strategies",
        lambda uid, aid: rec["strategies"].append((uid, aid)),
    )

    def _registry(user_id: str, **_: Any):
        return SimpleNamespace(
            get=lambda aid: rec.get("config"),
            update=lambda cfg: rec["updated"].append(cfg),
        )

    monkeypatch.setattr(mod, "AgentRegistry", _registry)

    def _install(store: Any) -> None:
        monkeypatch.setattr(route_store, "get_route_store", lambda require=False: store)

    rec["install_store"] = _install
    return mod, rec


async def test_a_resolvable_config_refuses_the_report(wired) -> None:
    """The dispatcher can be wrong, and being wrong must change nothing."""
    mod, rec = wired
    store = _Store(["u1"])
    rec["install_store"](store)
    rec["config"] = _agent(name="Oxion", user_prompt="trade the news")

    res = await mod.internal_agent_unservable("a1", _Request())
    body = res.body.decode()

    assert '"paused":false' in body.replace(" ", "")
    assert "resolvable" in body
    assert store.disabled == [], "a healthy agent must keep its routes"
    assert store.paused == []
    assert rec["strategies"] == []
    assert rec["updated"] == []


async def test_an_orphan_is_torn_down_without_writing_its_config(wired) -> None:
    """The data-destruction guard.

    ``SupabaseAgentStore.load``'s fallback seeds ``{"config": {}}``, so a
    null config row comes back as a defaults-only AgentConfig. Persisting it
    would write a defaults blob over the null — permanent corruption, and the
    next hydrate would then serve that garbage as a real snapshot.
    """
    mod, rec = wired
    store = _Store(["u1"])
    rec["install_store"](store)
    rec["config"] = _agent()  # shell: no name, no prompt, no model, no graphs

    res = await mod.internal_agent_unservable("a1", _Request())

    assert res.status_code == 200
    assert store.disabled == [("u1", "a1")], "routes must go — that ends the loop"
    assert store.paused == [("u1", "a1")]
    assert rec["strategies"] == [("u1", "a1")]
    assert rec["updated"] == [], "never registry.update() a shell config"
    assert rec["pushes"][0]["action"] == "remove_agent"


async def test_no_config_row_at_all_still_disables_the_routes(wired) -> None:
    mod, rec = wired
    store = _Store(["u1"])
    rec["install_store"](store)
    rec["config"] = None

    res = await mod.internal_agent_unservable("a1", _Request())

    assert res.status_code == 200
    assert store.disabled == [("u1", "a1")]
    assert rec["updated"] == []


async def test_a_failed_route_disable_answers_502(wired) -> None:
    """Leaving rows enabled means the dispatcher asks again forever."""
    mod, rec = wired
    store = _Store(["u1"], disable_raises=True)
    rec["install_store"](store)
    rec["config"] = None

    res = await mod.internal_agent_unservable("a1", _Request())

    assert res.status_code == 502, "an unfinished teardown must not read as done"


async def test_an_unset_token_refuses_rather_than_allowing(monkeypatch, wired) -> None:
    """An internal route with no token configured must refuse, not allow."""
    mod, rec = wired
    monkeypatch.delenv("CONDUENCE_WAKE_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("BL_API_KEY", raising=False)
    store = _Store(["u1"])
    rec["install_store"](store)
    rec["config"] = None

    res = await mod.internal_agent_unservable("a1", _Request(token=""))

    assert res.status_code == 503
    assert store.disabled == []


async def test_a_wrong_token_is_401(wired) -> None:
    mod, rec = wired
    store = _Store(["u1"])
    rec["install_store"](store)
    rec["config"] = None

    res = await mod.internal_agent_unservable("a1", _Request(token="nope"))

    assert res.status_code == 401
    assert store.disabled == []


async def test_an_unresolvable_owner_changes_nothing(wired) -> None:
    mod, rec = wired
    store = _Store([])
    rec["install_store"](store)
    rec["config"] = None

    res = await mod.internal_agent_unservable("a1", _Request())

    assert res.status_code == 200
    assert store.disabled == []
    assert rec["strategies"] == []


# --- GET /api/triggers/{id}/events (sibling router, same package) ----------


async def test_trigger_events_past_the_first_fetch_were_never_served(monkeypatch) -> None:
    """A later page of a trigger's firings is read from the store at its offset.

    Firings live on notification_outbox since trigger_events was dropped. The
    handler used to fetch one capped page at offset 0 and slice it, so the
    trigger page stopped at 50 events and reported has_more=false.
    """
    import json

    import api.routers.triggers as triggers_router
    import fleet.route_store as route_store
    import triggers.store as trigger_store

    calls: list[tuple[str, int, int]] = []

    class _Outbox:
        def list_triggered_notifications(
            self, trigger_id: str, *, limit: int, offset: int
        ) -> list[dict[str, Any]]:
            calls.append((trigger_id, limit, offset))
            return [
                {
                    "notification_id": f"trigger:t1:nl-{offset + i}",
                    "created_at": "2026-09-27T00:00:00Z",
                    "detail": {"trigger_id": "t1", "provider_event_id": f"nl-{offset + i}"},
                }
                for i in range(limit)
            ]

        def count_triggered_notifications(self, trigger_id: str) -> int:
            return 87

    monkeypatch.setattr(route_store, "get_route_store", lambda require=False: _Outbox())
    monkeypatch.setattr(
        trigger_store,
        "find_trigger_by_id",
        lambda tid: SimpleNamespace(user_id="u1", trigger_id=tid),
    )

    res = await triggers_router.trigger_events(
        "t1", user=SimpleNamespace(user_id="u1"), limit=20, offset=60
    )
    body = json.loads(res.body)

    assert calls == [("t1", 21, 60)]
    assert [e["event_id"] for e in body["events"]] == [f"nl-{60 + i}" for i in range(20)]
    assert body["has_more"] is True
    assert body["total"] == 87


async def test_event_series_drops_events_outside_the_window() -> None:
    """A firing before the oldest bar is not part of the chart total."""
    from datetime import datetime, timezone

    from triggers.event_series import series_buckets

    now = datetime(2026, 9, 28, 14, 42, 30, tzinfo=timezone.utc)
    bars = series_buckets(
        ["2026-09-28T14:27:59Z", "2026-09-28T14:28:00Z", "2026-09-28T14:42:10Z"],
        now=now,
        window="15m",
        tz_offset_min=0,
    )

    assert len(bars) == 15
    assert bars[0]["count"] == 1
    assert bars[-1]["count"] == 1
    assert sum(bar["count"] for bar in bars) == 2


async def test_event_series_day_bars_follow_the_local_day() -> None:
    """A 7-day bar is the viewer's day, not the UTC day."""
    from datetime import datetime, timezone

    from triggers.event_series import series_buckets

    # 20:00 UTC is 01:30 the next calendar day at UTC+5:30.
    now = datetime(2026, 9, 28, 20, 0, 0, tzinfo=timezone.utc)
    bars = series_buckets(
        ["2026-09-28T18:00:00Z", "2026-09-28T20:30:00Z"],
        now=now,
        window="7d",
        tz_offset_min=330,
    )

    assert len(bars) == 7
    assert bars[-2]["count"] == 1
    assert bars[-1]["count"] == 1


async def test_trigger_event_series_counts_the_window_not_the_page(monkeypatch) -> None:
    """The chart total is firings inside the window, not the loaded page."""
    import json
    from datetime import datetime, timezone

    import api.routers.triggers as triggers_router
    import fleet.route_store as route_store
    import triggers.store as trigger_store

    class _Clock:
        @staticmethod
        def now(tz=None):
            return datetime(2026, 9, 28, 14, 42, 30, tzinfo=timezone.utc)

    class _Outbox:
        def list_triggered_notification_times(
            self, trigger_id: str, *, since: str, limit: int, offset: int
        ) -> list[str]:
            assert trigger_id == "t1"
            assert since == "2026-09-28T14:28:00Z"
            assert offset == 0
            return ["2026-09-28T14:00:00Z", "2026-09-28T14:42:10Z"]

    monkeypatch.setattr(triggers_router, "datetime", _Clock)
    monkeypatch.setattr(route_store, "get_route_store", lambda require=False: _Outbox())
    monkeypatch.setattr(
        trigger_store,
        "find_trigger_by_id",
        lambda tid: SimpleNamespace(user_id="u1", trigger_id=tid),
    )

    res = await triggers_router.trigger_event_series(
        "t1", user=SimpleNamespace(user_id="u1"), window="15m", tz_offset_min=0
    )
    body = json.loads(res.body)

    assert len(body["buckets"]) == 15
    assert body["total"] == 1
    assert body["buckets"][-1]["count"] == 1


async def test_content_range_total_is_the_count_after_the_slash() -> None:
    """``20+`` came from a page length. The range header's total is the count."""
    from fleet.route_store import RouteStoreError, total_from_content_range

    assert total_from_content_range("0-0/87") == 87
    assert total_from_content_range("*/0") == 0
    with pytest.raises(RouteStoreError):
        total_from_content_range("0-19/*")
