"""A signing failure happens before the POST, so the order provably never left; anything else is uncertain.

``submit_once`` keeps its claim on every failure after the order may have gone out, because a resend could
double-fill. A signing error is the one failure that proves it did not, and keeping its claim stranded the
entry: every retry was refused as "reconcile with the venue" even after Privy recovered.
"""
from __future__ import annotations

import asyncio
import logging
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest

from trading.clients.polymarket_adapter import failed_before_send
from trading.domain.models import OrderRecord, OrderRequest
from trading.submissions import SubmissionUncertain, submit_once


def _request() -> OrderRequest:
    return OrderRequest(token_id="t", side="BUY", price=Decimal("0.3"), size=Decimal("10"), idempotency_key="k1")


def _record() -> OrderRecord:
    return OrderRecord(id="o", exchange_order_id="x", token_id="t", side="BUY", size=Decimal("10"), correlation_id="c")


class _Store:
    def __init__(self, *, release_fails: bool = False, can_release: bool = True) -> None:
        self.rows: dict[str, dict[str, Any]] = {}
        self.released: list[str] = []
        self.release_fails = release_fails
        if not can_release:
            self.release_order_submission = None  # type: ignore[assignment]

    def begin_order_submission(self, key, *, user_id, agent_id, request):
        if key in self.rows:
            return False
        self.rows[key] = {"user_id": user_id, "agent_id": agent_id, "request": request, "status": "submitting"}
        return True

    def get_order_submission(self, key):
        return self.rows.get(key)

    def record_order_submission(self, key, record):
        self.rows[key].update(record=record, status="submitted")

    def release_order_submission(self, key):
        if self.release_fails:
            raise RuntimeError("database unreachable")
        self.released.append(key)
        self.rows.pop(key, None)


def _submit(store: _Store, outcome: Any) -> Any:
    async def submit():
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    return asyncio.run(submit_once(store, user_id="u1", agent_id="a1", request=_request(), submit=submit))


class TestWhichFailuresProveTheOrderNeverLeft:
    def test_our_signing_error(self) -> None:
        from trading.signers import SigningError

        assert failed_before_send(SigningError("Privy signature does not recover"))

    def test_a_privy_error(self) -> None:
        from clients.privy import PrivyError

        assert failed_before_send(PrivyError("Privy 401 on /v1/wallets/w/rpc"))

    def test_the_sdks_signing_error(self) -> None:
        from polymarket.errors import SigningError

        assert failed_before_send(SigningError("Failed to sign order: x"))

    def test_an_sdk_error_that_wraps_ours_with_raise_from(self) -> None:
        from clients.privy import PrivyError
        from polymarket.errors import PolymarketError

        try:
            try:
                raise PrivyError("Privy 500")
            except PrivyError as inner:
                raise PolymarketError("could not complete the order") from inner
        except PolymarketError as outer:
            assert failed_before_send(outer)

    @pytest.mark.parametrize("exc", [TimeoutError("no answer"), RuntimeError("boom"), asyncio.CancelledError()],
                             ids=["timeout", "runtime", "cancelled"])
    def test_anything_that_may_have_been_after_the_send_is_not(self, exc: BaseException) -> None:
        assert not failed_before_send(exc)

    def test_a_sdk_error_that_is_not_about_signing_is_not(self) -> None:
        from polymarket.errors import PolymarketError

        assert not failed_before_send(PolymarketError("the venue rejected the order"))

    def test_an_error_that_merely_happened_during_a_signing_failure_is_not_one(self) -> None:
        # ``__context__`` is "raised while handling"; only ``__cause__`` ("raise ... from") counts.
        from trading.signers import SigningError

        try:
            try:
                raise SigningError("earlier, handled")
            except SigningError:
                raise TimeoutError("the POST timed out")
        except TimeoutError as exc:
            assert not failed_before_send(exc)


class TestSubmitOnceReleasesOnlyWhatNeverLeft:
    def test_a_signing_failure_releases_the_claim_and_a_retry_can_send(self) -> None:
        from trading.signers import SigningError

        store = _Store()
        with pytest.raises(SigningError):
            _submit(store, SigningError("refused"))
        assert (store.released, store.rows) == (["k1"], {})
        assert _submit(store, _record()).exchange_order_id == "x"  # the retry is a fresh claim and succeeds
        assert store.rows["k1"]["status"] == "submitted"

    def test_a_lost_answer_keeps_the_claim_and_the_retry_is_refused_as_uncertain(self) -> None:
        store = _Store()
        with pytest.raises(TimeoutError):
            _submit(store, TimeoutError("answer lost"))
        assert store.released == [] and store.rows["k1"]["status"] == "submitting"
        with pytest.raises(SubmissionUncertain):
            _submit(store, _record())

    def test_a_failed_release_keeps_the_claim_and_still_raises_the_original_error(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        from trading.signers import SigningError

        store = _Store(release_fails=True)
        with caplog.at_level(logging.ERROR), pytest.raises(SigningError, match="refused"):
            _submit(store, SigningError("refused"))
        assert store.rows["k1"]["status"] == "submitting"  # the safe direction
        assert "could not release the claim" in caplog.text

    def test_a_store_that_cannot_release_behaves_as_it_always_did(self) -> None:
        from trading.signers import SigningError

        store = _Store(can_release=False)
        with pytest.raises(SigningError):
            _submit(store, SigningError("refused"))
        assert store.rows["k1"]["status"] == "submitting"

    def test_a_recorded_answer_is_never_undone(self) -> None:
        store = _Store()
        _submit(store, _record())
        assert store.released == [] and store.rows["k1"]["status"] == "submitted"


class TestTheRouteStoreOnlyDeletesAClaimStillSubmitting:
    def _store(self, monkeypatch: pytest.MonkeyPatch, status_code: int = 204):
        from fleet.route_store import SupabaseRouteStore

        store = SupabaseRouteStore("https://x.supabase.co", "service-key")
        calls: list[SimpleNamespace] = []

        class _Http:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def delete(self, url, headers=None, params=None):
                calls.append(SimpleNamespace(url=url, headers=headers, params=params))
                return SimpleNamespace(status_code=status_code)

        monkeypatch.setattr(store, "_http", lambda timeout: _Http())
        return store, calls

    def test_the_delete_is_filtered_to_the_key_and_to_status_submitting(self, monkeypatch: pytest.MonkeyPatch) -> None:
        store, calls = self._store(monkeypatch)
        store.release_order_submission("k1")
        [call] = calls
        assert call.url.endswith("/order_submissions")
        assert call.params == {"idempotency_key": "eq.k1", "status": "eq.submitting"}

    def test_a_failed_delete_raises_so_the_claim_is_known_to_remain(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from fleet.route_store import RouteStoreError

        store, _ = self._store(monkeypatch, status_code=500)
        with pytest.raises(RouteStoreError, match="release order submission failed"):
            store.release_order_submission("k1")
