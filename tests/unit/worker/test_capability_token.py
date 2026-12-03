"""The wake's tool grant: what an envelope capability token may add.

The worker always reminits the wake token from the agent's own config. An
envelope token may widen it only when it was minted for THIS agent; a validly
signed token for another agent is someone else's grant and adds nothing.
"""
from __future__ import annotations

import logging
from types import SimpleNamespace

import pytest

import worker
from contracts.security.capability_tokens import mint_capability_token, verify_capability_token


@pytest.fixture(autouse=True)
def _signing_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CONDUENCE_MCP_SIGNING_SECRET", "test-secret-for-capability-tokens-0001")


def _config(agent_id: str = "agent-a", tools: tuple[str, ...] = ("get_market_snapshot",)):
    return SimpleNamespace(agent_id=agent_id, tool_catalog=list(tools))


def _granted(token: str) -> tuple[str, set[str]]:
    verified = verify_capability_token(token)
    assert verified is not None
    return verified


def test_the_wake_token_is_minted_for_the_agent_from_its_own_catalog() -> None:
    envelope: dict = {}
    token = worker._ensure_capability_token(envelope, _config())

    agent, tools = _granted(token)
    assert agent == "agent-a"
    # Its own catalog, plus the two tools every wake needs.
    assert tools == {"get_market_snapshot", "find_markets", "get_market_snapshots"}
    assert envelope["capability_token"] == token


def test_an_envelope_token_for_this_agent_may_add_tools() -> None:
    envelope = {
        "capability_token": mint_capability_token(agent_id="agent-a", tool_catalog=["websearch"])
    }
    _agent, tools = _granted(worker._ensure_capability_token(envelope, _config()))
    assert "websearch" in tools


def test_an_envelope_token_for_another_agent_adds_nothing_and_is_logged(caplog) -> None:
    envelope = {
        "capability_token": mint_capability_token(
            agent_id="agent-b", tool_catalog=["websearch", "get_wallet_overview"]
        )
    }
    with caplog.at_level(logging.WARNING, logger=worker.logger.name):
        agent, tools = _granted(worker._ensure_capability_token(envelope, _config()))

    assert agent == "agent-a"
    assert "websearch" not in tools and "get_wallet_overview" not in tools
    assert any("not agent-a" in r.getMessage() for r in caplog.records)


def test_a_forged_envelope_token_adds_nothing() -> None:
    envelope = {"capability_token": "not-a-real-token"}
    _agent, tools = _granted(worker._ensure_capability_token(envelope, _config()))
    assert tools == {"get_market_snapshot", "find_markets", "get_market_snapshots"}
