"""Every memory write says where it came from.

``save_shape_message_to_zep`` is the one primitive that writes a user's memory
episode. Its ``source`` (teaching | thesis | chat) decides whether an agent pins
the episode as its operator's truth, so every call site must pass it
explicitly — including calls handed to ``asyncio.to_thread`` — and the value
must land on the Zep message as metadata.
"""
from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace

import pytest

from chat.shape.agent import MEMORY_SOURCES, save_shape_message_to_zep

REPO = Path(__file__).resolve().parents[2]
FUNC = "save_shape_message_to_zep"


def _call_sites() -> list[tuple[str, int, ast.Call]]:
    sites: list[tuple[str, int, ast.Call]] = []
    # Not only the app: an ops harness that calls the writer without ``source``
    # fails at its first memory write (the quick-prompt eval did).
    paths = [*sorted((REPO / "app").rglob("*.py")), *sorted((REPO / ".agents").rglob("*.py"))]
    for path in paths:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            name = getattr(node.func, "id", None) or getattr(node.func, "attr", None)
            direct = name == FUNC
            handed_off = any(getattr(a, "id", None) == FUNC for a in node.args)
            if direct or handed_off:
                sites.append((path.relative_to(REPO).as_posix(), node.lineno, node))
    return sites


def test_every_memory_write_names_a_known_source() -> None:
    sites = _call_sites()
    assert len(sites) >= 6, "the Shape, Brainstorm, voice and eval-harness write paths were all found"
    for path, line, call in sites:
        source = next((k.value for k in call.keywords if k.arg == "source"), None)
        assert isinstance(source, ast.Constant), f"{path}:{line} writes memory without source="
        assert source.value in MEMORY_SOURCES, f"{path}:{line} source={source.value!r}"


def test_the_source_lands_on_the_zep_message_and_an_unknown_one_is_refused() -> None:
    sent: list = []
    zep = SimpleNamespace(
        thread=SimpleNamespace(
            add_messages=lambda **kw: sent.append(kw) or SimpleNamespace(message_uuids=["ep-1"])
        )
    )
    assert save_shape_message_to_zep(zep, "t-1", "Tariffs delay deals.", source="teaching") == "ep-1"
    [message] = sent[0]["messages"]
    assert message.metadata == {"source": "teaching"}
    with pytest.raises(ValueError):
        save_shape_message_to_zep(zep, "t-1", "x", source="operator")
