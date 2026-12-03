"""Privy REST transport for agent wallet signing.

Conduence holds no private keys. A wallet's key material is generated inside
Privy's TEE and never leaves it; this module is the only place that talks to
Privy, and it exists because the official Python client cannot serve this
codebase:

- ``AsyncPrivyAPI.__init__`` accepts no ``authorization_key`` and there is no
  async signing transport, so it silently omits ``privy-authorization-signature``
  and fails against any wallet with an owner or a signer.
- Its bundled canonicalizer is ``json.dumps(sort_keys=True, separators=...)``,
  which is *not* RFC 8785, and its signer hardcodes the signed ``headers`` object
  to ``{"privy-app-id": ...}`` — so it mis-signs any request carrying an
  idempotency key, which is every order we place.

Both failures surface as a bare 401 that names nothing, so they are reproduced
here deliberately rather than inherited.

Canonicalization
----------------
Privy specifies RFC 8785 (JCS). Rather than depend on a JCS implementation
agreeing with Privy's, ``canonicalize`` *rejects* every value on which
``json.dumps`` and JCS could disagree — floats, integers outside the exact
double range, NaN/Infinity, non-string keys — and then serializes what is left,
for which the two are provably identical. A violation is a loud local error
instead of a deterministic, unattributable 401 that appears on the first
accented market title. Numerics in a signed body must therefore be strings.
"""
from __future__ import annotations

import base64
import json
import logging
from typing import Any

logger = logging.getLogger(__name__)

#: Privy's production API. Staging is ``https://auth.staging.privy.io``.
PRIVY_API_BASE = "https://api.privy.io"

#: Dashboard-issued authorization keys carry this prefix, which is not part of
#: the key material and must be stripped before parsing.
_AUTH_KEY_PREFIX = "wallet-auth:"

#: Integers outside this range serialize differently under JCS (which rounds to
#: an IEEE-754 double) than under Python (which is exact). ``version: 1`` and
#: friends are safely inside it; a uint256 token id is not.
_MAX_EXACT_INT = 2**53 - 1

#: The only headers admissible in the signed payload. Anything else — including
#: ``Authorization``, ``content-type``, and the signature header itself — makes
#: the server compute a different canonical payload.
_SIGNED_HEADER_KEYS = (
    "privy-app-id",
    "privy-idempotency-key",
    "privy-request-expiry",
)


class PrivyError(Exception):
    """A Privy request failed, or was refused before being sent."""


class PrivyNotAuthorizedError(PrivyError):
    """Privy rejected our authorization signature.

    Raised for ``zero_correct_authorization_signatures``, whose documented
    causes are both "the caller is not a signer on this wallet" and "the
    signature is malformed". Callers must re-read the wallet to tell those
    apart before reporting a revocation — see ``signers`` and the wallet
    reconciliation loop.
    """


def _reject_uncanonical(value: Any, path: str) -> None:
    """Raise unless ``value`` serializes identically under json.dumps and JCS."""
    if isinstance(value, bool) or value is None or isinstance(value, str):
        return
    if isinstance(value, int):
        if abs(value) > _MAX_EXACT_INT:
            raise PrivyError(
                f"{path}: integer {value} exceeds 2^53-1, where RFC 8785 rounds "
                "to a double and Python does not. Pass it as a string."
            )
        return
    if isinstance(value, float):
        raise PrivyError(
            f"{path}: floats are never canonicalization-safe "
            f"(got {value!r}; RFC 8785 mandates ECMAScript number formatting). "
            "Pass it as a string."
        )
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise PrivyError(f"{path}: object keys must be strings, got {key!r}")
            _reject_uncanonical(item, f"{path}.{key}")
        return
    if isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            _reject_uncanonical(item, f"{path}[{index}]")
        return
    raise PrivyError(f"{path}: {type(value).__name__} is not JSON-serializable")


def canonicalize(payload: Any) -> str:
    """RFC 8785-equivalent serialization of a validated payload.

    Equivalence holds because ``_reject_uncanonical`` has already excluded every
    value where it would not. ``ensure_ascii=False`` is required — JCS demands
    literal UTF-8, and Python escapes non-ASCII by default.
    """
    _reject_uncanonical(payload, "payload")
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def signed_headers(
    *,
    app_id: str,
    idempotency_key: str | None = None,
    request_expiry_ms: int | None = None,
) -> dict[str, str]:
    """The ``headers`` object of the authorization payload.

    A key present on the wire but absent here (or the reverse) changes the
    server's canonical payload and produces ``zero_correct_authorization_signatures``
    with nothing naming the mismatch. So this is built from the same arguments
    that build the wire headers, never independently.
    """
    out = {"privy-app-id": app_id}
    if idempotency_key:
        out["privy-idempotency-key"] = idempotency_key
    if request_expiry_ms is not None:
        # A string: the payload spec carries the expiry as text, not a number.
        out["privy-request-expiry"] = str(request_expiry_ms)
    return out


def build_authorization_payload(
    *,
    method: str,
    url: str,
    body: Any,
    headers: dict[str, str],
) -> dict[str, Any]:
    """The exact object Privy expects to have been signed.

    ``url`` must be the full URL as sent, with no trailing slash — including an
    ``ext_wal_`` alias when the request addresses the wallet that way.
    """
    unknown = sorted(set(headers) - set(_SIGNED_HEADER_KEYS))
    if unknown:
        raise PrivyError(
            f"headers {unknown} may not appear in the authorization payload; "
            f"only {list(_SIGNED_HEADER_KEYS)} are admissible"
        )
    return {
        "version": 1,
        "method": method.upper(),
        "url": url.rstrip("/") if url.endswith("/") else url,
        "body": body,
        "headers": headers,
    }


def load_authorization_key(raw: str) -> Any:
    """Parse a dashboard-issued P-256 authorization key.

    Accepts the dashboard form (``wallet-auth:<base64 PKCS#8>``), a bare base64
    PKCS#8 body, or a full PEM.
    """
    from cryptography.hazmat.primitives import serialization

    text = str(raw or "").strip()
    if not text:
        raise PrivyError("PRIVY_AUTHORIZATION_KEY is not set")
    if text.startswith(_AUTH_KEY_PREFIX):
        text = text[len(_AUTH_KEY_PREFIX) :]
    if "-----BEGIN" in text:
        pem = text.encode("utf-8")
    else:
        pem = (
            "-----BEGIN PRIVATE KEY-----\n"
            + "\n".join(text[i : i + 64] for i in range(0, len(text), 64))
            + "\n-----END PRIVATE KEY-----\n"
        ).encode("utf-8")
    try:
        return serialization.load_pem_private_key(pem, password=None)
    except Exception as exc:  # noqa: BLE001
        raise PrivyError("PRIVY_AUTHORIZATION_KEY could not be parsed") from exc


def sign_authorization(payload: dict[str, Any], private_key: Any) -> str:
    """ECDSA P-256 over SHA-256, DER-encoded, base64. Not raw r||s."""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec

    serialized = canonicalize(payload).encode("utf-8")
    try:
        der = private_key.sign(serialized, ec.ECDSA(hashes.SHA256()))
    except Exception as exc:  # noqa: BLE001
        raise PrivyError("could not sign the Privy authorization payload") from exc
    return base64.b64encode(der).decode("ascii")


def _http_client(timeout_s: float) -> Any:
    """Constructs the httpx client.

    A patchable seam rather than inlined, so tests substitute a scripted fake and
    never open a socket. ``tests/unit`` runs with sockets hard-blocked.

    Deliberately the *synchronous* client. The Polymarket SDK invokes
    ``signer.sign_typed_data`` synchronously from inside an ``async def``
    (``clients/async_secure.py:2991``), and every async escape hatch is worse: a
    side event loop's ``.result()`` blocks the loop thread, ``anyio.from_thread``
    raises off a worker thread, and ``to_thread.run_sync`` breaks because
    ``AsyncSecureClient`` holds loop-bound transports. Note the consequence:
    ``asyncio.wait_for`` cannot interrupt a blocking sync call, so this timeout
    is the only one that applies.
    """
    import httpx

    return httpx.Client(
        timeout=timeout_s,
        limits=httpx.Limits(
            max_connections=2, max_keepalive_connections=1, keepalive_expiry=60.0
        ),
    )


def new_idempotency_key() -> str:
    """A fresh key, for one attempt.

    Never derive this from an agent id, a trade id, or an ``external_id``. Privy
    caches 5xx responses against the key for its full 24-hour lifetime on
    ``/rpc`` and wallet-create, so a stable key turns one transient server error
    into a day-long outage for that operation, with every retry replaying the
    same 5xx. Regenerate on 5xx; ``POLICY_VIOLATION`` is the one status Privy
    clears, so that key alone may be reused.
    """
    import uuid

    return str(uuid.uuid4())


class PrivyClient:
    """Authenticated Privy REST calls.

    Pooled signers opt into ``reuse_connections`` and own ``close()``. One-shot
    provisioning and ops callers retain per-request transport cleanup.
    """

    def __init__(
        self,
        *,
        app_id: str,
        app_secret: str,
        authorization_key: str,
        base_url: str = PRIVY_API_BASE,
        timeout_s: float = 10.0,
        reuse_connections: bool = False,
    ) -> None:
        self._app_id = app_id
        self._app_secret = app_secret
        self._auth_key_raw = authorization_key
        self._auth_key: Any | None = None
        self._base_url = base_url.rstrip("/")
        self._timeout_s = timeout_s
        self._reuse_connections = reuse_connections
        self._http: Any | None = None
        self._closed = False

    def close(self) -> None:
        self._closed = True
        client, self._http = self._http, None
        if client is not None:
            client.close()

    def _key(self) -> Any:
        if self._auth_key is None:
            self._auth_key = load_authorization_key(self._auth_key_raw)
        return self._auth_key

    def _post(
        self,
        path: str,
        body: dict[str, Any],
        *,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        parsed = self._post_any(path, body, idempotency_key=idempotency_key)
        if not isinstance(parsed, dict):
            raise PrivyError(f"Privy returned a non-object body for {path}")
        return parsed

    def _post_any(
        self,
        path: str,
        body: Any,
        *,
        idempotency_key: str | None = None,
    ) -> Any:
        if self._closed:
            raise PrivyError("Privy client is closed")
        url = f"{self._base_url}{path}"
        payload_headers = signed_headers(
            app_id=self._app_id, idempotency_key=idempotency_key
        )
        payload = build_authorization_payload(
            method="POST", url=url, body=body, headers=payload_headers
        )
        signature = sign_authorization(payload, self._key())

        credentials = base64.b64encode(
            f"{self._app_id}:{self._app_secret}".encode("ascii")
        ).decode("ascii")
        wire_headers = {
            "Authorization": f"Basic {credentials}",
            "Content-Type": "application/json",
            "privy-authorization-signature": signature,
            **payload_headers,
        }

        client = self._http
        if client is None:
            client = _http_client(self._timeout_s)
            if self._reuse_connections:
                self._http = client
        try:
            response = client.post(url, json=body, headers=wire_headers)
        except Exception as exc:  # noqa: BLE001
            raise PrivyError(f"Privy request to {path} failed: {exc}") from exc
        finally:
            close = getattr(client, "close", None)
            if not self._reuse_connections and callable(close):
                close()
        return self._parse(response, path, require_object=False)

    @staticmethod
    def _parse(response: Any, path: str, *, require_object: bool = True) -> Any:
        status = int(getattr(response, "status_code", 0))
        try:
            parsed = response.json()
        except Exception:  # noqa: BLE001
            parsed = None
        if status >= 400:
            detail = ""
            if isinstance(parsed, dict):
                detail = str(parsed.get("error") or parsed.get("message") or parsed)
            if "zero_correct_authorization_signatures" in detail:
                raise PrivyNotAuthorizedError(
                    "Privy rejected the authorization signature for "
                    f"{path}: {detail}. Re-read the wallet before reporting a "
                    "revocation — a malformed signature raises the same error."
                )
            raise PrivyError(f"Privy {status} on {path}: {detail or '<no body>'}")
        if require_object and not isinstance(parsed, dict):
            raise PrivyError(f"Privy returned a non-object body for {path}")
        if parsed is None:
            raise PrivyError(f"Privy returned no JSON body for {path}")
        return parsed

    # -- wallet RPC ---------------------------------------------------------

    def secp256k1_sign(self, wallet_id: str, digest: bytes) -> str:
        """Sign 32 raw bytes. Returns the 0x-prefixed 65-byte hex signature.

        Privy validates nothing here — the API reference's own example signs a
        4-byte value — so a digest over the wrong preimage, chain id, or
        verifying contract returns a well-formed signature and HTTP 200. The
        caller must assert address recovery; see ``signers.PrivySigner``.
        """
        if len(digest) != 32:
            raise PrivyError(f"expected a 32-byte digest, got {len(digest)} bytes")
        body = {
            "method": "secp256k1_sign",
            "params": {"hash": "0x" + digest.hex()},
        }
        parsed = self._post(
            f"/v1/wallets/{wallet_id}/rpc",
            body,
            idempotency_key=new_idempotency_key(),
        )
        data = parsed.get("data")
        signature = str((data or {}).get("signature") or "") if isinstance(data, dict) else ""
        if not signature:
            raise PrivyError("Privy returned no signature for secp256k1_sign")
        return signature

    # -- provisioning ------------------------------------------------------

    def create_key_quorum(
        self,
        *,
        public_keys: list[str] | None = None,
        user_ids: list[str] | None = None,
        authorization_threshold: int = 1,
        display_name: str = "",
    ) -> dict[str, Any]:
        """Create a key quorum. ``user_ids`` is REST-only, absent from the SDK."""
        body: dict[str, Any] = {"authorization_threshold": authorization_threshold}
        if public_keys:
            body["public_keys"] = list(public_keys)
        if user_ids:
            body["user_ids"] = list(user_ids)
        if display_name:
            body["display_name"] = display_name
        return self._post(
            "/v1/key_quorums", body, idempotency_key=new_idempotency_key()
        )

    def create_wallet(
        self,
        *,
        owner_id: str,
        external_id: str,
        additional_signer_ids: list[str] | None = None,
        display_name: str = "",
    ) -> dict[str, Any]:
        """Create an owned Ethereum wallet.

        ``owner_id`` and ``owner`` are mutually exclusive; we always pass
        ``owner_id`` pointing at a key quorum, because ``PATCH /v1/wallets``
        requires the *owner's* signature — so a signer-only Conduence could
        never rotate its own authorization key or adjust the signer set, and
        ``PATCH`` replaces ``additional_signers`` wholesale rather than
        appending. Creation is the only zero-touch window.

        No ``policy_ids``: the wallet signs raw digests and the policy ``method``
        enum has no ``secp256k1_sign``; the engine default-denies any method a
        policy does not name, so any enumerating policy would refuse every order.
        """
        body: dict[str, Any] = {"chain_type": "ethereum", "owner_id": owner_id}
        if external_id:
            body["external_id"] = external_id
        if display_name:
            body["display_name"] = display_name
        if additional_signer_ids:
            body["additional_signers"] = [
                {"signer_id": signer_id} for signer_id in additional_signer_ids
            ]
        return self._post(
            "/v1/wallets", body, idempotency_key=new_idempotency_key()
        )

    def get(self, path: str) -> dict[str, Any]:
        """An unsigned read (``GET``). Reads need app credentials only."""
        if self._closed:
            raise PrivyError("Privy client is closed")
        url = f"{self._base_url}{path}"
        credentials = base64.b64encode(
            f"{self._app_id}:{self._app_secret}".encode("ascii")
        ).decode("ascii")
        client = self._http or _http_client(self._timeout_s)
        try:
            response = client.get(
                url,
                headers={"Authorization": f"Basic {credentials}", "privy-app-id": self._app_id},
            )
        except Exception as exc:  # noqa: BLE001
            raise PrivyError(f"Privy request to {path} failed: {exc}") from exc
        finally:
            close = getattr(client, "close", None)
            if client is not self._http and callable(close):
                close()
        return self._parse(response, path)


__all__ = [
    "PRIVY_API_BASE",
    "PrivyClient",
    "PrivyError",
    "PrivyNotAuthorizedError",
    "build_authorization_payload",
    "canonicalize",
    "load_authorization_key",
    "new_idempotency_key",
    "sign_authorization",
    "signed_headers",
]
