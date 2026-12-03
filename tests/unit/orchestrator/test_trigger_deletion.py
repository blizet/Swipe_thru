"""Trigger deletion must clear both durable and hot routing state."""
from __future__ import annotations

import pytest

from fleet import ingestion_client, route_store
from triggers import store as trigger_store_module
from triggers.store import AgentTriggerLink, delete_user_trigger


class _FakeTriggerStore:
    def __init__(self, link: AgentTriggerLink) -> None:
        self.link = link
        self.deleted = False

    def get_by_trigger_id(self, trigger_id: str) -> AgentTriggerLink | None:
        return self.link if trigger_id == self.link.trigger_id else None

    def delete_by_trigger_id(self, trigger_id: str) -> bool:
        if trigger_id != self.link.trigger_id:
            return False
        self.deleted = True
        return True


class _FakeRouteStore:
    def __init__(self) -> None:
        self.deleted_for: list[tuple[str, int]] = []

    def delete_routes_for_provider(self, user_id: str, provider_strategy_id: int) -> int:
        self.deleted_for.append((user_id, provider_strategy_id))
        return 1


def _configure_deletion(monkeypatch: pytest.MonkeyPatch):
    link = AgentTriggerLink(
        user_id="user-1",
        trigger_id="trig-1",
        newsliquid_strategy_id=42,
    )
    triggers = _FakeTriggerStore(link)
    routes = _FakeRouteStore()
    monkeypatch.setattr(trigger_store_module, "trigger_store", lambda: triggers)
    monkeypatch.setattr(route_store, "get_route_store", lambda require=False: routes)
    monkeypatch.setattr(ingestion_client, "ingestion_base_url", lambda: "https://ingestion")
    return triggers, routes


def test_telegram_notify_is_stored_apart_from_whether_the_strategy_is_enabled() -> None:
    """telegram_notify round-trips on its own; a row that omits it stays on."""
    link = AgentTriggerLink(
        user_id="user-1",
        trigger_id="trig-1",
        enabled=True,
        telegram_notify=False,
    )
    restored = AgentTriggerLink.from_dict(link.to_dict())
    assert restored.enabled is True
    assert restored.telegram_notify is False
    omitted = link.to_dict()
    omitted.pop("telegram_notify")
    assert AgentTriggerLink.from_dict(omitted).telegram_notify is True
    omitted["raw_config"] = {"form": {"telegram_notify": False}}
    assert AgentTriggerLink.from_dict(omitted).telegram_notify is False


def test_delete_retains_local_trigger_when_hot_mapping_removal_fails(monkeypatch) -> None:
    triggers, routes = _configure_deletion(monkeypatch)
    monkeypatch.setattr(ingestion_client, "refresh_ingestion", lambda payload: False)

    with pytest.raises(RuntimeError, match="trigger-ingestion mapping removal failed"):
        delete_user_trigger("trig-1")

    assert not triggers.deleted
    assert routes.deleted_for == [("user-1", 42)]


def test_delete_removes_local_trigger_after_hot_mapping_removal(monkeypatch) -> None:
    triggers, routes = _configure_deletion(monkeypatch)
    calls: list[dict] = []

    def _refresh(payload: dict) -> bool:
        calls.append(payload)
        return True

    monkeypatch.setattr(ingestion_client, "refresh_ingestion", _refresh)

    assert delete_user_trigger("trig-1")
    assert triggers.deleted
    assert routes.deleted_for == [("user-1", 42)]
    assert calls == [{"action": "remove_provider", "provider_strategy_id": 42}]


def test_a_corrupt_trigger_index_is_not_treated_as_an_empty_one(tmp_path) -> None:
    """Regression: a present-but-unparseable index used to read as ``[]``.

    ``upsert`` read-modify-writes that list, so the next save persisted only
    the new row and destroyed every other trigger link on disk. An absent
    index is legitimately empty; a corrupt one is not, and the difference has
    to survive the read.
    """
    from triggers.store import JsonFileTriggerStore, TriggerIndexError

    (tmp_path / "_index.json").write_text("{not json", encoding="utf-8")
    store = JsonFileTriggerStore(root=tmp_path)

    with pytest.raises(TriggerIndexError):
        store._read_index()


def test_an_absent_trigger_index_is_still_empty(tmp_path) -> None:
    from triggers.store import JsonFileTriggerStore

    assert JsonFileTriggerStore(root=tmp_path)._read_index() == []


def _lifecycle_link() -> AgentTriggerLink:
    return AgentTriggerLink(
        user_id="user-1",
        trigger_id="trig-1",
        name="test_trihher_time",
        source_type="news",
        enabled=True,
        lifecycle="active",
        newsliquid_strategy_id=2964,
        raw_config={
            "form": {
                "name": "test_trihher_time",
                "sourceType": "news",
                "enabled": True,
                "condition_groups": [
                    {
                        "id": "g1",
                        "logic": "and",
                        "items": [
                            {
                                "type": "metric",
                                "metric": "news_score",
                                "operator": ">=",
                                "value": 70,
                            }
                        ],
                    }
                ],
            },
            "newsliquid": {
                "id": 2964,
                "enabled": True,
                "intervalSeconds": 60,
                "notifyConfig": {
                    "soundId": 0,
                    "cooldownSeconds": 0,
                    "bgColor": "#3b82f6",
                },
            },
        },
    )


class _LifecycleTriggerStore:
    def __init__(self, link: AgentTriggerLink) -> None:
        self.link = link

    def get_by_trigger_id(self, trigger_id: str) -> AgentTriggerLink | None:
        return self.link if trigger_id == self.link.trigger_id else None

    def upsert(self, link: AgentTriggerLink) -> AgentTriggerLink:
        self.link = link
        return link


def test_pause_does_not_leave_newsliquid_still_enabled(monkeypatch) -> None:
    """Regression: pause used to flip only the local row.

    NewsLiquid kept ``enabled: true``, so the strategy still matched and
    billed while Conduence showed Paused. Pause must hit their Enable
    Strategy switch (``.../disable``), not rewrite the full strategy body.
    """
    from triggers.store import set_trigger_lifecycle

    link = _lifecycle_link()
    store = _LifecycleTriggerStore(link)
    remote_calls: list[tuple[str, bool]] = []

    def _set_enabled(strategy_id: str, enabled: bool) -> dict:
        remote_calls.append((strategy_id, enabled))
        return {"id": int(strategy_id), "enabled": enabled}

    monkeypatch.setattr(trigger_store_module, "trigger_store", lambda: store)
    monkeypatch.setattr("clients.newsliquid.set_trigger_enabled", _set_enabled)
    monkeypatch.setattr(
        "agents.lifecycle.sync_trigger_route",
        lambda **_kwargs: None,
    )
    monkeypatch.setattr(ingestion_client, "refresh_ingestion", lambda _payload: True)

    saved = set_trigger_lifecycle("trig-1", "paused")

    assert remote_calls == [("2964", False)]
    assert saved is not None
    assert saved.lifecycle == "paused"
    assert saved.enabled is False
    assert store.link.enabled is False


def test_pause_keeps_local_active_when_newsliquid_reject(monkeypatch) -> None:
    """A failed remote disable must not leave Conduence paused while NL fires."""
    from clients.newsliquid import NewsLiquidTriggerError
    from triggers.store import set_trigger_lifecycle

    link = _lifecycle_link()
    store = _LifecycleTriggerStore(link)

    def _boom(_strategy_id: str, _enabled: bool) -> dict:
        raise NewsLiquidTriggerError("remote refused", status_code=502)

    monkeypatch.setattr(trigger_store_module, "trigger_store", lambda: store)
    monkeypatch.setattr("clients.newsliquid.set_trigger_enabled", _boom)

    with pytest.raises(NewsLiquidTriggerError, match="remote refused"):
        set_trigger_lifecycle("trig-1", "paused")

    assert store.link.lifecycle == "active"
    assert store.link.enabled is True


def test_resume_pushes_enabled_true_to_newsliquid(monkeypatch) -> None:
    from triggers.store import set_trigger_lifecycle

    link = _lifecycle_link()
    link.lifecycle = "paused"
    link.enabled = False
    link.raw_config["form"]["enabled"] = False
    store = _LifecycleTriggerStore(link)
    remote_calls: list[tuple[str, bool]] = []

    def _set_enabled(strategy_id: str, enabled: bool) -> dict:
        remote_calls.append((strategy_id, enabled))
        return {"id": int(strategy_id), "enabled": enabled}

    monkeypatch.setattr(trigger_store_module, "trigger_store", lambda: store)
    monkeypatch.setattr("clients.newsliquid.set_trigger_enabled", _set_enabled)
    monkeypatch.setattr(
        "agents.lifecycle.sync_trigger_route",
        lambda **_kwargs: None,
    )
    monkeypatch.setattr(ingestion_client, "refresh_ingestion", lambda _payload: True)

    saved = set_trigger_lifecycle("trig-1", "active")

    assert remote_calls == [("2964", True)]
    assert saved is not None
    assert saved.lifecycle == "active"
    assert saved.enabled is True
