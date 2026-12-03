"""Trigger-ingestion liveness: WSS socket rotation.

A pong-alive socket that delivers nothing must still rotate by age; ping/pong
is answered at the edge and proves nothing about the origin's pubsub
(2026-09-13: 23h zombie session). Ingestion runs in one always-on replica
with no leader lease, so this file covers the socket health machinery alone.
"""
from __future__ import annotations

import pytest

import standby
import triggers.newsliquid_wss as wss_client
from triggers.newsliquid_wss import (
    ConnStatus,
    _EventDeduper,
    _payload_dedup_key,
    socket_rotation_reason,
)


class _FakeClock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def test_socket_rotated_at_max_age_even_with_fresh_frames() -> None:
    """Regression: a pong-alive socket delivered nothing for 23h; age rotates it."""
    reason = socket_rotation_reason(
        now=21601.0,
        connected_at=0.0,
        last_frame_at=21600.0,
        index=0,
        max_conn_age_s=21600.0,
        silence_recycle_s=0.0,
    )
    assert reason == "max_age"


def test_standby_socket_rotation_staggered_above_primary() -> None:
    # Socket 1 threshold = 21600 * (1 + 0.25) = 27000 — never rotates with primary.
    assert (
        socket_rotation_reason(
            now=26999.0,
            connected_at=0.0,
            last_frame_at=None,
            index=1,
            max_conn_age_s=21600.0,
            silence_recycle_s=0.0,
        )
        is None
    )
    assert (
        socket_rotation_reason(
            now=27000.0,
            connected_at=0.0,
            last_frame_at=None,
            index=1,
            max_conn_age_s=21600.0,
            silence_recycle_s=0.0,
        )
        == "max_age"
    )


def test_liveness_defaults_are_six_hour_rotation_and_silence_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Silence is not failure evidence until frame cadence is calibrated."""
    monkeypatch.delenv("INGESTION_WSS_MAX_CONN_AGE_S", raising=False)
    monkeypatch.delenv("INGESTION_WSS_SILENCE_RECYCLE_S", raising=False)
    assert wss_client.wss_max_conn_age_s() == 21600.0
    assert wss_client.wss_silence_recycle_s() == 0.0
    assert (
        socket_rotation_reason(
            now=10**9,
            connected_at=0.0,
            last_frame_at=None,
            index=0,
            max_conn_age_s=0.0,
            silence_recycle_s=0.0,
        )
        is None
    )


def test_silence_recycle_measures_from_connected_at_until_first_frame() -> None:
    assert (
        socket_rotation_reason(
            now=99.0,
            connected_at=0.0,
            last_frame_at=None,
            index=0,
            max_conn_age_s=0.0,
            silence_recycle_s=100.0,
        )
        is None
    )
    assert (
        socket_rotation_reason(
            now=100.0,
            connected_at=0.0,
            last_frame_at=None,
            index=0,
            max_conn_age_s=0.0,
            silence_recycle_s=100.0,
        )
        == "silence"
    )
    # A frame at t=50 restarts the silence window from the frame.
    assert (
        socket_rotation_reason(
            now=149.0,
            connected_at=0.0,
            last_frame_at=50.0,
            index=0,
            max_conn_age_s=0.0,
            silence_recycle_s=100.0,
        )
        is None
    )


def test_conn_status_exposes_frame_age_and_reconnect_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = _FakeClock(500.0)
    monkeypatch.setattr(wss_client.time, "time", clock)
    status = ConnStatus(index=0, role="primary", connected=True, connected_at=400.0)
    status.last_frame_at = 450.0
    payload = status.to_dict()
    assert payload["connected_age_s"] == 100.0
    assert payload["last_frame_age_s"] == 50.0
    assert payload["last_reconnect_reason"] == "start"
    # Before any frame arrives the age stays None — the /health zombie signal.
    fresh = ConnStatus(index=1, role="standby", connected=True, connected_at=400.0)
    assert fresh.to_dict()["last_frame_age_s"] is None


def test_heartbeat_timeout_stays_under_the_interval_that_beats_the_idle_timer() -> None:
    """Regression: the replica was suspended and the socket delivered nothing.

    Two ways the mitigation dies silently while still looking configured: an
    interval longer than the platform's ~5s idle window, and a timeout at or
    above the interval (one slow ping then swallows the next tick).
    """
    hostile = {"SELF_HEARTBEAT_INTERVAL_S": "600", "SELF_HEARTBEAT_TIMEOUT_S": "600"}
    interval = standby.heartbeat_interval_s(hostile)
    timeout = standby.heartbeat_timeout_s(hostile)
    assert interval == standby.MAX_INTERVAL_S
    assert interval < 5.0
    assert timeout < interval
    # Unparsable values fall back to the defaults rather than to zero.
    garbage = {"SELF_HEARTBEAT_INTERVAL_S": "soon", "SELF_HEARTBEAT_TIMEOUT_S": "soon"}
    assert standby.heartbeat_interval_s(garbage) == standby.DEFAULT_INTERVAL_S
    assert standby.heartbeat_timeout_s(garbage) == standby.DEFAULT_TIMEOUT_S


def test_access_filter_hides_only_the_heartbeats_own_successful_health_poll() -> None:
    """A ~2s poll would bury the access lines that made the suspension visible."""
    assert standby.is_own_health_poll(("1.2.3.4:1", "GET", "/health", "1.1", 200)) is True
    # A failing /health is the one health line worth keeping.
    assert standby.is_own_health_poll(("1.2.3.4:1", "GET", "/health", "1.1", 503)) is False
    assert (
        standby.is_own_health_poll(("1.2.3.4:1", "POST", "/events/trigger", "1.1", 200))
        is False
    )
    # Non-access records reach the filter too and carry no args tuple.
    assert standby.is_own_health_poll(None) is False


@pytest.mark.asyncio
async def test_duplicate_event_from_rotated_socket_overlap_deduped() -> None:
    deduper = _EventDeduper()
    payload = {
        "method": "strategy.triggered",
        "params": {"id": 42, "strategy": {"id": 2647}, "text": "x", "createdAt": 1},
    }
    key = _payload_dedup_key(payload)
    assert await deduper.seen_before(key) is False
    assert await deduper.seen_before(key) is True
