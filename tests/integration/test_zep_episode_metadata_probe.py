"""Probe: does message metadata survive into the episode the orchestrator reads?

Teaching provenance (``source`` = teaching | thesis | chat) is written as Zep
message metadata by ``save_shape_message_to_zep`` and read back from
``graph.episode.get_by_user_id`` by the orchestrator's memory load. This probe
proves that round trip against the real Zep project on a throwaway user, which
it deletes afterwards. It needs a real credential, so it lives at this tier and
CI never runs it.

    python -m pytest tests/integration/test_zep_episode_metadata_probe.py -q
"""
from __future__ import annotations

import os
import time
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _zep_key() -> str:
    key = os.environ.get("ZEP_API_KEY", "").strip()
    if key:
        return key
    env = ROOT / ".env"
    if env.is_file():
        for line in env.read_text(encoding="utf-8").splitlines():
            if line.startswith("ZEP_API_KEY="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    return ""


# optional: needs a real Zep key; absent on CI and on a laptop without .env.
@pytest.mark.optional
def test_message_metadata_round_trips_into_the_episode() -> None:
    key = _zep_key()
    if not key:
        pytest.skip("ZEP_API_KEY not set")
    from zep_cloud.client import Zep
    from zep_cloud.types import Message

    zep = Zep(api_key=key)
    user_id = f"probe-provenance-{uuid.uuid4().hex[:10]}"
    thread_id = f"{user_id}-t"
    zep.user.add(user_id=user_id)
    try:
        zep.thread.create(thread_id=thread_id, user_id=user_id)
        zep.thread.add_messages(
            thread_id,
            messages=[
                Message(
                    role="user",
                    content="Probe: tariff headlines delay trade deals.",
                    metadata={"source": "teaching"},
                )
            ],
        )
        episodes = []
        for _ in range(20):
            episodes = list(zep.graph.episode.get_by_user_id(user_id, lastn=10).episodes or [])
            if episodes:
                break
            time.sleep(1.5)
        assert episodes, "no episode appeared for the probe message"
        metadata = [dict(getattr(e, "metadata", None) or {}) for e in episodes]
        assert any(m.get("source") == "teaching" for m in metadata), metadata
    finally:
        zep.user.delete(user_id)
