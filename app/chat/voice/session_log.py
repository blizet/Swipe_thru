"""Content-free JSONL timing log for an active WebSocket voice session."""
from __future__ import annotations

import asyncio
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID

from loguru import logger


def _log_directory() -> Path:
    configured = os.getenv("VOICE_METRICS_LOG_DIR", "").strip()
    if configured:
        return Path(configured).expanduser().resolve()
    return Path(__file__).resolve().parents[3] / "data" / "logs" / "voice"


def _append_lines(path: Path, lines: list[str]) -> None:
    with path.open("a", encoding="utf-8") as handle:
        handle.writelines(lines)


class VoiceSessionLog:
    """Queue small, structured observations without disk I/O on audio frames."""

    def __init__(self, session_id: str) -> None:
        self.session_id = str(UUID(session_id))
        self.path = _log_directory() / f"session-{self.session_id}.jsonl"
        self._queue: asyncio.Queue[str | None] = asyncio.Queue(maxsize=2048)
        self._writer: asyncio.Task[None] | None = None
        self._closed = False
        self._dropped = 0

    async def start(self) -> bool:
        try:
            await asyncio.to_thread(self._prepare_file)
        except OSError as exc:
            logger.warning("[Voice timing] session log unavailable: {}", exc)
            return False
        self._writer = asyncio.create_task(self._write_loop())
        return True

    def _prepare_file(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.touch(exist_ok=True)

    def emit(self, event: str, **fields: str | int | float | bool) -> None:
        if self._writer is None or self._closed:
            return
        record = {
            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
            "session_id": self.session_id,
            "event": event,
            **fields,
        }
        try:
            self._queue.put_nowait(json.dumps(record, separators=(",", ":")) + "\n")
        except asyncio.QueueFull:
            self._dropped += 1

    def emit_record(self, record: dict) -> None:
        """Queue a record that already carries its own envelope and fields
        (``chat.voice.turn_trace`` builds and sanitizes those)."""
        if self._writer is None or self._closed:
            return
        try:
            self._queue.put_nowait(json.dumps(record, separators=(",", ":")) + "\n")
        except asyncio.QueueFull:
            self._dropped += 1

    async def _write_loop(self) -> None:
        try:
            while True:
                first = await self._queue.get()
                if first is None:
                    break
                lines = [first]
                while not self._queue.empty():
                    line = self._queue.get_nowait()
                    if line is None:
                        # close() queues the sentinel after every earlier event.
                        await asyncio.to_thread(_append_lines, self.path, lines)
                        return
                    lines.append(line)
                await asyncio.to_thread(_append_lines, self.path, lines)
        except OSError as exc:
            logger.warning("[Voice timing] session log write failed: {}", exc)

    async def close(self) -> None:
        if self._writer is None or self._closed:
            return
        if self._dropped:
            self.emit("log_events_dropped", count=self._dropped)
        self._closed = True
        await self._queue.put(None)
        await self._writer
