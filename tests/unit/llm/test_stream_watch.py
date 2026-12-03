"""The stream watcher hook: ``on_delta`` sees text as it streams and may cancel."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from core.config import Settings
from core.llm import StreamSteered, generate_reply


def _settings() -> Settings:
    return Settings(
        zep_api_key="",
        llm_provider="openai",
        model="gpt-5.6",
        azure_api_key="test-key",
        azure_endpoint="https://test.openai.azure.com",
    )


class _Stream:
    """A fake provider stream that notes whether it was closed."""

    def __init__(self, pieces: list[str]) -> None:
        self.pieces = pieces
        self.closed = False
        self.served = 0

    def __iter__(self):
        for piece in self.pieces:
            self.served += 1
            yield SimpleNamespace(
                choices=[SimpleNamespace(delta=SimpleNamespace(content=piece), finish_reason=None)],
                usage=None,
            )
        usage = SimpleNamespace(
            prompt_tokens=100,
            completion_tokens=20,
            prompt_tokens_details=SimpleNamespace(cached_tokens=0, cache_write_tokens=0),
        )
        yield SimpleNamespace(choices=[], usage=usage)

    def close(self) -> None:
        self.closed = True


def _serve(monkeypatch, stream: _Stream) -> None:
    monkeypatch.setattr(
        "core.llm._foundry_client",
        lambda _settings: SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **_kw: stream))
        ),
    )


def _call(on_delta, usage_rows: list[dict]):
    return generate_reply(
        _settings(),
        system_prompt="persona",
        messages=[{"role": "user", "content": "hello there"}],
        on_delta=on_delta,
        on_usage=usage_rows.append,
    )


def test_a_watcher_that_steers_cancels_the_stream_and_the_call_is_charged_an_estimate(monkeypatch) -> None:
    stream = _Stream(["alpha ", "beta ", "gamma ", "delta "])
    _serve(monkeypatch, stream)
    rows: list[dict] = []

    def watch(_delta: str, seen: str) -> None:
        if "beta" in seen:
            raise StreamSteered("stay in scope", partial_text=seen[:6], violations=[{"kind": "x"}])

    with pytest.raises(StreamSteered) as caught:
        _call(watch, rows)

    assert caught.value.note == "stay in scope"
    assert stream.closed is True
    assert stream.served == 2  # nothing past the piece that tripped it was read
    [usage] = rows
    assert usage["failure_kind"] == "steered"
    assert usage["usage_estimated"] is True
    assert usage["input_tokens"] > 0  # the prompt was billed even though the stream never finished
    # Billed for what streamed (11 characters), not the shorter partial kept for the re-issue.
    assert usage["output_tokens"] == len("alpha beta ") // 4


def test_a_watcher_sees_each_piece_and_the_text_so_far_and_is_told_when_the_stream_ends(monkeypatch) -> None:
    stream = _Stream(["one ", "two ", "three"])
    _serve(monkeypatch, stream)
    seen_calls: list[tuple[str, str]] = []
    ended: list[str] = []

    class Watcher:
        def __call__(self, delta: str, seen: str) -> None:
            seen_calls.append((delta, seen))

        def finish(self, seen: str) -> None:
            ended.append(seen)

    text = _call(Watcher(), [])

    assert text == "one two three"
    assert seen_calls == [("one ", "one "), ("two ", "one two "), ("three", "one two three")]
    assert ended == ["one two three"]


def test_a_watcher_that_steers_at_the_end_of_the_stream_still_cancels_the_call(monkeypatch) -> None:
    _serve(monkeypatch, _Stream(["whole reply"]))

    class Late:
        def __call__(self, delta: str, seen: str) -> None:
            return None

        def finish(self, seen: str) -> None:
            raise StreamSteered("late", partial_text=seen)

    with pytest.raises(StreamSteered):
        _call(Late(), [])


def test_a_steer_at_the_end_is_charged_the_providers_real_usage_not_an_estimate(monkeypatch) -> None:
    """The usage chunk had already arrived, so its cache share is known."""
    stream = _Stream(["whole reply"])
    stream_usage = SimpleNamespace(
        prompt_tokens=30000,
        completion_tokens=50,
        prompt_tokens_details=SimpleNamespace(cached_tokens=27000, cache_write_tokens=0),
    )

    def pieces():
        yield SimpleNamespace(
            choices=[SimpleNamespace(delta=SimpleNamespace(content="whole reply"), finish_reason=None)],
            usage=None,
        )
        yield SimpleNamespace(choices=[], usage=stream_usage)

    stream.__class__ = type("S", (), {"__iter__": lambda self: pieces(), "close": lambda self: None})
    _serve(monkeypatch, stream)

    class Late:
        def __call__(self, delta: str, seen: str) -> None:
            return None

        def finish(self, seen: str) -> None:
            raise StreamSteered("late", partial_text=seen)

    rows: list[dict] = []
    with pytest.raises(StreamSteered):
        _call(Late(), rows)
    [usage] = rows
    assert usage["usage_estimated"] is False
    assert (usage["input_tokens"], usage["cache_read_tokens"]) == (30000, 27000)


def test_a_watcher_that_crashes_is_dropped_and_the_reply_is_unharmed(monkeypatch) -> None:
    stream = _Stream(["a ", "b ", "c"])
    _serve(monkeypatch, stream)
    calls: list[str] = []

    def broken(delta: str, _seen: str) -> None:
        calls.append(delta)
        raise RuntimeError("watcher bug")

    assert _call(broken, []) == "a b c"
    assert calls == ["a "]  # dropped after its first failure


def test_a_call_without_a_watcher_is_unchanged(monkeypatch) -> None:
    _serve(monkeypatch, _Stream(["plain ", "reply"]))
    rows: list[dict] = []
    assert _call(None, rows) == "plain reply"
    assert rows[0]["input_tokens"] == 100 and "usage_estimated" not in rows[0]
