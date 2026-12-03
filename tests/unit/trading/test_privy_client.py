"""The Privy REST transport, and the canonicalization that makes it verifiable.

Privy authorizes a request by ECDSA-P256-signing an RFC 8785 canonicalization of
it. Every way of getting that wrong produces the same bare 401, naming nothing —
so the tests here pin literals rather than behaviour, and deliberately include
the values on which ``json.dumps`` and RFC 8785 disagree. A fixture of ASCII
strings and small integers would pass against a broken implementation.

Privy's own Python client ships ``json.dumps(sort_keys=True, separators=...)``
as its canonicalizer, which is why this module has its own.
"""
from __future__ import annotations

import base64
import json

import pytest

from clients.privy import (
    PrivyClient,
    PrivyError,
    PrivyNotAuthorizedError,
    build_authorization_payload,
    canonicalize,
    load_authorization_key,
    sign_authorization,
    signed_headers,
)

APP_ID = "app-abc"


def _p256_pem() -> str:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    key = ec.generate_private_key(ec.SECP256R1())
    der = key.private_bytes(
        encoding=serialization.Encoding.DER,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    return base64.b64encode(der).decode("ascii")


class _FakeResponse:
    def __init__(self, status_code: int, payload: object) -> None:
        self.status_code = status_code
        self._payload = payload

    def json(self) -> object:
        return self._payload


class _FakeHttp:
    """Captures one request instead of sending it."""

    def __init__(self, response: _FakeResponse) -> None:
        self.response = response
        self.url: str | None = None
        self.body: object = None
        self.headers: dict[str, str] = {}
        self.closed = False

    def post(self, url: str, json: object = None, headers: object = None) -> _FakeResponse:
        self.url = url
        self.body = json
        self.headers = dict(headers or {})
        return self.response

    def close(self) -> None:
        self.closed = True


class TestCanonicalization:
    def test_keys_are_sorted_and_separators_are_tight(self) -> None:
        assert canonicalize({"b": "2", "a": "1"}) == '{"a":"1","b":"2"}'

    def test_non_ascii_is_literal_utf8_not_escaped(self) -> None:
        # RFC 8785 requires literal UTF-8. Python escapes by default, so this is
        # the case that passes every ASCII fixture and then 401s on the first
        # accented market title.
        assert canonicalize({"m": "Erdoğan"}) == '{"m":"Erdoğan"}'
        assert json.dumps({"m": "Erdoğan"}, separators=(",", ":")) != '{"m":"Erdoğan"}'

    @pytest.mark.parametrize("value", [1.0, -0.0, 1e16, float("inf")])
    def test_floats_are_refused_rather_than_serialized(self, value: float) -> None:
        # No float is canonicalization-safe: RFC 8785 mandates ECMAScript number
        # formatting and Python emits repr(). Refusing locally beats a 401.
        with pytest.raises(PrivyError, match="float"):
            canonicalize({"x": value})

    def test_an_integer_above_2_53_is_refused(self) -> None:
        # A Polymarket order carries a 77-digit uint256 token id. RFC 8785 rounds
        # it to a double; Python does not.
        with pytest.raises(PrivyError, match="2\\^53"):
            canonicalize({"tokenId": 2**53})

    def test_small_integers_are_allowed(self) -> None:
        # `version: 1` is an integer in Privy's own payload spec, and every
        # value below 2^53 serializes identically under both rules.
        assert canonicalize({"version": 1}) == '{"version":1}'


class TestAuthorizationPayload:
    def test_the_payload_is_the_exact_documented_shape(self) -> None:
        payload = build_authorization_payload(
            method="post",
            url="https://api.privy.io/v1/wallets/w1/rpc",
            body={"method": "secp256k1_sign"},
            headers=signed_headers(app_id=APP_ID),
        )
        assert canonicalize(payload) == (
            '{"body":{"method":"secp256k1_sign"},'
            '"headers":{"privy-app-id":"app-abc"},'
            '"method":"POST",'
            '"url":"https://api.privy.io/v1/wallets/w1/rpc",'
            '"version":1}'
        )

    def test_the_idempotency_key_is_in_the_payload_only_when_it_is_sent(self) -> None:
        # Present on the wire but absent from the payload (or the reverse) makes
        # the server canonicalize something else. Privy's own client hardcodes
        # this object and so cannot sign an idempotent request at all.
        assert signed_headers(app_id=APP_ID) == {"privy-app-id": APP_ID}
        assert signed_headers(app_id=APP_ID, idempotency_key="k1") == {
            "privy-app-id": APP_ID,
            "privy-idempotency-key": "k1",
        }

    def test_the_request_expiry_is_carried_as_a_string(self) -> None:
        headers = signed_headers(app_id=APP_ID, request_expiry_ms=1773679531000)
        assert headers["privy-request-expiry"] == "1773679531000"

    def test_a_header_outside_the_admissible_three_is_refused(self) -> None:
        with pytest.raises(PrivyError, match="content-type"):
            build_authorization_payload(
                method="POST",
                url="https://api.privy.io/v1/wallets",
                body={},
                headers={"privy-app-id": APP_ID, "content-type": "application/json"},
            )


class TestAuthorizationKey:
    def test_the_dashboard_prefix_is_stripped_before_parsing(self) -> None:
        body = _p256_pem()
        assert load_authorization_key(f"wallet-auth:{body}") is not None

    def test_an_unset_key_fails_closed(self) -> None:
        with pytest.raises(PrivyError, match="not set"):
            load_authorization_key("")

    def test_the_signature_is_base64_der_not_raw_r_s(self) -> None:
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import ec

        raw = _p256_pem()
        key = load_authorization_key(raw)
        payload = build_authorization_payload(
            method="POST",
            url="https://api.privy.io/v1/wallets",
            body={},
            headers=signed_headers(app_id=APP_ID),
        )
        signature = base64.b64decode(sign_authorization(payload, key))
        # DER verifies; a raw 64-byte r||s would not, and is a different length.
        key.public_key().verify(
            signature,
            canonicalize(payload).encode("utf-8"),
            ec.ECDSA(hashes.SHA256()),
        )
        assert signature[0] == 0x30  # DER SEQUENCE
        assert key.curve.name == "secp256r1"


class TestRpc:
    def _client(self, response: _FakeResponse, monkeypatch: pytest.MonkeyPatch) -> tuple[PrivyClient, _FakeHttp]:
        http = _FakeHttp(response)
        monkeypatch.setattr("clients.privy._http_client", lambda _t: http)
        client = PrivyClient(
            app_id=APP_ID,
            app_secret="shh",
            authorization_key=_p256_pem(),
        )
        return client, http

    def test_a_signature_comes_back_and_the_transport_is_closed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        response = _FakeResponse(200, {"data": {"signature": "0xabc", "encoding": "hex"}})
        client, http = self._client(response, monkeypatch)
        assert client.secp256k1_sign("w1", b"\x01" * 32) == "0xabc"
        assert http.closed is True
        assert http.headers["privy-authorization-signature"]
        assert http.headers["privy-idempotency-key"]

    def test_a_digest_that_is_not_32_bytes_is_refused_before_the_call(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Privy's own reference example signs a 4-byte value, so it will not
        # refuse this for us.
        client, http = self._client(_FakeResponse(200, {}), monkeypatch)
        with pytest.raises(PrivyError, match="32-byte"):
            client.secp256k1_sign("w1", b"\x01" * 20)
        assert http.url is None

    def test_zero_correct_authorization_signatures_is_its_own_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Its documented causes are both "not a signer" and "malformed
        # signature", so it gets a distinct type the caller must disambiguate
        # before reporting a revocation.
        response = _FakeResponse(401, {"error": "zero_correct_authorization_signatures"})
        client, _ = self._client(response, monkeypatch)
        with pytest.raises(PrivyNotAuthorizedError):
            client.secp256k1_sign("w1", b"\x01" * 32)

    def test_a_wallet_is_created_without_any_policy_id(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The policy `method` enum has no `secp256k1_sign` and the engine
        # default-denies, so any enumerating policy would refuse every order.
        response = _FakeResponse(200, {"id": "w1", "address": "0x" + "11" * 20})
        client, http = self._client(response, monkeypatch)
        client.create_wallet(owner_id="q1", external_id="sb-user-1")
        assert http.body == {
            "chain_type": "ethereum",
            "owner_id": "q1",
            "external_id": "sb-user-1",
        }

    def test_pooled_signatures_do_not_rebuild_or_close_the_transport(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        http = _FakeHttp(_FakeResponse(200, {"data": {"signature": "0xabc"}}))
        builds = []

        def transport(timeout):
            builds.append(timeout)
            return http

        monkeypatch.setattr("clients.privy._http_client", transport)
        client = PrivyClient(
            app_id=APP_ID, app_secret="shh", authorization_key=_p256_pem(),
            reuse_connections=True, timeout_s=3.0,
        )
        assert builds == []
        assert client.secp256k1_sign("w1", b"\x01" * 32) == "0xabc"
        first_headers = dict(http.headers)
        assert client.secp256k1_sign("w1", b"\x02" * 32) == "0xabc"
        assert builds == [3.0]
        assert http.closed is False
        assert http.headers["privy-idempotency-key"] != first_headers["privy-idempotency-key"]
        assert http.headers["privy-authorization-signature"] != first_headers["privy-authorization-signature"]
        client.close()
        client.close()
        assert http.closed is True
        with pytest.raises(PrivyError, match="closed"):
            client.secp256k1_sign("w1", b"\x03" * 32)
        assert builds == [3.0]

    def test_a_failed_pooled_request_is_not_replayed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls = []

        class BrokenHttp(_FakeHttp):
            def post(self, *args, **kwargs):
                calls.append(args)
                raise OSError("connection lost")

        http = BrokenHttp(_FakeResponse(200, {}))
        monkeypatch.setattr("clients.privy._http_client", lambda _t: http)
        client = PrivyClient(
            app_id=APP_ID, app_secret="shh", authorization_key=_p256_pem(),
            reuse_connections=True,
        )
        try:
            with pytest.raises(PrivyError, match="connection lost"):
                client.secp256k1_sign("w1", b"\x01" * 32)
            assert len(calls) == 1
        finally:
            client.close()
        assert http.closed is True
