"""Bucket trigger firings into the chart windows on the trigger page.

Windows are clock-aligned in the viewer's offset, not a rolling slice of UTC:
15 one-minute bars, 12 five-minute bars, or 7 local days. An event before the
oldest bar is dropped.
"""

from __future__ import annotations

from datetime import datetime, timezone

# bucket length in seconds, number of bars. The last bar is the current one.
SERIES_WINDOWS: dict[str, tuple[int, int]] = {
    "15m": (60, 15),
    "1h": (300, 12),
    "7d": (86400, 7),
}


def parse_event_time(value: object) -> datetime | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def series_buckets(
    times: list[object],
    *,
    now: datetime,
    window: str,
    tz_offset_min: int,
) -> list[dict[str, object]]:
    """One bar per slot, oldest first. ``start`` is the bar's UTC instant."""
    bucket_s, count = SERIES_WINDOWS[window]
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    now = now.astimezone(timezone.utc)
    offset_min = max(-840, min(840, int(tz_offset_min)))
    offset_s = offset_min * 60
    local_now = now.timestamp() + offset_s
    current_start = local_now - (local_now % bucket_s)
    first_start = current_start - (count - 1) * bucket_s
    counts = [0] * count
    for value in times:
        instant = parse_event_time(value)
        if instant is None:
            continue
        index = int((instant.timestamp() + offset_s - first_start) // bucket_s)
        if 0 <= index < count:
            counts[index] += 1
    bars: list[dict[str, object]] = []
    for index, total in enumerate(counts):
        start = datetime.fromtimestamp(
            first_start + index * bucket_s - offset_s,
            tz=timezone.utc,
        )
        bars.append(
            {
                "start": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "count": total,
            }
        )
    return bars
