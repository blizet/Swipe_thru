"""Keep-alive HTTP pools for the Supabase (PostgREST) stores.

Module-level ``httpx.get/post/...`` build and tear down a client per call, so
every database round-trip paid a fresh TCP + TLS handshake. The stores import
this module instead and call ``http_pool.get(...)`` with the same arguments;
every call site keeps passing its own ``timeout=``.

``httpx.Client`` is documented as thread-safe, which is what the stores need:
they run from ``asyncio.to_thread`` workers.

Two properties of a long-lived client that a throwaway one never had, handled
here rather than at 70 call sites:

* **Cookies.** A client keeps any ``Set-Cookie`` and replays it on every later
  request to that host. These pools carry many users' requests under different
  credentials, so they never store cookies.
* **Stale sockets.** A server or load balancer can close an idle connection.
  httpcore discards connections that are already closed or past
  ``keepalive_expiry``; the expiry here (20 s) is below common idle timeouts so
  that race is rare. When it still happens the request is retried once, but
  only where a replay cannot do harm:

  - ``ConnectError``: the request was never sent, so any method may retry.
  - ``ReadError`` / ``WriteError`` / ``RemoteProtocolError``: the server may
    already have applied the request, so only idempotent ones retry: GET,
    DELETE, a PostgREST upsert (``Prefer: resolution=merge-duplicates``), or a
    call that passes ``idempotent=True``. A plain POST or PATCH is not
    replayed: treasury RPCs and NewsLiquid creates are not idempotent, and a
    conditional PATCH (a claim) answers "lost" when replayed after it won.
  - Timeouts are never retried: each call site's budget is a contract.
"""
from __future__ import annotations

import http.cookiejar
import threading
from typing import Any

import httpx

from core.envutil import env_float, env_int

_CONNECT_ERRORS = (httpx.ConnectError,)
_AMBIGUOUS_ERRORS = (httpx.ReadError, httpx.WriteError, httpx.RemoteProtocolError)
_IDEMPOTENT_METHODS = frozenset({"GET", "DELETE"})


class _NoCookies(http.cookiejar.CookieJar):
    """A jar that accepts nothing, so no request ever replays another's cookie."""

    def set_cookie(self, cookie: http.cookiejar.Cookie) -> None:  # noqa: ARG002
        return None

    def extract_cookies(self, response: Any, request: Any) -> None:  # noqa: ARG002
        return None


def _is_upsert(kwargs: dict[str, Any]) -> bool:
    headers = kwargs.get("headers") or {}
    for key, value in dict(headers).items():
        if str(key).lower() == "prefer" and "resolution=merge-duplicates" in str(value).lower():
            return True
    return False


class Pool:
    """One lazily built, process-wide client plus the retry policy above."""

    def __init__(
        self,
        *,
        trust_env: bool = True,
        timeout: float = 10.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._trust_env = trust_env
        self._timeout = timeout
        self._transport = transport
        self._lock = threading.Lock()
        self._client: httpx.Client | None = None

    def _build(self) -> httpx.Client:
        client = httpx.Client(
            limits=httpx.Limits(
                max_connections=env_int("HTTP_POOL_MAX_CONNECTIONS", 50),
                max_keepalive_connections=env_int("HTTP_POOL_MAX_KEEPALIVE", 20),
                keepalive_expiry=env_float("HTTP_POOL_KEEPALIVE_EXPIRY_S", 20.0),
            ),
            # Per-request timeouts are passed at each call site; this is only
            # the fallback for a caller that omits one.
            timeout=self._timeout,
            trust_env=self._trust_env,
            transport=self._transport,
        )
        client.cookies.jar = _NoCookies()
        return client

    def get_client(self) -> httpx.Client:
        client = self._client
        if client is not None and not client.is_closed:
            return client
        with self._lock:
            if self._client is None or self._client.is_closed:
                self._client = self._build()
            return self._client

    def close(self) -> None:
        with self._lock:
            client, self._client = self._client, None
        if client is not None:
            try:
                client.close()
            except Exception:  # noqa: BLE001
                pass

    def request(
        self, method: str, url: str, *, idempotent: bool | None = None, **kwargs: Any
    ) -> httpx.Response:
        method = method.upper()
        if idempotent is None:
            idempotent = method in _IDEMPOTENT_METHODS or _is_upsert(kwargs)
        retryable = _CONNECT_ERRORS + (_AMBIGUOUS_ERRORS if idempotent else ())
        client = self.get_client()
        try:
            return client.request(method, url, **kwargs)
        except retryable:
            # One retry on a fresh socket; the pool has already discarded the dead one.
            return client.request(method, url, **kwargs)

    def get(self, url: str, **kwargs: Any) -> httpx.Response:
        return self.request("GET", url, **kwargs)

    def post(self, url: str, **kwargs: Any) -> httpx.Response:
        return self.request("POST", url, **kwargs)

    def patch(self, url: str, **kwargs: Any) -> httpx.Response:
        return self.request("PATCH", url, **kwargs)

    def delete(self, url: str, **kwargs: Any) -> httpx.Response:
        return self.request("DELETE", url, **kwargs)

    def session(self, *, timeout: float | None = None) -> "_Session":
        """A ``with``-able handle for code written against ``with httpx.Client()``."""
        return _Session(self, timeout)


class _Session:
    """``with pool.session() as client:`` that leaves the shared client open on exit."""

    def __init__(self, pool: Pool, timeout: float | None) -> None:
        self._pool = pool
        self._timeout = timeout

    def __enter__(self) -> "_Session":
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        if self._timeout is not None:
            kwargs.setdefault("timeout", self._timeout)
        return self._pool.request(method, url, **kwargs)

    def get(self, url: str, **kwargs: Any) -> httpx.Response:
        return self.request("GET", url, **kwargs)

    def post(self, url: str, **kwargs: Any) -> httpx.Response:
        return self.request("POST", url, **kwargs)

    def patch(self, url: str, **kwargs: Any) -> httpx.Response:
        return self.request("PATCH", url, **kwargs)

    def delete(self, url: str, **kwargs: Any) -> httpx.Response:
        return self.request("DELETE", url, **kwargs)


#: The pool the stores share. Module-level functions look it up at call time, so a
#: test that patches ``http_pool.get`` (or swaps ``_default``) is honoured.
_default = Pool()


def get_client() -> httpx.Client:
    return _default.get_client()


def close() -> None:
    _default.close()


def request(method: str, url: str, **kwargs: Any) -> httpx.Response:
    return _default.request(method, url, **kwargs)


def get(url: str, **kwargs: Any) -> httpx.Response:
    return _default.get(url, **kwargs)


def post(url: str, **kwargs: Any) -> httpx.Response:
    return _default.post(url, **kwargs)


def patch(url: str, **kwargs: Any) -> httpx.Response:
    return _default.patch(url, **kwargs)


def delete(url: str, **kwargs: Any) -> httpx.Response:
    return _default.delete(url, **kwargs)
