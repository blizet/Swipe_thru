"""The deterministic values that anchor an agent's own open-book view."""
from __future__ import annotations

from orchestrator.loop.prompts import _age, _entry_belief, open_book_block
from contracts.runtime.position import DECISION_FIELDS, decision_view

NOW = 1_000_000_000_000


def _ms_ago(ms: int) -> int:
    return NOW - ms


def test_age_distinguishes_a_minutes_old_position_from_an_hour_old_one() -> None:
    """The regression that made every young position look settled."""
    just_opened = _age(_ms_ago(66_000), NOW)
    an_hour = _age(_ms_ago(60 * 60_000), NOW)
    assert just_opened != an_hour
    assert just_opened == "1 min ago"


def test_age_reports_minutes_below_an_hour() -> None:
    assert _age(_ms_ago(4 * 60_000), NOW) == "4 min ago"
    assert _age(_ms_ago(38 * 60_000), NOW) == "38 min ago"
    assert _age(_ms_ago(30_000), NOW) == "seconds ago"


def test_age_keeps_hours_and_days_for_older_positions() -> None:
    assert _age(_ms_ago(90 * 60_000), NOW) == "1.5h ago"
    assert _age(_ms_ago(10 * 3_600_000), NOW) == "10.0h ago"
    assert _age(_ms_ago(3 * 24 * 3_600_000), NOW) == "3d ago"


def test_age_handles_missing_and_malformed_entry_at() -> None:
    assert _age(None, NOW) == "just now"
    assert _age(0, NOW) == "just now"
    assert _age("not-a-number", NOW) == "?"


def test_entry_belief_reports_the_probability_confidence_band_and_current_edge() -> None:
    """The Iceland position, with its real numbers."""
    row = {"entry_estimated_probability": 0.48, "entry_confidence": 0.94}
    text = _entry_belief(row, "NO", 0.6033)
    assert "you said 48%" in text
    assert "0.94 confidence" in text
    assert "band ±1.9c" in text
    assert "+8.3c" in text


def test_entry_belief_is_side_relative_and_does_not_double_flip() -> None:
    """The estimate is already held-side probability; only the mark flips."""
    row = {"entry_estimated_probability": 0.48, "entry_confidence": 0.94}
    assert "+8.3c" in _entry_belief(row, "NO", 0.6033)
    assert "-12.3c" in _entry_belief(row, "YES", 0.6033)


def test_entry_belief_never_invents_a_band_for_a_legacy_row() -> None:
    """A legacy row without confidence cannot use a fabricated uncertainty band."""
    text = _entry_belief({"entry_estimated_probability": 0.48}, "NO", 0.6033)
    assert "band unknown" in text
    assert "confidence not recorded" in text
    assert "±" not in text


def test_entry_belief_is_omitted_entirely_when_there_is_no_probability() -> None:
    assert _entry_belief({}, "NO", 0.6033) == ""
    assert _entry_belief({"entry_estimated_probability": None}, "NO", 0.6033) == ""


def test_entry_belief_drops_the_edge_when_there_is_no_mark() -> None:
    row = {"entry_estimated_probability": 0.48, "entry_confidence": 0.94}
    text = _entry_belief(row, "NO", None)
    assert "you said 48%" in text
    assert "edge" not in text


def _iceland_row() -> dict:
    return {
        "position_id": "sim-1",
        "condition_id": "0xabc",
        "side": "no",
        "title": "Iceland EU referendum",
        "entry_price": 0.6033,
        "stake_usd": 96.5,
        "entry_at": _ms_ago(10 * 60_000),
        "entry_estimated_probability": 0.48,
        "entry_confidence": 0.94,
        "entry_thesis": "Buy NO only at the displayed ~39.7c quote.",
        "entry_event_headline": "Iceland referendum talks collapse",
        "current_conviction": 0.72,
        "exit_plan": [],
    }


def test_entry_belief_survives_the_sandbox_wire_projection() -> None:
    """The opening context reaches the sandbox decision projection."""
    assert "entry_estimated_probability" in DECISION_FIELDS
    assert "entry_confidence" in DECISION_FIELDS
    assert "entry_event_headline" in DECISION_FIELDS
    assert "current_conviction" in DECISION_FIELDS

    projected = decision_view(_iceland_row())
    assert projected["entry_estimated_probability"] == 0.48
    assert projected["entry_confidence"] == 0.94
    assert projected["entry_event_headline"] == "Iceland referendum talks collapse"
    assert projected["current_conviction"] == 0.72


def test_open_book_renders_the_opening_event_and_current_conviction() -> None:
    text = open_book_block(
        [_iceland_row()], marks={"0xabc": 0.6033}, now_ms=NOW
    )

    assert "opening event: Iceland referendum talks collapse" in text
    assert "conviction 0.72" in text
    # It moved off the entry confidence, so the book has to say so — that
    # delta is what tells a reviewer the agent's view has drifted.
    assert "was 0.94 at entry" in text


def test_open_book_leads_with_the_revised_thesis_not_the_entry_one() -> None:
    """Conviction is the reason, and the reserved worker's reason is the live one."""
    row = {
        **_iceland_row(),
        "current_thesis": "Talks restarted; the NO leg is now the weaker side.",
        "conviction_updated_at": "2001-09-09T01:00:00Z",
    }
    text = open_book_block([row], marks={"0xabc": 0.6033}, now_ms=NOW)

    assert "Talks restarted; the NO leg is now the weaker side." in text
    # The frozen entry thesis stays available underneath, but only because it
    # still says something different.
    assert "thesis at entry: Buy NO only at the displayed ~39.7c quote." in text


def test_open_book_does_not_repeat_an_unrevised_thesis_twice() -> None:
    row = {**_iceland_row(), "current_thesis": _iceland_row()["entry_thesis"]}
    text = open_book_block([row], marks={"0xabc": 0.6033}, now_ms=NOW)

    assert text.count("Buy NO only at the displayed ~39.7c quote.") == 1
    assert "thesis at entry:" not in text


def test_live_conviction_survives_the_sandbox_wire_projection() -> None:
    """Without this the book worker never sees its own revision next wake."""
    assert "current_thesis" in DECISION_FIELDS
    assert "conviction_updated_at" in DECISION_FIELDS
    assert "conviction_run_id" in DECISION_FIELDS
