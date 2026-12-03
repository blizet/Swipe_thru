"""``core.http_pool``: shared clients that behave like the per-call ones they replace.

The Supabase stores used to call module-level ``httpx.get/post/...``, which opens
a fresh connection (and cookie jar) per call. They now share pooled clients, so
two things a throwaway client never had are pinned here: cookies are never
kept (many users' requests share the client), and a request is replayed after a
stale-socket failure only when replaying cannot do harm.
"""
from __future__ import annotations

import pytest


class _Client:
    """Stands in for httpx.Client: raises the scripted errors, then answers."""

    is_closed = False

    def __init__(self, errors=()):
        self.errors = list(errors)
        self.calls = []

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        if self.errors:
            raise self.errors.pop(0)
        return "ok"


def _pool_with(errors=()):
    from core.http_pool import Pool

    pool = Pool()
    pool._client = _Client(errors)
    return pool, pool._client


def test_every_call_shares_one_client_until_it_is_closed() -> None:
    from core.http_pool import Pool

    pool = Pool()
    first = pool.get_client()
    assert pool.get_client() is first

    pool.close()
    second = pool.get_client()
    assert second is not first
    pool.close()


def test_the_verbs_pass_url_and_arguments_through() -> None:
    pool, client = _pool_with()

    assert pool.post("https://x.test/rest/v1/t", json=[{"a": 1}], timeout=15.0) == "ok"

    method, url, kwargs = client.calls[0]
    assert (method, url) == ("POST", "https://x.test/rest/v1/t")
    assert kwargs == {"json": [{"a": 1}], "timeout": 15.0}


def test_the_module_level_verbs_use_the_shared_default_pool(monkeypatch) -> None:
    from core import http_pool

    pool, client = _pool_with()
    monkeypatch.setattr(http_pool, "_default", pool)

    assert http_pool.get("https://x.test/t", timeout=3.0) == "ok"
    assert client.calls[0][:2] == ("GET", "https://x.test/t")


# ── retry policy ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize("verb", ["get", "post", "patch", "delete"])
def test_a_dead_pooled_socket_that_never_sent_is_retried_for_every_method(verb) -> None:
    import httpx

    pool, client = _pool_with([httpx.ConnectError("refused")])

    assert getattr(pool, verb)("https://x.test/t") == "ok"
    assert len(client.calls) == 2


@pytest.mark.parametrize("verb", ["get", "delete"])
@pytest.mark.parametrize("error_name", ["ReadError", "WriteError", "RemoteProtocolError"])
def test_an_idempotent_request_is_replayed_after_an_ambiguous_failure(verb, error_name) -> None:
    import httpx

    pool, client = _pool_with([getattr(httpx, error_name)("closed")])

    assert getattr(pool, verb)("https://x.test/t") == "ok"
    assert len(client.calls) == 2


@pytest.mark.parametrize("verb", ["post", "patch"])
@pytest.mark.parametrize("error_name", ["ReadError", "WriteError", "RemoteProtocolError"])
def test_a_plain_write_is_not_replayed_after_an_ambiguous_failure(verb, error_name) -> None:
    """The server may already have applied it; replaying could apply it twice."""
    import httpx

    pool, client = _pool_with([getattr(httpx, error_name)("closed")])

    with pytest.raises(getattr(httpx, error_name)):
        getattr(pool, verb)("https://x.test/t", json={})
    assert len(client.calls) == 1


@pytest.mark.parametrize("prefer", [
    "resolution=merge-duplicates,return=minimal",
    "return=representation, resolution=merge-duplicates",
])
def test_an_upsert_is_replayed_because_applying_it_twice_changes_nothing(prefer) -> None:
    import httpx

    pool, client = _pool_with([httpx.RemoteProtocolError("closed")])

    pool.post("https://x.test/t", headers={"prefer": prefer}, json=[{"id": 1}])

    assert len(client.calls) == 2


def test_a_post_that_only_asks_for_a_minimal_return_is_not_an_upsert() -> None:
    import httpx

    pool, client = _pool_with([httpx.RemoteProtocolError("closed")])

    with pytest.raises(httpx.RemoteProtocolError):
        pool.post("https://x.test/t", headers={"Prefer": "return=minimal"}, json={})
    assert len(client.calls) == 1


def test_a_caller_can_declare_a_call_idempotent_or_not() -> None:
    import httpx

    pool, client = _pool_with([httpx.ReadError("x")])
    pool.patch("https://x.test/t", idempotent=True, json={"a": 1})
    assert len(client.calls) == 2

    pool, client = _pool_with([httpx.ReadError("x")])
    with pytest.raises(httpx.ReadError):  # e.g. a conditional claim: replay would report "lost"
        pool.get("https://x.test/t", idempotent=False)
    assert len(client.calls) == 1


@pytest.mark.parametrize("verb", ["get", "post", "patch", "delete"])
def test_a_timeout_is_never_retried(verb) -> None:
    """Each call site's timeout is its budget; a replay would double it."""
    import httpx

    pool, client = _pool_with([httpx.ReadTimeout("slow")])

    with pytest.raises(httpx.ReadTimeout):
        getattr(pool, verb)("https://x.test/t")
    assert len(client.calls) == 1


def test_only_one_retry_is_made() -> None:
    import httpx

    pool, client = _pool_with([httpx.ConnectError("a"), httpx.ConnectError("b")])

    with pytest.raises(httpx.ConnectError):
        pool.get("https://x.test/t")
    assert len(client.calls) == 2


# ── cookies: one client carries many users' requests ─────────────────────────


def test_a_cookie_one_response_sets_is_never_sent_with_a_later_request() -> None:
    """A throwaway client forgot cookies; a shared one must too, or one user's
    session/affinity cookie rides on another user's credentials."""
    import httpx

    from core.http_pool import Pool

    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("cookie"))
        return httpx.Response(200, headers={"set-cookie": "sid=user-one; Path=/"}, json={})

    pool = Pool(transport=httpx.MockTransport(handler))
    pool.get("https://x.test/rest/v1/t", headers={"Authorization": "Bearer one"})
    pool.get("https://x.test/rest/v1/t", headers={"Authorization": "Bearer two"})

    assert seen == [None, None]
    assert len(pool.get_client().cookies.jar) == 0
    pool.close()


def test_a_caller_supplied_cookie_header_still_goes_out() -> None:
    import httpx

    from core.http_pool import Pool

    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("cookie"))
        return httpx.Response(200, json={})

    pool = Pool(transport=httpx.MockTransport(handler))
    pool.get("https://x.test/t", headers={"Cookie": "a=b"})

    assert seen == ["a=b"]
    pool.close()


# ── sessions: code written against `with httpx.Client() as c` ────────────────


def test_a_session_leaves_the_shared_client_open_and_defaults_the_timeout() -> None:
    pool, client = _pool_with()

    with pool.session(timeout=20.0) as session:
        session.get("https://x.test/a")
        session.get("https://x.test/b", timeout=5.0)

    assert [c[2]["timeout"] for c in client.calls] == [20.0, 5.0]
    assert client.is_closed is False


def test_the_ledger_pool_skips_env_proxies_and_is_shared_across_requests() -> None:
    from persistence import ledger

    client = ledger._ledger_pool.get_client()

    assert client.trust_env is False  # a system proxy 403s Supabase from some dev machines
    with ledger._httpx_client() as a, ledger._httpx_client(timeout=10.0) as b:
        assert a is not b  # each handle carries its own timeout...
    assert ledger._ledger_pool.get_client() is client  # ...over the one pooled client
    ledger._ledger_pool.close()
