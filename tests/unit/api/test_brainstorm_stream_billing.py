"""A signed-in streamed Brainstorm turn is reserved up front and charged what it used."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

import api.routers.chat as chat
import billing.meter as meter_mod
from billing.cp_wallet import InsufficientCpError
from billing.turn_usage import record_tool

pytestmark = pytest.mark.asyncio

RESERVATION = SimpleNamespace(millicp=5_000)


@pytest.fixture
def ledger(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    rec: dict[str, Any] = {"reserved": [], "finalized": [], "released": []}

    def _reserve(**kwargs: Any) -> Any:
        if rec.get("refuse"):
            raise InsufficientCpError()
        rec["reserved"].append(kwargs)
        return RESERVATION

    def _finalize(reservation: Any, usage: Any, **kwargs: Any) -> None:
        rec["finalized"].append((reservation, usage, kwargs))

    monkeypatch.setattr(meter_mod, "reserve_chat_turn", _reserve)
    monkeypatch.setattr(meter_mod, "finalize_chat_turn", _finalize)
    monkeypatch.setattr(meter_mod, "release_chat_turn", lambda r: rec["released"].append(r))
    return rec


async def _drain_settlement() -> None:
    while chat._background_tasks:
        await asyncio.gather(*list(chat._background_tasks))


def _frames() -> tuple[list[dict[str, Any]], Any]:
    frames: list[dict[str, Any]] = []
    return frames, frames.append


def _model_call(usage: dict[str, Any]) -> None:
    """Report one model call the way ``core.llm`` does, to the turn's observer."""
    import core.llm as llm

    observer = llm._call_observer.get()
    assert observer is not None, "the turn must install a meter"
    observer.call_opened()
    observer.call_closed(usage)


async def test_a_finished_turn_is_charged_what_it_measured(ledger) -> None:
    async def run(emit_: Any) -> None:
        # 7,000 input tokens = 1 CP, 1,000 output tokens = 1 CP.
        _model_call({"input_tokens": 7_000, "output_tokens": 1_000})
        await asyncio.to_thread(record_tool, "websearch", {"query": "x", "limit": 5})

    _, emit = _frames()
    await chat._charged(run, user_id="u1")(emit)
    await _drain_settlement()

    assert ledger["reserved"][0]["user_id"] == "u1"
    assert ledger["reserved"][0]["surface"] == "brainstorm"
    ((reservation, usage, kwargs),) = ledger["finalized"]
    assert reservation is RESERVATION
    assert kwargs["actual_millicp"] >= 2_000
    assert kwargs["actual_millicp"] == usage["millicp"]
    assert usage["tools"] == ["websearch"]
    assert ledger["released"] == []


async def test_a_turn_under_the_floor_is_refused_before_any_work(ledger) -> None:
    ledger["refuse"] = True
    ran = []

    async def run(emit_: Any) -> None:
        ran.append(True)

    frames, emit = _frames()
    await chat._charged(run, user_id="u1")(emit)

    assert ran == []
    assert frames == [{"type": "error", "error": chat._OUT_OF_CP_MESSAGE}]
    assert ledger["finalized"] == [] and ledger["released"] == []


async def test_a_turn_with_no_usage_releases_its_hold(ledger) -> None:
    async def run(emit_: Any) -> None:
        return None

    _, emit = _frames()
    await chat._charged(run, user_id="u1")(emit)
    await _drain_settlement()

    assert ledger["finalized"] == []
    assert ledger["released"] == [RESERVATION]


async def test_a_client_that_leaves_mid_turn_is_still_charged(ledger) -> None:
    started = asyncio.Event()

    async def run(emit_: Any) -> None:
        _model_call({"input_tokens": 14_000, "output_tokens": 0})
        started.set()
        await asyncio.sleep(60)

    _, emit = _frames()
    task = asyncio.create_task(chat._charged(run, user_id="u1")(emit))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await _drain_settlement()

    ((_, _, kwargs),) = ledger["finalized"]
    assert kwargs["actual_millicp"] == 2_000


async def test_a_failed_reserve_ends_the_turn_with_an_error_frame(
    monkeypatch: pytest.MonkeyPatch, ledger
) -> None:
    def boom(**_: Any) -> Any:
        raise RuntimeError("wallet store down")

    monkeypatch.setattr(meter_mod, "reserve_chat_turn", boom)
    ran = []

    async def run(emit_: Any) -> None:
        ran.append(True)

    frames, emit = _frames()
    await chat._charged(run, user_id="u1")(emit)

    assert ran == []
    assert frames == [{"type": "error", "error": chat._STREAM_FAILED_MESSAGE}]


def test_finalize_prices_a_measured_override(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}
    monkeypatch.setattr(meter_mod, "get_cp_store", lambda: object())
    monkeypatch.setattr(
        meter_mod,
        "finalize_reservation",
        lambda store, reservation, **kw: seen.update(kw)
        or (SimpleNamespace(available_millicp=1), None),
    )
    monkeypatch.setattr(meter_mod, "_after_debit", lambda *a: None)
    monkeypatch.setattr(meter_mod, "_enforced", lambda: False)
    reservation = SimpleNamespace(user_id="u1", metadata={})

    meter_mod.finalize_chat_turn(reservation, {"input_tokens": 7_000}, actual_millicp=9_000)
    assert seen["actual_millicp"] == 9_000

    meter_mod.finalize_chat_turn(reservation, {"input_tokens": 7_000})
    assert seen["actual_millicp"] == 1_000


async def test_background_work_started_in_a_turn_is_not_on_its_meter(ledger) -> None:
    """A slow background call must neither be charged to the turn nor hold its
    settle open until the deadline."""
    release = asyncio.Event()
    seen: list[Any] = []

    def background() -> None:
        import core.llm as llm
        from billing.turn_usage import current_meter

        seen.append((llm._call_observer.get(), current_meter()))

    async def run(emit_: Any) -> None:
        chat._in_background(background)
        await asyncio.sleep(0.05)
        release.set()

    _, emit = _frames()
    await chat._charged(run, user_id="u1")(emit)
    await _drain_settlement()

    assert seen == [(None, None)]


async def test_a_reply_cancelled_before_its_thread_starts_leaves_no_open_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The call is opened on the loop and closed by the worker thread. A cancel
    that drops the queued thread must still close it, or the settle waits out
    its whole deadline and charges the hold for a turn that never ran."""
    from billing.turn_usage import TurnMeter, metering

    ran: list[bool] = []

    async def never_starts(fn: Any, *a: Any, **k: Any) -> Any:
        raise asyncio.CancelledError  # the queued future is dropped; fn never runs

    monkeypatch.setattr(chat.asyncio, "to_thread", never_starts)
    meter = TurnMeter()
    prep = SimpleNamespace(
        tool_context="", use_live_data=False, briefing_mode=False,
        graph_context=None, focused_context=None,
    )
    with metering(meter):
        with pytest.raises(asyncio.CancelledError):
            await chat._stream_reply(
                lambda _f: None,
                prep,
                user_message="hi",
                conversation_history=[],
                brainstorm_session_id=None,
            )
    assert meter.idle()
    assert ran == []
