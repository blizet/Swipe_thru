"""Fixtures for the orchestrator agent's module tests.

``tests/integration/`` is exempt from the root socket ban because its probes
need real endpoints. This directory is different: every test here is hermetic
and runs in the CI gate, except the ones marked ``live``. So the ban is put
back for everything that is not ``live``.

A ``live`` test runs the real model. It needs ``CONDUENCE_LIVE_EVAL=1`` and
real Azure AI Foundry credentials, read from the repo's ``.env`` (which the
root conftest otherwise keeps out of every test). Without both it skips, and
it is marked ``optional`` so that skip is allowed.
"""
from __future__ import annotations

import os
import socket
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from tests.integration.orchestrator_agent.harness import reset_worker

REPO = Path(__file__).resolve().parents[3]
_LIVE_ENV_KEYS = ("AZURE_AI_FOUNDRY_API_KEY", "AZURE_AI_FOUNDRY_ENDPOINT")
_LOOPBACK = {"127.0.0.1", "::1", "localhost", ""}


def _local(address: Any) -> bool:
    host = address[0] if isinstance(address, tuple) else address
    return isinstance(host, str) and host in _LOOPBACK


@pytest.fixture(autouse=True)
def _hermetic_unless_live(request: pytest.FixtureRequest) -> Iterator[None]:
    if request.node.get_closest_marker("live") is not None:
        yield
        return

    real = (
        socket.socket.connect,
        socket.socket.connect_ex,
        socket.create_connection,
        socket.getaddrinfo,
    )

    def _blocked(what: str, address: Any) -> RuntimeError:
        return RuntimeError(
            f"{request.node.nodeid} tried to reach the network via {what}({address!r}). "
            "Module tests are hermetic; only a test marked `live` may leave the box."
        )

    def connect(self: socket.socket, address: Any, *a: Any, **k: Any) -> Any:
        if getattr(self, "family", None) == getattr(socket, "AF_UNIX", None) or _local(address):
            return real[0](self, address, *a, **k)
        raise _blocked("socket.connect", address)

    def connect_ex(self: socket.socket, address: Any, *a: Any, **k: Any) -> Any:
        if _local(address):
            return real[1](self, address, *a, **k)
        raise _blocked("socket.connect_ex", address)

    def create_connection(address: Any, *a: Any, **k: Any) -> Any:
        if _local(address):
            return real[2](address, *a, **k)
        raise _blocked("socket.create_connection", address)

    def getaddrinfo(host: Any, port: Any, *a: Any, **k: Any) -> Any:
        if _local(host):
            return real[3](host, port, *a, **k)
        raise _blocked("socket.getaddrinfo", host)

    socket.socket.connect = connect  # type: ignore[method-assign]
    socket.socket.connect_ex = connect_ex  # type: ignore[method-assign]
    socket.create_connection = create_connection  # type: ignore[assignment]
    socket.getaddrinfo = getaddrinfo  # type: ignore[assignment]
    try:
        yield
    finally:
        (
            socket.socket.connect,
            socket.socket.connect_ex,
            socket.create_connection,
            socket.getaddrinfo,
        ) = real  # type: ignore[assignment]


@pytest.fixture(autouse=True)
def _fresh_worker() -> Iterator[None]:
    reset_worker()
    yield
    reset_worker()


@pytest.fixture
def live_credentials(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """Real model credentials for a ``live`` test, or a skip saying why not."""
    if os.getenv("CONDUENCE_LIVE_EVAL") != "1":
        pytest.skip("live eval is opt-in: set CONDUENCE_LIVE_EVAL=1")
    from dotenv import dotenv_values

    values = {k: str(v or "") for k, v in dotenv_values(REPO / ".env").items()}
    missing = [k for k in _LIVE_ENV_KEYS if not values.get(k)]
    if missing:
        pytest.skip(f"live eval needs {missing} in .env")
    for key in _LIVE_ENV_KEYS:
        monkeypatch.setenv(key, values[key])
    return {k: values[k] for k in _LIVE_ENV_KEYS}
