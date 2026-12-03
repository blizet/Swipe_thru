"""Root test configuration.

Everything here is an invariant the fast tier is not allowed to break. Read the
module-level block below before adding an import above it: the order is
load-bearing, not stylistic.
"""
from __future__ import annotations

# ---------------------------------------------------------------------------
# Runs before ANY app import, which is the whole point.
#
# app/core/config.py calls load_dotenv() at import time and
# app/chat/voice/voice_agent.py calls it with override=True. Either one pulls the
# developer's real .env into os.environ, which is why the check-batch auth test
# passed locally and would have silently skipped in CI. Neutralising the function
# is the only fix covering both call sites: app modules do
# `from dotenv import load_dotenv`, binding the attribute at *their* import time,
# which is after this file. Clearing os.environ alone does not work — load_dotenv
# re-reads the file from disk.
# ---------------------------------------------------------------------------
import os

import dotenv

dotenv.load_dotenv = lambda *_args, **_kwargs: False  # type: ignore[assignment]

# Overwrite, not setdefault: a real key exported in the developer's shell must not
# reach a test either.
os.environ.update(
    {
        "OPENAI_API_KEY": "test-openai-key",
        "ANTHROPIC_API_KEY": "test-anthropic-key",
        "GOOGLE_API_KEY": "test-google-key",
        "LLM_API_KEY": "test-llm-key",
        "AZURE_AI_FOUNDRY_API_KEY": "test-azure-key",
        "AZURE_AI_FOUNDRY_ENDPOINT": "https://test.openai.azure.com",
        "ZEP_API_KEY": "",
        "AGENT_ZEP_API_KEY": "",
        "SUPABASE_URL": "",
        "SUPABASE_SERVICE_ROLE_KEY": "",
        "SUPABASE_ANON_KEY": "",
        "SUPABASE_JWT_SECRET": "test-jwt-secret",
        "STRIPE_SECRET_KEY": "",
        "RESEND_API_KEY": "",
        "BL_API_KEY": "",
        "MCP_GATEWAY_TOKEN": "",
        "PREDEXON_API_KEY": "",
        "CONDUENCE_WAKE_AUTH_TOKEN": "test-wake-token",
        "CONDUENCE_MCP_SIGNING_SECRET": "test-mcp-secret",
        # Transport selection is by role; the suite never runs as a sandbox.
        # Both names: POOL_ is current, USER_ is the retired one readers
        # still accept for a pool VM on a previous worker image.
        "POOL_SANDBOX_RUNTIME": "",
        "USER_SANDBOX_RUNTIME": "",
        "CONTROL_PLANE_URL": "",
        # Live trading stays disarmed unless a test arms it explicitly.
        "TRADING_ENV": "paper",
        "TRADING_KILL_SWITCH": "false",
        "LANGSMITH_API_KEY": "",
        "LANGCHAIN_API_KEY": "",
        "LANGSMITH_TRACING": "",
        "LANGCHAIN_TRACING_V2": "",
    }
)

import socket  # noqa: E402
from collections.abc import Iterator  # noqa: E402
from typing import Any  # noqa: E402

import pytest  # noqa: E402

# app/ is a pythonpath root (see pytest.ini), so these are plain imports.
# Deliberately NOT importorskip: a pythonpath regression must be a loud collection
# error, not a green skip. See docs/TESTING.md.
import chat.user_state as user_state  # noqa: E402
import agents.store as store_module  # noqa: E402
import orchestrator.loop.memory as operator_memory  # noqa: E402
from contracts.runtime.time import TimeCapability  # noqa: E402

# One instant for the whole suite. Replaces two unrelated magic epoch constants:
# NOW_MS = 1_800_000_000_000 in test_settlement.py and NOW = 1_000_000_000_000 in
# test_open_book_rendering.py. Neither corresponded to a date anyone could reason
# about.
FROZEN_ISO = "2026-01-01T00:00:00Z"

_LOOPBACK = {"127.0.0.1", "::1", "localhost", ""}


def _is_local(address: Any) -> bool:
    host = address[0] if isinstance(address, tuple) else address
    return isinstance(host, str) and host in _LOOPBACK


# ---------------------------------------------------------------------------
# Invariant 1: no off-box socket outside tests/integration/.
#
# Loopback stays open because anyio emulates socketpair() over 127.0.0.1. A test
# that genuinely needs an off-box endpoint belongs in tests/integration/, which
# CI does not run and which this fixture exempts.
# ---------------------------------------------------------------------------
@pytest.fixture(autouse=True)
def _no_network(request: pytest.FixtureRequest) -> Iterator[None]:
    if "integration" in request.node.nodeid.split("/"):
        yield
        return

    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex
    real_create = socket.create_connection
    real_getaddrinfo = socket.getaddrinfo

    def _blocked(what: str, address: Any) -> RuntimeError:
        return RuntimeError(
            f"{request.node.nodeid} tried to reach the network via "
            f"{what}({address!r}).\n"
            "The fast tier is hermetic. Stub the client, or move the test to "
            "tests/integration/ (which CI does not run). See docs/TESTING.md."
        )

    def connect(self: socket.socket, address: Any, *a: Any, **k: Any) -> Any:
        if getattr(self, "family", None) == getattr(socket, "AF_UNIX", None):
            return real_connect(self, address, *a, **k)
        if _is_local(address):
            return real_connect(self, address, *a, **k)
        raise _blocked("socket.connect", address)

    def connect_ex(self: socket.socket, address: Any, *a: Any, **k: Any) -> Any:
        if _is_local(address):
            return real_connect_ex(self, address, *a, **k)
        raise _blocked("socket.connect_ex", address)

    def create_connection(address: Any, *a: Any, **k: Any) -> Any:
        if _is_local(address):
            return real_create(address, *a, **k)
        raise _blocked("socket.create_connection", address)

    def getaddrinfo(host: Any, port: Any, *a: Any, **k: Any) -> Any:
        if _is_local(host):
            return real_getaddrinfo(host, port, *a, **k)
        raise _blocked("socket.getaddrinfo", host)

    socket.socket.connect = connect  # type: ignore[method-assign]
    socket.socket.connect_ex = connect_ex  # type: ignore[method-assign]
    socket.create_connection = create_connection  # type: ignore[assignment]
    socket.getaddrinfo = getaddrinfo  # type: ignore[assignment]
    try:
        yield
    finally:
        socket.socket.connect = real_connect  # type: ignore[method-assign]
        socket.socket.connect_ex = real_connect_ex  # type: ignore[method-assign]
        socket.create_connection = real_create  # type: ignore[assignment]
        socket.getaddrinfo = real_getaddrinfo  # type: ignore[assignment]


# ---------------------------------------------------------------------------
# Invariant 2: no module-level global survives a test.
#
# store._list_cache is keyed by (id(store), user_id) with a TTL and
# user_state._sessions is a plain dict. Three test files were clearing the former
# by hand and one the latter; the files that forget are the ones that pass in
# isolation and fail in a batch. The operator-memory cache is keyed by Zep user
# id, so a graph one test fetched would otherwise answer the next test's wake.
# ---------------------------------------------------------------------------
@pytest.fixture(autouse=True)
def _reset_process_globals() -> Iterator[None]:
    store_module._list_cache.clear()
    user_state._sessions.clear()
    operator_memory.reset_memory_cache()
    yield
    store_module._list_cache.clear()
    user_state._sessions.clear()
    operator_memory.reset_memory_cache()


# ---------------------------------------------------------------------------
# Invariant 3: a skip is a failure unless it says @pytest.mark.optional.
#
# This catches both shapes — a runtime pytest.skip() and a collection-time
# pytest.importorskip(). The latter is how the tool-catalog contract quietly went
# from 7 passed to 1 skipped when a pythonpath root was dropped.
# ---------------------------------------------------------------------------
_SKIPPED: list[str] = []


@pytest.hookimpl(trylast=True)
def pytest_runtest_logreport(report: pytest.TestReport) -> None:
    if report.skipped and report.when in ("setup", "call"):
        _SKIPPED.append(report.nodeid)


@pytest.hookimpl(trylast=True)
def pytest_collectreport(report: Any) -> None:
    if getattr(report, "skipped", False) and report.nodeid:
        _SKIPPED.append(f"{report.nodeid} (skipped at collection)")


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    allowed = {
        item.nodeid
        for item in session.items
        if item.get_closest_marker("optional") is not None
    }
    unexpected = sorted(set(_SKIPPED) - allowed)
    if not unexpected:
        return
    reporter = session.config.pluginmanager.get_plugin("terminalreporter")
    lines = [
        "",
        "UNEXPECTED SKIPS — a skipped test is not a passing test:",
        *(f"  {nodeid}" for nodeid in unexpected),
        "Fix the cause, or mark it @pytest.mark.optional with a comment saying",
        "why it may legitimately not run. See docs/TESTING.md.",
    ]
    if reporter is not None:
        for line in lines:
            reporter.write_line(line)
    else:  # pragma: no cover - only when -p no:terminal
        print("\n".join(lines))
    session.exitstatus = 1


# ---------------------------------------------------------------------------
# The frozen clock. Reuses the two real seams rather than inventing a third.
# ---------------------------------------------------------------------------
@pytest.fixture
def frozen_time_cap() -> TimeCapability:
    """The `time_cap` a wake carries.

    Replaces the ad-hoc `_TimeCap` dataclass in the live-trading tests, which
    duck-typed only `.iso` and so would not have caught a caller that started
    reading `.epoch_ms`.
    """
    return TimeCapability.from_iso(FROZEN_ISO)


@pytest.fixture
def frozen_clock(monkeypatch: pytest.MonkeyPatch) -> TimeCapability:
    """Wall clock too, for anything reaching core.utc_clock.utc_now()."""
    cap = TimeCapability.from_iso(FROZEN_ISO)
    monkeypatch.setattr("core.utc_clock.utc_now", lambda: cap.utc_now)
    monkeypatch.setattr(
        "contracts.runtime.time.TimeCapability.capture",
        classmethod(lambda cls: cap),
    )
    return cap
