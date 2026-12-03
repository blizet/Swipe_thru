"""One user_profiles row per email, enforced by the store's ensure() path.

The Supabase auth UUID is not stable (account deletion + re-signup mints a new
one); the email is the durable identity. Every test injects a scripted fake at
the httpx boundary — the only I/O this module does — and asserts the resulting
table state, never a timestamp.

``storage.market_cache`` shares this file as the package's sibling: its tests
script the PostgREST table at the same httpx boundary. So does
``storage.brainstorm_store``: its tests script the pooled client and pin which
columns a read asks PostgREST for.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from providers.supabase_auth import AuthedUser
from storage.brainstorm_store import AppendResult, SupabaseBrainstormStore, fold_count
from storage.market_cache import CachedPayload, SupabaseMarketCacheStore
from storage.user_profile_store import (
    SupabaseUserProfileStore,
    _normalize_email,
    avatar_id_for_user,
)

_URL = "https://project.example.supabase.co"
_KEY = "service-role-key"
_EMAIL = "user@example.com"


class _Response:
    def __init__(self, status_code: int = 200, rows: list[dict] | None = None) -> None:
        self.status_code = status_code
        self._rows = rows if rows is not None else []

    def json(self) -> list[dict]:
        return self._rows

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class _ScriptedHttp:
    """A tiny in-memory PostgREST: GET filters, POST appends, PATCH mutates."""

    def __init__(self, table: list[dict[str, Any]]) -> None:
        self.table = table
        self.calls: list[tuple[str, dict[str, Any], Any]] = []
        self.post_statuses: list[int] = []
        self.patch_statuses: list[int] = []
        self.email_get_queue: list[list[dict]] = []

    def get(self, url: str, *, headers: Any, params: dict, timeout: float) -> _Response:
        self.calls.append(("GET", dict(params), None))
        if "user_id" in params:
            want = params["user_id"].removeprefix("eq.")
            rows = [r for r in self.table if r.get("user_id") == want]
        elif self.email_get_queue:
            rows = self.email_get_queue.pop(0)
        else:
            want = params["email"].removeprefix("eq.")
            rows = [r for r in self.table if r.get("email") == want]
        return _Response(200, rows[: int(params.get("limit", "1"))])

    def post(self, url: str, *, headers: Any, json: Any, timeout: float) -> _Response:
        self.calls.append(("POST", {}, json))
        status = self.post_statuses.pop(0) if self.post_statuses else 200
        if status < 400:
            self.table.extend(json)
        return _Response(status)

    def patch(self, url: str, *, headers: Any, params: dict, json: dict, timeout: float) -> _Response:
        self.calls.append(("PATCH", dict(params), dict(json)))
        status = self.patch_statuses.pop(0) if self.patch_statuses else 200
        if status < 400:
            want = params["user_id"].removeprefix("eq.")
            for row in self.table:
                if row.get("user_id") == want:
                    row.update(json)
        return _Response(status)


def _install(monkeypatch: pytest.MonkeyPatch, fake: _ScriptedHttp) -> _ScriptedHttp:
    from core import http_pool  # inside the test: module-scope network imports are banned

    monkeypatch.setattr(http_pool, "get", fake.get)
    monkeypatch.setattr(http_pool, "post", fake.post)
    monkeypatch.setattr(http_pool, "patch", fake.patch)
    return fake


def _row(user_id: str, email: str, **extra: Any) -> dict[str, Any]:
    return {
        "user_id": user_id,
        "email": email,
        "display_name": "sarthak dengre",
        "zep_thread_id": None,
        "last_active_at": "2026-01-01T00:00:00+00:00",
        "updated_at": "2026-01-01T00:00:00+00:00",
        **extra,
    }


def _user(user_id: str, email: str) -> AuthedUser:
    return AuthedUser(
        user_id=user_id, email=email, first_name="sarthak", last_name="dengre"
    )


def test_ensure_rekeys_stale_row_from_a_previous_auth_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A new auth UUID for a known email takes over the row; no second row."""
    fake = _install(monkeypatch, _ScriptedHttp([_row("sb-old", _EMAIL)]))
    store = SupabaseUserProfileStore(_URL, _KEY)

    result = store.ensure(_user("sb-new", _EMAIL))

    assert result is not None and result["user_id"] == "sb-new"
    assert [r["user_id"] for r in fake.table] == ["sb-new"]
    assert not [c for c in fake.calls if c[0] == "POST"], "must not insert a second row"
    rekey = next(c for c in fake.calls if c[0] == "PATCH")
    assert rekey[1] == {"user_id": "eq.sb-old"}
    assert rekey[2]["user_id"] == "sb-new"


def test_ensure_claims_the_row_when_insert_loses_the_email_race(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """POST 409 on the unique email index falls back to claiming that row."""
    stale = _row("sb-old", _EMAIL)
    fake = _install(monkeypatch, _ScriptedHttp([stale]))
    fake.post_statuses = [409]
    fake.email_get_queue = [[], [stale]]  # unseen before the POST, seen after
    store = SupabaseUserProfileStore(_URL, _KEY)

    result = store.ensure(_user("sb-new", _EMAIL))

    assert result is not None and result["user_id"] == "sb-new"
    assert [r["user_id"] for r in fake.table] == ["sb-new"]
    assert [c[0] for c in fake.calls].count("POST") == 1


def test_ensure_email_change_conflict_keeps_the_existing_email(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When another profile owns the new email, the patch retries without it."""
    fake = _install(monkeypatch, _ScriptedHttp([_row("sb-me", "old@example.com")]))
    fake.patch_statuses = [409, 200]
    store = SupabaseUserProfileStore(_URL, _KEY)

    result = store.ensure(_user("sb-me", "taken@example.com"))

    patches = [c for c in fake.calls if c[0] == "PATCH"]
    assert len(patches) == 2
    assert "email" in patches[0][2] and "email" not in patches[1][2]
    assert result is not None and result["email"] == "old@example.com"
    assert fake.table[0]["email"] == "old@example.com"


def test_ensure_insert_stores_the_normalized_email(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Inserted email is lowercased and trimmed — the form the index stores."""
    fake = _install(monkeypatch, _ScriptedHttp([]))
    store = SupabaseUserProfileStore(_URL, _KEY)

    result = store.ensure(_user("sb-new", "  User@Example.COM "))

    post = next(c for c in fake.calls if c[0] == "POST")
    assert post[2][0]["email"] == "user@example.com"
    assert len(fake.table) == 1 and fake.table[0]["user_id"] == "sb-new"
    assert result is not None and result["email"] == "user@example.com"
    assert _normalize_email("  User@Example.COM ") == "user@example.com"
    assert _normalize_email(None) is None


def test_on_create_fires_only_for_the_insert_that_creates_the_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The onboarding welcome hangs off this hook: once per new account, never
    for a returning user, an email re-key, or the request that lost the insert."""
    created: list[str] = []

    _install(monkeypatch, _ScriptedHttp([]))
    store = SupabaseUserProfileStore(_URL, _KEY)
    store.ensure(_user("sb-new", _EMAIL), on_create=lambda: created.append("new"))
    store.ensure(_user("sb-new", _EMAIL), on_create=lambda: created.append("again"))
    assert created == ["new"]

    _install(monkeypatch, _ScriptedHttp([_row("sb-old", _EMAIL)]))
    store.ensure(_user("sb-rekeyed", _EMAIL), on_create=lambda: created.append("rekey"))

    stale = _row("sb-winner", _EMAIL)
    raced = _install(monkeypatch, _ScriptedHttp([stale]))
    raced.post_statuses = [409]
    raced.email_get_queue = [[], [stale]]
    store.ensure(_user("sb-loser", _EMAIL), on_create=lambda: created.append("race"))

    assert created == ["new"]


def test_avatar_id_for_user_is_a_stable_pool_index() -> None:
    """The first-assignment pick is 1..10 and does not depend on the clock."""
    assert avatar_id_for_user("sb-new") == 6
    assert avatar_id_for_user("sb-new") == avatar_id_for_user("sb-new")
    assert avatar_id_for_user("") == 8
    assert avatar_id_for_user("   ") == 8
    assert avatar_id_for_user("anon") == 8


def test_ensure_writes_avatar_id_once_and_never_replaces_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A profile grows an avatar on create or when the column is empty, then keeps it."""
    fake = _install(monkeypatch, _ScriptedHttp([]))
    store = SupabaseUserProfileStore(_URL, _KEY)

    created = store.ensure(_user("sb-new", _EMAIL))

    assert created is not None and created["avatar_id"] == 6
    assert fake.table[0]["avatar_id"] == 6

    store.ensure(_user("sb-new", _EMAIL))

    updates = [c for c in fake.calls if c[0] == "PATCH"]
    assert updates and all("avatar_id" not in body for _, _, body in updates)
    assert fake.table[0]["avatar_id"] == 6

    fake.table[0]["avatar_id"] = 3
    store.ensure(_user("sb-new", _EMAIL))
    assert fake.table[0]["avatar_id"] == 3

    fake.table[0]["avatar_id"] = None
    before = len([c for c in fake.calls if c[0] == "PATCH"])
    store.ensure(_user("sb-new", _EMAIL))
    assert fake.table[0]["avatar_id"] == 6
    store.ensure(_user("sb-new", _EMAIL))
    followups = [c for c in fake.calls if c[0] == "PATCH"][before + 1 :]
    assert followups and all("avatar_id" not in body for _, _, body in followups)
    assert fake.table[0]["avatar_id"] == 6


def test_set_active_graph_id_patches_last_shape_graph_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _install(monkeypatch, _ScriptedHttp([_row("sb-me", _EMAIL)]))
    store = SupabaseUserProfileStore(_URL, _KEY)

    store.set_active_graph_id("sb-me", "graph-9")

    patch = next(c for c in fake.calls if c[0] == "PATCH")
    assert patch[1] == {"user_id": "eq.sb-me"}
    assert patch[2]["last_shape_graph_id"] == "graph-9"
    assert fake.table[0]["last_shape_graph_id"] == "graph-9"


def test_set_active_graph_id_raises_on_http_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _install(monkeypatch, _ScriptedHttp([_row("sb-me", _EMAIL)]))
    fake.patch_statuses = [500]
    store = SupabaseUserProfileStore(_URL, _KEY)

    with pytest.raises(RuntimeError, match="HTTP 500"):
        store.set_active_graph_id("sb-me", "graph-9")


# ---------------------------------------------------------------------------
# market_data_cache: the rows the control plane writes and every viewer reads.
# ---------------------------------------------------------------------------
_NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)


class _ScriptedCacheTable:
    """PostgREST over market_data_cache: a primary key, upsert only when asked,
    and every response capped at ``max_rows`` like Supabase's max-rows."""

    def __init__(self, max_rows: int = 1000) -> None:
        self.rows: dict[str, dict[str, Any]] = {}
        self.max_rows = max_rows

    def get(self, url: str, *, headers: Any, params: dict, timeout: float) -> _Response:
        if "cache_key" in params:
            row = self.rows.get(params["cache_key"].removeprefix("eq."))
            return _Response(200, [row] if row else [])
        ordered = [self.rows[key] for key in sorted(self.rows)]
        offset = int(params.get("offset", "0"))
        limit = min(int(params.get("limit", str(self.max_rows))), self.max_rows)
        page = ordered[offset : offset + limit]
        return _Response(
            200, [{"cache_key": r["cache_key"], "expires_at": r["expires_at"]} for r in page]
        )

    def post(
        self, url: str, *, headers: Any, params: dict, json: Any, timeout: float
    ) -> _Response:
        upsert = params.get("on_conflict") == "cache_key" and "merge-duplicates" in str(
            headers.get("Prefer")
        )
        rows = json if isinstance(json, list) else [json]
        if not upsert and any(row["cache_key"] in self.rows for row in rows):
            return _Response(409)
        for row in rows:
            self.rows[row["cache_key"]] = dict(row)
        return _Response(201)


def _install_cache_table(
    monkeypatch: pytest.MonkeyPatch, table: _ScriptedCacheTable
) -> SupabaseMarketCacheStore:
    from core import http_pool  # inside the test: module-scope network imports are banned

    monkeypatch.setattr(http_pool, "get", table.get)
    monkeypatch.setattr(http_pool, "post", table.post)
    return SupabaseMarketCacheStore(_URL, _KEY)


def test_supabase_market_cache_refresh_replaces_the_row_instead_of_conflicting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without the upsert, the second refresh 409s and the row never moves."""
    store = _install_cache_table(monkeypatch, _ScriptedCacheTable())

    store.put("explore:feed", CachedPayload({"v": 1}, _NOW, _NOW + timedelta(hours=6)))
    later = _NOW + timedelta(hours=6)
    store.put("explore:feed", CachedPayload({"v": 2}, later, later + timedelta(hours=6)))

    assert store.get("explore:feed") == CachedPayload(
        {"v": 2},
        datetime(2026, 1, 1, 6, tzinfo=timezone.utc),
        datetime(2026, 1, 1, 12, tzinfo=timezone.utc),
    )


# ---------------------------------------------------------------------------
# brainstorm_sessions: summary reads never carry the turns jsonb.
# ---------------------------------------------------------------------------
class _ScriptedRowsClient:
    """The stores' pooled httpx.Client: records each GET, answers fixed rows."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.gets: list[dict[str, str]] = []

    def get(self, url: str, *, headers: Any, params: dict, timeout: float) -> _Response:
        self.gets.append(dict(params))
        return _Response(200, self.rows)


def _script_client(monkeypatch: pytest.MonkeyPatch, store: Any, rows: list[dict]) -> _ScriptedRowsClient:
    store._client.close()
    fake = _ScriptedRowsClient(rows)
    monkeypatch.setattr(store, "_client", fake)
    return fake


def test_brainstorm_session_list_never_downloads_the_messages_column(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = SupabaseBrainstormStore(_URL, _KEY)
    fake = _script_client(
        monkeypatch,
        store,
        [{"session_id": "s-1", "user_id": "sb-me", "graph_id": "g-1", "message_count": 4}],
    )

    sessions = store.list_sessions("sb-me", graph_id="g-1")

    assert [(s.session_id, s.message_count) for s in sessions] == [("s-1", 4)]
    assert fake.gets[0]["select"] == (
        "session_id,user_id,graph_id,title,thesis_preview,message_count,status,"
        "pending_thesis_save,current_thesis,thesis_versions,considered_node_names,"
        "considered_edge_ids,created_at,updated_at"
    )


def test_opening_a_brainstorm_session_reads_its_row_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = SupabaseBrainstormStore(_URL, _KEY)
    fake = _script_client(
        monkeypatch,
        store,
        [
            {
                "session_id": "s-1",
                "user_id": "sb-me",
                "graph_id": "g-1",
                "messages": [
                    {"role": "user", "content": "Will the Fed cut in March?"},
                    {"role": "assistant", "content": "Two paths.", "ui_payload": {"version": 1}},
                    {"role": "system", "content": "never shown"},
                    {"role": "assistant", "content": "   "},
                ],
            }
        ],
    )

    session, messages = store.get_session_with_messages("s-1")

    assert len(fake.gets) == 1
    assert fake.gets[0]["select"].endswith(",updated_at,messages")
    assert session is not None and session.user_id == "sb-me"
    assert messages == [
        {"role": "user", "content": "Will the Fed cut in March?"},
        {"role": "assistant", "content": "Two paths.", "ui_payload": {"version": 1}},
    ]


class _BodyResponse:
    status_code = 200
    content = b"{}"

    def __init__(self, body: Any) -> None:
        self._body = body

    def json(self) -> Any:
        return self._body

    def raise_for_status(self) -> None:
        return None


class _ScriptedSessionsClient:
    """The brainstorm store's pooled client, recording every call in order.

    GETs of sessions answer ``rows`` and of the profile answer ``active_id``;
    a POST answers ``post_body``, or echoes what it was sent (PostgREST's
    ``return=representation``).
    """

    def __init__(
        self,
        rows: list[dict[str, Any]] | None = None,
        *,
        active_id: str | None = None,
        post_body: Any = None,
        patched_rows: list[dict[str, Any]] | None = None,
    ) -> None:
        self.rows = rows or []
        self.active_id = active_id
        self.post_body = post_body
        self.patched_rows = patched_rows or []
        self.calls: list[tuple[str, str, Any]] = []
        # PATCH filters and body apart: they can name the same column.
        self.patches: list[tuple[dict[str, Any], dict[str, Any]]] = []

    def get(self, url: str, *, headers: Any, params: dict, timeout: float) -> _BodyResponse:
        self.calls.append(("GET", url, dict(params)))
        if url.endswith("/user_profiles"):
            return _BodyResponse([{"last_brainstorm_session_id": self.active_id}])
        return _BodyResponse(self.rows)

    def post(self, url: str, *, headers: Any, json: Any, timeout: float) -> _BodyResponse:
        self.calls.append(("POST", url, json))
        return _BodyResponse(self.post_body if self.post_body is not None else json)

    def patch(
        self, url: str, *, headers: Any, params: dict, json: dict, timeout: float
    ) -> _BodyResponse:
        self.calls.append(("PATCH", url, {**params, **json}))
        self.patches.append((dict(params), dict(json)))
        return _BodyResponse(self.patched_rows)

    def delete(self, url: str, *, headers: Any, params: dict, timeout: float) -> _BodyResponse:
        self.calls.append(("DELETE", url, dict(params)))
        return _BodyResponse([])


def _scripted_brainstorm_store(
    monkeypatch: pytest.MonkeyPatch, fake: _ScriptedSessionsClient
) -> SupabaseBrainstormStore:
    import httpx  # inside the test: module-scope network imports are banned

    # The store builds its pooled client in __init__; a real one loads the
    # TLS trust store, which costs more than the rest of the test.
    monkeypatch.setattr(httpx, "Client", lambda **_kwargs: fake)
    return SupabaseBrainstormStore(_URL, _KEY)


def test_concurrent_appends_lost_a_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    """A save read the stored turns and wrote the whole array back, so two
    saves landing together each overwrote the other's turn. It is now one RPC
    that carries only the new turns and appends them under a row lock."""
    fake = _ScriptedSessionsClient(
        post_body={"status": "ok", "version": 4, "folded": 0, "message_count": 6}
    )
    store = _scripted_brainstorm_store(monkeypatch, fake)

    result = store.append_turn(
        "s-1",
        "sb-me",
        [("user", "Fed odds?"), ("assistant", "Priced at 70%.", {"version": 1})],
        expected_version=3,
        considered_node_names=["Fed"],
    )

    assert [(method, url.removeprefix(_URL)) for method, url, _ in fake.calls] == [
        ("POST", "/rest/v1/rpc/append_brainstorm_turn")
    ]
    sent = fake.calls[0][2]
    assert [(m["role"], m["content"], m.get("ui_payload")) for m in sent["p_messages"]] == [
        ("user", "Fed odds?", None),
        ("assistant", "Priced at 70%.", {"version": 1}),
    ]
    assert (sent["p_session_id"], sent["p_expected_version"], sent["p_title"]) == (
        "s-1",
        3,
        "Fed odds?",
    )
    assert sent["p_considered_node_names"] == ["Fed"]
    assert result == AppendResult("ok", version=4, folded=0, message_count=6)


def test_a_turn_that_lost_the_version_race_reports_a_conflict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _ScriptedSessionsClient(post_body={"status": "conflict", "version": 7})
    store = _scripted_brainstorm_store(monkeypatch, fake)

    result = store.append_turn("s-1", "sb-me", [("user", "Fed odds?")], expected_version=3)

    assert result == AppendResult("conflict", version=7)
    assert result.ok is False


def test_a_sixth_brainstorm_session_deleted_the_oldest(monkeypatch: pytest.MonkeyPatch) -> None:
    """A cap of five deleted the least recently used chat, turns and all, when
    a sixth was opened. Every chat is kept now: opening one only inserts it."""
    rows = [
        {"session_id": f"s-{i}", "user_id": "sb-me", "status": "active", "updated_at": f"2026-09-2{i}"}
        for i in range(1, 6)
    ]
    fake = _ScriptedSessionsClient(rows, active_id="s-1")
    store = _scripted_brainstorm_store(monkeypatch, fake)

    created = store.create_session("sb-me", graph_id="g-1")

    assert [(method, url.removeprefix(_URL)) for method, url, _body in fake.calls] == [
        ("POST", "/rest/v1/brainstorm_sessions"),
    ]
    assert created.graph_id == "g-1" and created.status == "active"


def test_a_session_page_asks_postgrest_for_only_its_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _ScriptedSessionsClient([])
    store = _scripted_brainstorm_store(monkeypatch, fake)

    store.list_sessions("sb-me", graph_id="g-1", limit=5)
    store.list_sessions("sb-me", graph_id="g-1", session_id="s-9")

    first, second = (params for _method, _url, params in fake.calls)
    assert (first["limit"], first["order"], "session_id" in first) == ("5", "updated_at.desc", False)
    assert (second["session_id"], "limit" in second) == ("eq.s-9", False)


def test_a_summary_write_applies_only_over_the_summary_it_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A slower summary job must not overwrite a newer summary."""
    fake = _ScriptedSessionsClient()
    store = _scripted_brainstorm_store(monkeypatch, fake)

    assert store.set_summary("s-1", summary="S", covers=12, expected_covers=6) is False
    fake.patched_rows = [{"session_id": "s-1"}]
    assert store.set_summary("s-1", summary="S", covers=12, expected_covers=6) is True

    summary_write = (
        {"session_id": "eq.s-1", "summary_covers": "eq.6"},
        {"summary": "S", "summary_covers": 12},
    )
    assert fake.patches == [summary_write, summary_write]


def test_turns_leave_the_window_only_on_overflow_and_then_six_at_a_time() -> None:
    assert fold_count(13, 2) == 0
    assert fold_count(14, 2) == 6
    assert fold_count(15, 2) == 6
    assert fold_count(10, 12) == 7
    assert fold_count(0, 1) == 0


def test_supabase_market_cache_lists_every_expiry_past_one_response_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A key past row 1000 must not look missing, or the refresher refetches it every tick."""
    table = _ScriptedCacheTable(max_rows=1000)
    store = _install_cache_table(monkeypatch, table)
    expires = _NOW + timedelta(hours=6)
    store.put_many(
        {
            f"market:context:0x{index:04d}:all_time": CachedPayload({}, _NOW, expires)
            for index in range(2050)
        }
    )

    expiries = store.list_expiries()

    assert len(expiries) == 2050
    assert expiries["market:context:0x2049:all_time"] == datetime(
        2026, 1, 1, 6, tzinfo=timezone.utc
    )
