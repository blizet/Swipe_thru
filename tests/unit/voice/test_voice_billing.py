"""Voice is billed on speech: voiced input seconds plus the voice model's tokens."""
from __future__ import annotations

from typing import Any

import pytest

import billing.meter as meter_mod
from chat.voice.turn_trace import SessionDimensions, VoiceTurnTrace


def _trace() -> VoiceTurnTrace:
    ticks = iter(range(10_000))
    return VoiceTurnTrace(
        SessionDimensions(session_id="s-1", mode="brainstorm", tts_provider="cartesia"),
        lambda _record: None,
        clock=lambda: float(next(ticks)),
    )


def test_only_voiced_frames_count_toward_billable_seconds() -> None:
    trace = _trace()
    for _ in range(50):
        trace.input_audio(20.0, True)   # 1.0 s of speech
    for _ in range(500):
        trace.input_audio(20.0, False)  # 10 s of silence is not billed
    assert trace.voiced_seconds() == pytest.approx(1.0)


def test_llm_usage_sums_across_turns() -> None:
    trace = _trace()
    trace.add_llm_usage(input_tokens=7_000, output_tokens=500, cache_read_tokens=0)
    trace.add_llm_usage(input_tokens=3_000, output_tokens=500, cache_read_tokens=1_000)
    assert trace.llm_usage() == {
        "input_tokens": 10_000,
        "output_tokens": 1_000,
        "cache_read_tokens": 1_000,
    }


@pytest.fixture
def charges(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    posted: list[dict[str, Any]] = []
    monkeypatch.setattr(meter_mod, "_charge", lambda **kw: posted.append(kw))
    return posted


def test_a_session_is_charged_for_speech_and_tokens(charges) -> None:
    millicp = meter_mod.charge_voice_session(
        user_id="u1",
        call_id="v1:1",
        voiced_seconds=120.0,  # 2 minutes at 2 CP/min = 4,000 millicp
        llm_usage={"input_tokens": 7_000, "output_tokens": 1_000},  # 1 CP + 1 CP
    )
    by_key = {c["meter_key"]: c for c in charges}
    assert by_key["voice"]["millicp"] == 4_000
    assert by_key["voice"]["idempotency_key"] == "voice:v1:1"
    assert by_key["tokens"]["millicp"] == 2_000
    assert by_key["tokens"]["idempotency_key"] == "voice-tokens:v1:1"
    assert millicp == 6_000


def test_a_silent_session_with_no_model_calls_posts_nothing_billable(charges) -> None:
    millicp = meter_mod.charge_voice_session(
        user_id="u1", call_id="v1:2", voiced_seconds=0.0, llm_usage={}
    )
    assert millicp == 0
    assert all(c["millicp"] == 0 for c in charges)


def test_the_voice_gate_is_open_when_no_wallet_store_is_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from api.routers.voice import _has_voice_cp

    monkeypatch.setattr("billing.store.get_cp_store", lambda: None)
    assert _has_voice_cp("u1") is True


def test_the_voice_gate_follows_the_cp_floor(monkeypatch: pytest.MonkeyPatch) -> None:
    from api.routers.voice import _has_voice_cp

    monkeypatch.setattr("billing.store.get_cp_store", lambda: object())
    monkeypatch.setattr("billing.service.can_run_agent", lambda uid: False)
    assert _has_voice_cp("u1") is False
    monkeypatch.setattr("billing.service.can_run_agent", lambda uid: True)
    assert _has_voice_cp("u1") is True


def test_a_failed_voice_charge_does_not_drop_the_token_charge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from billing.cp_wallet import InsufficientCpError

    posted: list[dict[str, Any]] = []

    def _charge(**kw: Any) -> None:
        if kw["meter_key"] == "voice":
            raise InsufficientCpError()
        posted.append(kw)

    monkeypatch.setattr(meter_mod, "_charge", _charge)
    with pytest.raises(InsufficientCpError):
        meter_mod.charge_voice_session(
            user_id="u1",
            call_id="v1:3",
            voiced_seconds=60.0,
            llm_usage={"input_tokens": 7_000, "output_tokens": 0},
        )
    assert [c["meter_key"] for c in posted] == ["tokens"]
