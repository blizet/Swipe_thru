"""The legacy wallet withdraw route is retired in favour of the treasury path."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

import api.server as server
from api.auth import AuthedUser


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    async def current_user() -> AuthedUser:
        return AuthedUser(user_id="sb-user", email="trader@example.com")

    monkeypatch.setitem(server.app.dependency_overrides, server.get_current_user, current_user)
    return TestClient(server.app)


def test_the_legacy_wallet_withdraw_route_is_gone(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    # It must not reach the transfer code at all.
    monkeypatch.setattr(
        "trading.wallet_transfer.withdraw_pusd",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not transfer")),
    )
    resp = client.post(
        "/api/user/wallet/withdraw",
        json={"to_address": "0x" + "1" * 40, "amount": "1"},
    )
    assert resp.status_code == 410
    assert "/api/treasury/withdraw" in resp.json()["error"]
