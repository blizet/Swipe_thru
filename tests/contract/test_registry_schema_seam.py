"""``agent_registry``'s schema and the code that writes it, asserting each other.

Both halves of this file are anchored to one incident. ``agent_registry`` is a
dual write — ``config`` jsonb is the source of truth, the other columns are
mirrors — and two of the mirrors went wrong in ways nothing failed on:

* The ``llm_provider`` CHECK listed ``anthropic`` and omitted ``deepseek``,
  while ``PROVIDER_GROUPS`` in ``app/core/model_catalog.py`` says the opposite
  (``anthropic`` is an alias that normalizes to ``openai``). Every DeepSeek
  agent's PATCH was rejected, the caller logged a warning, and the row kept
  naming the model the agent was created with.
* Three columns — ``objective``, ``threshold``, ``sandbox_url`` — were written
  by nobody, read by nobody, or both, so an operator reading the table could
  not tell an empty cell from a broken one.

The first test pins the enum against the catalog. The second drives the real
writers and pins their payload keys against the real DDL, which is the half
that breaks loudest: PostgREST answers 400 for an undeclared column and
``SupabaseAgentStore.upsert`` then silently falls back to a config-only write,
so one dropped column stops *every* promoted column from being written.
"""
from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

REPO = Path(__file__).resolve().parents[2]
MIGRATIONS = REPO / "supabase" / "migrations"

_TABLE = re.compile(
    r"create table (?:if not exists )?public\.(agent_registry|agent_configs|brainstorm_sessions)"
    r" \((.*?)\n\);",
    re.S | re.I,
)
_COLUMN = re.compile(r'^ +"?([a-z_][a-z_0-9]*)"?[ \t]+')
_PROVIDER_ENUM = re.compile(
    r"llm_provider\s+in\s*\(([^)]*)\)"
    r"|llm_provider\s*=\s*ANY\s*\(\s*ARRAY\s*\[([^\]]*)\]",
    re.I,
)
_ALTER = re.compile(
    r"alter table public\.(agent_registry|agent_configs|brainstorm_sessions)\b(?P<body>.*?);",
    re.S | re.I,
)
_PROFILE_TABLE = re.compile(
    r"create table (?:if not exists )?public\.user_profiles \((.*?)\n\);", re.S | re.I
)
_PROFILE_ALTER = re.compile(
    r"alter table public\.user_profiles\b(?P<body>.*?);", re.S | re.I
)
_CREATE_TABLE = re.compile(r"create table (?:if not exists )?public\.([a-z_]+)\b", re.I)
_NOT_COLUMNS = {"constraint", "primary", "unique", "check", "foreign"}


def _migrations() -> list[Path]:
    paths = sorted(MIGRATIONS.glob("*.sql"))
    assert paths, f"no migrations under {MIGRATIONS}"
    return paths


def _dropped_columns(sql: str, table: str) -> set[str]:
    dropped: set[str] = set()
    for match in _ALTER.finditer(sql):
        if match.group(1) != table:
            continue
        body = match.group(2) or ""
        for drop in re.finditer(r"drop column (?:if exists )?([a-z_]+)", body):
            dropped.add(drop.group(1))
    return dropped


def _agent_registry_columns() -> set[str]:
    columns: set[str] = set()
    found = False
    for path in _migrations():
        text = path.read_text(encoding="utf-8")
        if any(match.group(1).lower() == "agent_registry" for match in _CREATE_TABLE.finditer(text)):
            found = True
        columns |= _table_columns(text, "agent_registry")
        columns -= _dropped_columns(text, "agent_registry")
    assert found, "no migration in supabase/migrations declares agent_registry"
    assert "status" in columns, f"parsed columns look wrong: {sorted(columns)}"
    return columns


def _table_columns(sql: str, table: str) -> set[str]:
    columns: set[str] = set()
    for match in _TABLE.finditer(sql):
        if match.group(1) != table:
            continue
        columns.update(_declared_columns_in(match.group(2)))
    # Compat migrations extend the v2 tables with ALTER ... ADD COLUMN; those
    # columns are SQL-declared too and must count.
    for match in _ALTER.finditer(sql):
        if match.group(1) != table:
            continue
        body = match.group(2) or ""
        for add in re.finditer(r"add column (?:if not exists )?([a-z_]+)", body):
            columns.add(add.group(1))
        for drop in re.finditer(r"drop column (?:if exists )?([a-z_]+)", body):
            columns.discard(drop.group(1))
    return columns


def _declared_columns_in(body: str) -> set[str]:
    columns = set()
    for line in body.splitlines():
        match = _COLUMN.match(line)
        if match and match.group(1) != "constraint":
            columns.add(match.group(1))
    return columns


def _agent_configs_columns() -> set[str]:
    columns: set[str] = set()
    found = False
    for path in _migrations():
        text = path.read_text(encoding="utf-8")
        if path.name == "20260718180000_initial_migration.sql":
            # The legacy config table (agent_id PK) is superseded by the v2
            # rebuild; its columns are not what the writer validates against.
            continue
        if any(match.group(1).lower() == "agent_configs" for match in _CREATE_TABLE.finditer(text)):
            found = True
        columns |= _table_columns(text, "agent_configs")
    assert found, "no migration in supabase/migrations declares agent_configs"
    return columns


def _user_profile_columns() -> set[str]:
    columns: set[str] = set()
    found = False
    for path in _migrations():
        text = path.read_text(encoding="utf-8")
        for match in _PROFILE_TABLE.finditer(text):
            found = True
            columns.update(_declared_columns_in(match.group(1)))
        for match in _PROFILE_ALTER.finditer(text):
            body = match.group("body") or ""
            for add in re.finditer(r"add column (?:if not exists )?([a-z_]+)", body, re.I):
                columns.add(add.group(1))
            for drop in re.finditer(r"drop column (?:if exists )?([a-z_]+)", body, re.I):
                columns.discard(drop.group(1))
    assert found, "no migration in supabase/migrations declares user_profiles"
    return columns


def test_llm_provider_check_lists_exactly_the_catalog_provider_groups() -> None:
    """Every provider the app can store must be a provider the column accepts."""
    from core.model_catalog import PROVIDER_GROUPS

    expected = set(PROVIDER_GROUPS)
    declared: set[str] | None = None
    for path in _migrations():
        for match in _PROVIDER_ENUM.finditer(path.read_text(encoding="utf-8")):
            declared = set(re.findall(r"'([^']+)'", match.group(1) or match.group(2) or ""))
    assert declared is not None, "no migration constrains agent_registry.llm_provider"
    assert declared == expected, (
        "the final agent_registry.llm_provider constraint must match "
        f"PROVIDER_GROUPS: {sorted(declared)} != {sorted(expected)}"
    )


def test_agent_models_name_the_provider_the_catalog_assigns() -> None:
    """Every selectable agent model must use its catalog provider group."""
    from contracts.agent.model_profiles import AGENT_MODELS
    from core.model_catalog import provider_group_for_model

    for model, binding in AGENT_MODELS.items():
        assert binding.provider == provider_group_for_model(binding.model), (
            f"packages/contracts/src/contracts/agent/model_profiles.py binds "
            f"{model!r} under {binding.provider!r}, but app/core/model_catalog.py "
            f"groups it as {provider_group_for_model(binding.model)!r}."
        )


class _Recorder:
    """Stands in for the shared httpx client and keeps every payload row."""

    def __init__(self) -> None:
        self.keys: set[str] = set()
        self.keys_by_url: dict[str, set[str]] = {}
        self.rows: list[dict[str, Any]] = []

    def _record(self, url: str = "", *_args, **kwargs):
        payload = kwargs.get("json")
        rows = payload if isinstance(payload, list) else [payload]
        url_keys = self.keys_by_url.setdefault(str(url or ""), set())
        for row in rows:
            if isinstance(row, dict):
                self.keys.update(row)
                url_keys.update(row)
                self.rows.append(row)
        return SimpleNamespace(
            status_code=201,
            content=b"[{}]",
            text="[{}]",
            json=lambda: [{}],
            raise_for_status=lambda: None,
        )

    get = post = patch = delete = _record


def _registry_payload_keys() -> set[str]:
    """Drive every writer that PATCHes or POSTs an agent_registry row.

    Only POSTs to the agent_registry endpoint count: since the v2 split, the
    typed mirror columns live on agent_configs and the blob carries ``config``.
    """
    from agents.config import AgentConfig
    from agents.store import SupabaseAgentStore
    import agents.store as store_module

    recorder = _Recorder()

    agent_store = SupabaseAgentStore("https://registry.invalid", "service-key")
    original = store_module.http_pool
    store_module.http_pool = recorder
    try:
        agent_store.upsert(
            AgentConfig(
                user_id="schema-user",
                agent_id="agent-schema",
                name="SchemaBot",
                tool_catalog=["find_markets"],
                llm_provider="deepseek",
                model="DeepSeek-V4-Pro",
            )
        )
    finally:
        store_module.http_pool = original

    keys: set[str] = set()
    for url, url_keys in recorder.keys_by_url.items():
        if "/agent_registry" in url:
            keys.update(url_keys)
    return {key for key in keys if key != "config"}


def _agent_configs_payload_keys() -> set[str]:
    """Every column the agent_configs writer sends, split from the registry row."""
    from agents.config import AgentConfig
    from agents.store import SupabaseAgentStore
    import agents.store as store_module

    recorder = _Recorder()

    agent_store = SupabaseAgentStore("https://registry.invalid", "service-key")
    original = store_module.http_pool
    store_module.http_pool = recorder
    try:
        agent_store.upsert(
            AgentConfig(
                user_id="schema-user",
                agent_id="agent-schema",
                name="SchemaBot",
                user_prompt="mandate text",
                tool_catalog=["find_markets"],
                enabled_triggers=["t1"],
            )
        )
    finally:
        store_module.http_pool = original

    keys: set[str] = set()
    for url, url_keys in recorder.keys_by_url.items():
        if "/agent_configs" in url:
            keys.update(url_keys)
    return {key for key in keys if key != "config"}


def _profile_wallet_payload_keys() -> tuple[set[str], set[str]]:
    """Drive the trading writer and capture its table and column contract."""
    from agents.store import SupabaseAgentStore
    import agents.store as store_module

    recorder = _Recorder()
    agent_store = SupabaseAgentStore("https://registry.invalid", "service-key")
    original = store_module.http_pool
    store_module.http_pool = recorder
    try:
        agent_store.upsert_user_wallet(
            "schema-user",
            {
                "privy_wallet_id": "privy-wallet",
                "owner_quorum_id": "owner-quorum",
                "signer_address": "0xsigner",
                "wallet_address": "0xdeposit",
                "withdraw_to": "0xwithdraw",
            },
        )
    finally:
        store_module.http_pool = original

    profile_keys: set[str] = set()
    wallet_urls: set[str] = set()
    for url, keys in recorder.keys_by_url.items():
        if "/user_profiles" in url:
            profile_keys.update(keys)
        if "/user_wallets" in url:
            wallet_urls.add(url)
    return profile_keys, wallet_urls


def test_registry_writers_only_send_columns_the_schema_declares() -> None:
    """A write to a column the DDL dropped takes the whole row payload with it."""
    columns = _agent_registry_columns()
    sent = _registry_payload_keys()
    assert sent, "no writer payload was captured"
    undeclared = sorted(sent - columns)
    assert not undeclared, (
        "app/agents/store.py writes agent_registry columns "
        f"supabase/migrations does not declare: {undeclared}. PostgREST "
        "answers 400, and SupabaseAgentStore.upsert then falls back to a "
        "config-only write — so one undeclared column stops every promoted "
        "column from being written, silently."
    )


def test_agent_registry_graph_id_is_dropped_and_unwritten() -> None:
    """Library graphs live on agent_configs.graph_ids, not a registry FK."""
    columns = _agent_registry_columns()
    sent = _registry_payload_keys()
    assert "graph_id" not in columns
    assert "graph_id" not in sent


def test_agent_configs_writers_only_send_columns_the_schema_declares() -> None:
    """The v2 agent_configs row (mirrors + config blob) stays inside its DDL."""
    columns = _agent_configs_columns()
    sent = _agent_configs_payload_keys()
    assert sent, "no agent_configs writer payload was captured"
    undeclared = sorted(sent - columns)
    assert not undeclared, (
        "app/agents/store.py writes agent_configs columns "
        f"supabase/migrations does not declare: {undeclared}. PostgREST "
        "answers 400 and the fallback config-only write silently drops every "
        "typed mirror on that row."
    )


def test_trading_wallet_writer_uses_only_profile_columns() -> None:
    """Agrees: profile DDL and the trading-state writer name the same fields."""
    columns = _user_profile_columns()
    sent, wallet_urls = _profile_wallet_payload_keys()
    assert sent, "no user_profiles payload was captured"
    assert not wallet_urls, (
        "app/agents/store.py still sends trading state to user_wallets: "
        f"{sorted(wallet_urls)}"
    )
    undeclared = sorted(sent - columns)
    assert not undeclared, (
        "app/agents/store.py writes user_profiles columns "
        f"supabase/migrations does not declare: {undeclared}"
    )
    from agents.store import _WALLET_COLUMNS

    unselectable = sorted(set(_WALLET_COLUMNS) - columns)
    assert not unselectable, (
        "app/agents/store.py load_user_wallet selects user_profiles columns "
        f"supabase/migrations does not declare: {unselectable}"
    )


def test_agent_config_link_does_not_keep_the_old_uuid_type() -> None:
    """The text registry ID and config link stay comparable in Postgres."""
    sql = "\n".join(path.read_text(encoding="utf-8") for path in _migrations())
    for table in ("agent_registry", "agent_configs"):
        body = re.search(
            rf"create table (?:if not exists )?public\.{table} \((.*?)\n\);",
            sql,
            re.I | re.S,
        )
        assert body, f"supabase/migrations does not declare {table}"
        assert re.search(r"^\s*agent_id\s+text\b", body.group(1), re.I | re.M), (
            f"{table}.agent_id must be text so the registry id and the config "
            "link stay comparable"
        )


def test_the_full_config_goes_to_the_agent_configs_table() -> None:
    """agent_registry has no config column anymore; the blob lives beside it."""
    from agents.config import AgentConfig
    from agents.store import SupabaseAgentStore
    import agents.store as store_module

    recorder = _Recorder()
    agent_store = SupabaseAgentStore("https://registry.invalid", "service-key")
    original = store_module.http_pool
    store_module.http_pool = recorder
    try:
        agent_store.upsert(
            AgentConfig(
                user_id="schema-user",
                agent_id="agent-config-table",
                name="ConfigBot",
                user_prompt="mandate text",
                tool_catalog=["find_markets"],
                enabled_triggers=["t1"],
            )
        )
    finally:
        store_module.http_pool = original

    for row in recorder.rows:
        if row.get("agent_id") == "agent-config-table" and "config" in row:
            assert isinstance(row["config"], dict)
            assert row["config"].get("user_prompt") == "mandate text"
            break
    else:
        raise AssertionError("no agent_configs payload carried the config blob")


def test_agent_complexity_round_trips_through_registry_config() -> None:
    """Agrees: AgentConfig.to_dict and AgentConfig.from_dict retain the profile."""
    from agents.config import AgentConfig

    saved = AgentConfig(
        user_id="schema-user",
        agent_id="agent-complexity",
        name="ProfileBot",
        llm_complexity="high",
    ).to_dict()

    restored = AgentConfig.from_dict(saved)

    assert restored.llm_complexity == "high", (
        "AgentConfig.to_dict and AgentConfig.from_dict must agree on llm_complexity"
    )


def test_position_opening_context_round_trips_through_the_position_dto() -> None:
    """Agrees: SimulatedPosition.to_dict and from_dict retain book context."""
    from contracts.runtime.position import SimulatedPosition

    saved = SimulatedPosition(
        user_id="schema-user",
        agent_id="agent-opening-context",
        condition_id="0xopening",
        entry_event_headline="Iceland referendum talks collapse",
        current_conviction=0.72,
    ).to_dict()

    restored = SimulatedPosition.from_dict(saved)

    assert restored.entry_event_headline == "Iceland referendum talks collapse", (
        "SimulatedPosition.to_dict and from_dict must agree on entry_event_headline"
    )
    assert restored.current_conviction == 0.72, (
        "SimulatedPosition.to_dict and from_dict must agree on current_conviction"
    )


def test_sandbox_pool_registry_is_not_in_the_schema() -> None:
    """Fleet placement lives in dispatcher memory, so the pool tables stay gone."""
    sql = "\n".join(path.read_text(encoding="utf-8") for path in _migrations()).lower()
    assert "public.sandbox_pool_slots" not in sql
    assert not re.search(r"public\.sandbox_pool\b", sql)
    assert "public.pool_slot_is_held" not in sql


def test_agents_render_no_sandbox_or_lifecycle_surface_at_all() -> None:
    """The pooled agent row names neither a VM nor a lifecycle state machine:
    the API dict, the registry dict, and the DDL must agree on that."""
    from agents.config import AgentConfig

    api = AgentConfig(
        user_id="schema-user",
        agent_id="agent-surface",
        name="SurfaceBot",
        tool_catalog=["find_markets"],
    ).to_api_dict()
    for banned in (
        "specialization",
        "lifecycle_state",
        "lifecycle_reason",
        "sandbox_id",
        "sandbox_name",
        "sandbox_status",
        "system_prompt",
        "enabled_tools",
        "tool_access",
        "image_version",
    ):
        assert banned not in api, f"to_api_dict still carries {banned}"

    columns = _agent_registry_columns()
    for banned in (
        "specialization",
        "lifecycle_state",
        "lifecycle_reason",
        "lifecycle_epoch",
        "sandbox_id",
        "sandbox_name",
        "sandbox_status",
        "sandbox_last_error",
        "image_version",
        "wake_port",
        "config",
        "enabled_tools",
        "tool_access",
        "graph_id",
    ):
        assert banned not in columns, f"agent_registry DDL still declares {banned}"


def test_market_data_lease_rpc_sends_exactly_the_arguments_the_migration_declares(
    monkeypatch: Any,
) -> None:
    """PostgREST 404s an RPC whose argument names differ, so no replica would
    ever hold the refresh lease and the Explore data would never refresh."""
    from datetime import timedelta

    from core import http_pool  # inside the test: module-scope network imports are banned

    from storage.market_cache import SupabaseMarketCacheStore

    sent: dict[str, Any] = {}

    class _Held:
        status_code = 200

        def raise_for_status(self) -> None:
            return None

        def json(self) -> bool:
            return True

    def post(url: str, *, headers: Any, json: Any, timeout: float) -> _Held:
        sent.update(url=url, json=json)
        return _Held()

    monkeypatch.setattr(http_pool, "post", post)
    held = SupabaseMarketCacheStore("https://project.example.supabase.co", "key").claim_lease(
        "market-refresh", "replica-1", timedelta(minutes=15)
    )

    signatures = [
        match.group(1)
        for path in _migrations()
        for match in re.finditer(
            r"create (?:or replace )?function public\.claim_market_data_lease\((.*?)\)\s*returns",
            path.read_text(encoding="utf-8"),
            re.S | re.I,
        )
    ]
    assert signatures, "no migration in supabase/migrations declares claim_market_data_lease"
    declared = set(re.findall(r"\b(p_[a-z_]+)\b", signatures[-1]))
    assert held is True
    assert sent["url"].endswith("/rest/v1/rpc/claim_market_data_lease")
    assert set(sent["json"]) == declared, (
        f"storage.market_cache.SupabaseMarketCacheStore.claim_lease sends "
        f"{sorted(sent['json'])}; supabase/migrations claim_market_data_lease declares "
        f"{sorted(declared)}"
    )


def _brainstorm_session_columns() -> set[str]:
    columns: set[str] = set()
    for path in _migrations():
        columns |= _table_columns(path.read_text(encoding="utf-8"), "brainstorm_sessions")
    assert "messages" in columns, f"parsed brainstorm_sessions columns look wrong: {sorted(columns)}"
    return columns


def test_brainstorm_turn_rpc_sends_exactly_the_arguments_the_migration_declares(
    monkeypatch: Any,
) -> None:
    """PostgREST 404s an RPC whose argument names differ, and every Brainstorm
    turn saves through this one call."""
    from storage.brainstorm_store import SupabaseBrainstormStore

    sent: dict[str, Any] = {}

    class _Saved:
        status_code = 200
        content = b"{}"

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, Any]:
            return {"status": "ok", "version": 1, "folded": 0, "message_count": 1}

    class _Client:
        def post(self, url: str, *, headers: Any, json: Any, timeout: float) -> _Saved:
            sent.update(url=url, json=json)
            return _Saved()

    import httpx  # inside the test: module-scope network imports are banned

    monkeypatch.setattr(httpx, "Client", lambda **_kwargs: _Client())
    store = SupabaseBrainstormStore("https://project.example.supabase.co", "key")
    store.append_turn("s-1", "sb-me", [("user", "Fed odds?")], expected_version=0)

    sql = "\n".join(path.read_text(encoding="utf-8") for path in _migrations())
    signature = re.search(
        r"create (?:or replace )?function public\.append_brainstorm_turn\((.*?)\)\s*returns",
        sql,
        re.S | re.I,
    )
    assert signature, "no migration in supabase/migrations declares append_brainstorm_turn"
    params = set(re.findall(r"\b(p_[a-z_]+)\b", signature.group(1)))
    assert sent["url"].endswith("/rest/v1/rpc/append_brainstorm_turn")
    assert set(sent["json"]) == params, (
        f"storage.brainstorm_store.SupabaseBrainstormStore.append_turn sends "
        f"{sorted(sent['json'])}; supabase/migrations append_brainstorm_turn declares "
        f"{sorted(params)}"
    )


def test_brainstorm_session_reads_select_only_columns_the_schema_declares() -> None:
    """PostgREST 400s a select naming an undeclared column, and every session
    read (the list, opening a chat, a turn without its signed state) uses it."""
    from storage.brainstorm_store import _SESSION_COLUMNS

    selected = set(_SESSION_COLUMNS.split(","))
    undeclared = selected - _brainstorm_session_columns()
    assert not undeclared, (
        f"storage.brainstorm_store._SESSION_COLUMNS selects {sorted(undeclared)}, which "
        f"supabase/migrations never adds to brainstorm_sessions"
    )


def test_the_brainstorm_turn_window_is_the_one_append_brainstorm_turn_applies() -> None:
    """The SQL folds the stored turns; the local store and the signed session
    copy must agree on how many a session keeps, or a copy is refused or trimmed."""
    from chat.brainstorm.session_state import MAX_MESSAGES
    from storage.brainstorm_store import FOLD_BLOCK, MAX_SESSION_MESSAGES

    sql = "\n".join(path.read_text(encoding="utf-8") for path in _migrations())
    assert MAX_MESSAGES == MAX_SESSION_MESSAGES, (
        f"chat.brainstorm.session_state.MAX_MESSAGES is {MAX_MESSAGES}; "
        f"storage.brainstorm_store.MAX_SESSION_MESSAGES is {MAX_SESSION_MESSAGES}"
    )
    for clause in (
        f"jsonb_array_length(messages) <= {MAX_SESSION_MESSAGES}",
        f"if total > {MAX_SESSION_MESSAGES} then",
        f"greatest(total - {MAX_SESSION_MESSAGES}, {FOLD_BLOCK})",
    ):
        assert clause in sql, (
            f"storage.brainstorm_store keeps {MAX_SESSION_MESSAGES} turns and folds "
            f"{FOLD_BLOCK} at a time; supabase/migrations lacks {clause!r}"
        )


_TREASURY_TABLE = re.compile(
    r"create table (?:if not exists )?public\.(treasury_accounts|fund_movements) \((.*?)\n\);",
    re.S | re.I,
)


def _treasury_columns() -> dict[str, set[str]]:
    columns: dict[str, set[str]] = {}
    for path in _migrations():
        for match in _TREASURY_TABLE.finditer(path.read_text(encoding="utf-8")):
            columns.setdefault(match.group(1), set()).update(_declared_columns_in(match.group(2)))
    assert {"treasury_accounts", "fund_movements"} <= set(columns), (
        "no migration in supabase/migrations declares the treasury tables"
    )
    return columns


def _treasury_calls(monkeypatch: Any) -> dict[str, set[str]]:
    """Drive every SupabaseTreasuryStore write and keep the keys sent per URL."""
    from core import http_pool  # inside the test: module-scope network imports are banned

    from treasury import ledger
    from treasury.movements import FundMovement
    from treasury.store import SupabaseTreasuryStore

    sent: dict[str, set[str]] = {}

    def record(url: str, *, json: Any = None, **_kwargs: Any) -> Any:
        rows = json if isinstance(json, list) else [json]
        keys = sent.setdefault(url.split("/rest/v1/", 1)[-1], set())
        for row in rows:
            if isinstance(row, dict):
                keys.update(row)
        body: Any = {"inserted": True, "placed": True} if "/rpc/" in url else [{}]
        if url.endswith(("transition_movement", "settle_movement", "release_hold")):
            body = True
        return SimpleNamespace(status_code=200, json=lambda: body, raise_for_status=lambda: None)

    monkeypatch.setattr(http_pool, "post", record)
    monkeypatch.setattr(http_pool, "patch", record)
    store = SupabaseTreasuryStore("https://project.example.supabase.co", "key")
    account = ledger.user_account("schema-user", "polymarket")
    store.ensure_account(account, venue="polymarket", owner_kind="user", user_id="schema-user", address="addr")
    store.record_sync(account, 1)
    store.block_account(account, "drift")
    store.create_movement(
        FundMovement(movement_id="m1", user_id="schema-user", kind="withdrawal", venue="polymarket", valid_until=7)
    )
    posting = ledger.deposit(
        user_id="schema-user", venue="polymarket", micros=1, posting_id="p1", expected_version=0
    )
    store.post(posting)
    store.place_hold(hold_id="h1", account_id=account, micros=1, reason="withdrawal")
    store.release_hold("h1")
    store.transition_movement("m1", ["pending"], "signed", {"tx_id": "t", "valid_until": 7})
    store.settle_movement("m1", ["submitted"], "confirmed", {}, posting, "")
    return sent


def test_treasury_rpcs_send_exactly_the_arguments_the_migration_declares(monkeypatch: Any) -> None:
    """PostgREST 404s an RPC whose argument names differ, so a renamed argument
    would stop every deposit credit and every withdrawal at once."""
    sent = _treasury_calls(monkeypatch)
    sql = "\n".join(path.read_text(encoding="utf-8") for path in _migrations())
    rpcs = {url.split("rpc/", 1)[1]: keys for url, keys in sent.items() if url.startswith("rpc/")}
    assert set(rpcs) == {
        "treasury_post",
        "treasury_place_hold",
        "treasury_release_hold",
        "treasury_transition_movement",
        "treasury_settle_movement",
    }
    for name, keys in rpcs.items():
        signature = re.search(
            rf"create (?:or replace )?function public\.{name}\((.*?)\)\s*returns",
            sql,
            re.S | re.I,
        )
        assert signature, f"no migration in supabase/migrations declares {name}"
        declared = set(re.findall(r"\b(p_[a-z_]+)\b", signature.group(1)))
        assert keys == declared, (
            f"app/treasury/store.py SupabaseTreasuryStore sends {sorted(keys)} to {name}; "
            f"supabase/migrations declares {sorted(declared)}"
        )


def test_treasury_writers_send_only_columns_the_migration_declares(monkeypatch: Any) -> None:
    """PostgREST 400s a write naming an undeclared column."""
    sent = _treasury_calls(monkeypatch)
    columns = _treasury_columns()
    for table in ("treasury_accounts", "fund_movements"):
        undeclared = sorted(sent.get(table, set()) - columns[table])
        assert sent.get(table), f"no {table} write was captured"
        assert not undeclared, (
            f"app/treasury/store.py writes {table} columns supabase/migrations "
            f"does not declare: {undeclared}"
        )


def test_submission_and_claim_writers_agree_with_the_migration(monkeypatch: Any) -> None:
    from contextlib import contextmanager
    from fleet.route_store import SupabaseRouteStore

    captured = []

    class Client:
        def send(self, url, **kw):
            captured.append((url.rsplit('/', 1)[-1], kw))
            return SimpleNamespace(status_code=200, json=lambda: [kw.get('json') or {}])
        post = send
        patch = send

    @contextmanager
    def http(self, timeout):
        yield Client()

    monkeypatch.setattr(SupabaseRouteStore, '_http', http)
    store = SupabaseRouteStore.__new__(SupabaseRouteStore)
    store._base, store._headers = 'https://example.test', {}
    assert store.begin_order_submission('k1', user_id='u1', agent_id='a1', request={'size': '10'})
    store.record_order_submission('k1', {'exchange_order_id': 'x1'})
    store.claim_order_commit('k1')
    store.mark_order_commit_attempt('k1', lease_token='owner-1', error='retry')
    store.mark_order_commit_complete('k1', lease_token='owner-1')

    sql = '\n'.join(path.read_text(encoding='utf-8') for path in _migrations())
    for table, call in captured:
        declaration = re.search(r'CREATE TABLE public\.' + table + r' \((.*?)\n\);', sql, re.S | re.I)
        assert declaration, f'supabase/migrations must declare fleet.route_store table {table}'
        columns = _declared_columns_in(declaration.group(1))
        alters = re.findall(r'ALTER TABLE public\.' + table + r'\b(.*?);', sql, re.S | re.I)
        for alter in alters:
            columns.update(re.findall(r'ADD COLUMN ([a-z_]+)', alter, re.I))
        assert set(call['json']) <= columns, (
            f'fleet.route_store writes {table} fields absent from supabase/migrations'
        )
    assert 'resolution=ignore-duplicates' in captured[0][1]['headers']['Prefer'], (
        'fleet.route_store and the order_submissions primary key must agree on insert-only claims'
    )
    for _, finish in captured[-2:]:
        assert finish['params']['lease_token'] == 'eq.owner-1', (
            'fleet.route_store must fence completions with the migration lease_token column'
        )
