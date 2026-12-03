"""Live stop-losses, indexed by the token they are priced on.

Polymarket has no stop order. A SELL limit under the bid fills at the bid at
once, and the resting take-profit SELL already holds the shares, so a stop
cannot be placed on the venue. The control plane watches the held token's best
bid instead and sells when it reaches the position's own ``stop_loss``.

This module is the pure half of that: which stored rows carry a stop worth
watching, which of them a quote trips, and how the watched tokens are packed
into feed subscriptions. ``trading.stop_watcher`` owns the socket, the database
and the orders.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

#: The claim a stop exit holds on its row while it unwinds. Every other live
#: exit path leaves a row in this state alone (see ``trading.intent_processor``).
STATUS_STOPPING = "stopping"
#: Live statuses whose shares are confirmed on the venue and not already being
#: unwound. ``pending_settlement`` is an exit that was deferred: it stays
#: watched, so the next breach retries it.
WATCHED_STATUSES = frozenset({"matched", "partial", "pending_settlement"})


@dataclass(frozen=True)
class StopEntry:
    """One open live position's stop, priced on the token it holds."""

    position_id: str
    user_id: str
    agent_id: str
    condition_id: str
    token_id: str
    #: In the held outcome's own price, so the held token's bid trips it with
    #: no YES/NO crossing: each outcome has its own book.
    threshold: float


def stop_loss_price(exit_plan: Any) -> float | None:
    """The position's own stop in the held outcome's price; ``None`` when unreadable."""
    for rule in exit_plan or []:
        if not isinstance(rule, dict):
            continue
        if str(rule.get("type") or "").strip().lower() != "stop_loss":
            continue
        try:
            price = float(rule.get("threshold"))
        except (TypeError, ValueError):
            continue
        if 0.0 < price < 1.0:
            return price
    return None


def row_position_id(row: dict[str, Any]) -> str:
    """A stored ``agent_markets`` row's position id (the DTO's id is its ``market_id``)."""
    return str(row.get("market_id") or row.get("position_id") or "").strip()


def _timestamp(value: Any) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def stop_entry_from_row(
    row: dict[str, Any], *, stale_before: datetime | None = None
) -> StopEntry | None:
    """The stop a stored row carries, or ``None`` when there is nothing to watch.

    Watched: a live, open row with confirmed shares, a held token and a readable
    stop. The agent's own status does not matter — a paused agent's position is
    still real money. A row another exit already claimed (``stopping``) is left
    alone unless its claim is older than ``stale_before``: that claimant died
    mid-exit, and the stop must not be lost with it.
    """
    if str(row.get("trading_mode") or "").strip().lower() != "live":
        return None
    if str(row.get("status") or "").strip().lower() != "open":
        return None
    status = str(row.get("live_order_status") or "").strip().lower()
    if status == STATUS_STOPPING:
        claimed_at = _timestamp(row.get("updated_at"))
        if stale_before is None or claimed_at is None or claimed_at >= stale_before:
            return None
    elif status not in WATCHED_STATUSES:
        return None
    position_id = row_position_id(row)
    token_id = str(row.get("token_id") or "").strip()
    if not position_id or not token_id:
        return None
    try:
        shares = float(row.get("shares") or 0.0)
    except (TypeError, ValueError):
        return None
    if shares <= 0:
        return None
    threshold = stop_loss_price(row.get("exit_plan"))
    if threshold is None:
        return None
    return StopEntry(
        position_id=position_id,
        user_id=str(row.get("user_id") or ""),
        agent_id=str(row.get("agent_id") or ""),
        condition_id=str(row.get("condition_id") or "").strip().lower(),
        token_id=token_id,
        threshold=threshold,
    )


class StopIndex:
    """Open stops by token, plus the debounce that keeps one wick from selling.

    A quote at or under a token's highest stop opens a breach. The breach trips
    after ``confirm_quotes`` consecutive breaching quotes, or once it has lasted
    ``confirm_s`` (``due``) — a streamed book that has not moved since is still
    breaching. A tripped stop leaves the index, so it is returned exactly once.
    """

    def __init__(self, *, confirm_quotes: int = 2, confirm_s: float = 2.0) -> None:
        self._confirm_quotes = max(1, int(confirm_quotes))
        self._confirm_s = max(0.0, float(confirm_s))
        self._entries: dict[str, StopEntry] = {}
        self._by_token: dict[str, dict[str, StopEntry]] = {}
        self._highest: dict[str, float] = {}
        self._bids: dict[str, float | None] = {}
        #: token -> (breach start, breaching quotes seen)
        self._breach: dict[str, tuple[float, int]] = {}

    def __len__(self) -> int:
        return len(self._entries)

    def __contains__(self, position_id: object) -> bool:
        return position_id in self._entries

    def tokens(self) -> set[str]:
        return set(self._by_token)

    def breached(self) -> set[str]:
        """Tokens with a breach still waiting for its confirmation."""
        return set(self._breach)

    # -- membership ------------------------------------------------------------

    def put(self, entry: StopEntry) -> None:
        old = self._entries.get(entry.position_id)
        if old == entry:
            return
        if old is not None and old.token_id != entry.token_id:
            self.remove(entry.position_id)
        self._entries[entry.position_id] = entry
        stops = self._by_token.setdefault(entry.token_id, {})
        stops[entry.position_id] = entry
        self._highest[entry.token_id] = max(e.threshold for e in stops.values())

    def remove(self, position_id: str) -> StopEntry | None:
        entry = self._entries.pop(position_id, None)
        if entry is None:
            return None
        stops = self._by_token.get(entry.token_id) or {}
        stops.pop(position_id, None)
        if stops:
            self._highest[entry.token_id] = max(e.threshold for e in stops.values())
        else:
            # The token's last stop: nothing about it is worth keeping.
            for table in (self._by_token, self._highest, self._bids, self._breach):
                table.pop(entry.token_id, None)
        return entry

    def replace(self, entries: list[StopEntry]) -> None:
        """Swap in a full reload, keeping quotes and breaches of tokens still watched."""
        bids, breach = self._bids, self._breach
        self._entries, self._by_token, self._highest = {}, {}, {}
        self._bids, self._breach = {}, {}
        for entry in entries:
            self.put(entry)
        self._bids = {t: b for t, b in bids.items() if t in self._by_token}
        self._breach = {t: b for t, b in breach.items() if t in self._by_token}

    def apply_row(self, row: dict[str, Any], *, stale_before: datetime | None = None) -> None:
        """Bring one changed stored row's stop up to date (or drop it)."""
        entry = stop_entry_from_row(row, stale_before=stale_before)
        if entry is None:
            self.remove(row_position_id(row))
        else:
            self.put(entry)

    # -- quotes ----------------------------------------------------------------

    def clear_quotes(self) -> None:
        """The feed's books are stale (a resync): forget every bid until fresh ones arrive."""
        self._bids.clear()
        self._breach.clear()

    def quote(self, token_id: str, bid: float | None, now: float) -> list[StopEntry]:
        """Record a held token's best bid; return the stops it trips.

        ``None`` is an empty bid side. There is nothing to sell into, so it
        trips nothing.
        """
        if token_id not in self._by_token:
            return []
        self._bids[token_id] = bid
        if bid is None:
            return []
        if bid > self._highest[token_id]:
            self._breach.pop(token_id, None)
            return []
        since, seen = self._breach.get(token_id, (now, 0))
        seen += 1
        self._breach[token_id] = (since, seen)
        if seen < self._confirm_quotes and now - since < self._confirm_s:
            return []
        return self._trip(token_id, bid)

    def due(self, now: float, *, among: set[str] | None = None) -> list[StopEntry]:
        """Stops whose breach has lasted ``confirm_s`` with no quote to clear it.

        ``among`` limits this to tokens whose silence means "unchanged" — a
        streamed book. A token priced only by occasional polling confirms on
        its next quote instead.
        """
        tripped: list[StopEntry] = []
        for token_id, (since, _seen) in list(self._breach.items()):
            if among is not None and token_id not in among:
                continue
            bid = self._bids.get(token_id)
            if bid is not None and now - since >= self._confirm_s:
                tripped.extend(self._trip(token_id, bid))
        return tripped

    def _trip(self, token_id: str, bid: float) -> list[StopEntry]:
        stops = self._by_token.get(token_id) or {}
        hit = sorted(
            (e for e in stops.values() if e.threshold >= bid),
            key=lambda e: (-e.threshold, e.position_id),
        )
        self._breach.pop(token_id, None)
        for entry in hit:
            self.remove(entry.position_id)
        return hit

    def ranked(self) -> list[str]:
        """Every watched token, nearest its highest stop first; unpriced ones lead."""

        def distance(token_id: str) -> tuple[int, float, str]:
            bid = self._bids.get(token_id)
            if bid is None:
                return (0, 0.0, token_id)
            return (1, bid - self._highest[token_id], token_id)

        return sorted(self._by_token, key=distance)


class SubscriptionBuckets:
    """Watched tokens packed into feed subscriptions, with no dead slots.

    Predexon's orderbook channel cannot edit a subscription, only replace it,
    and a replacement re-sends a snapshot for every token it carries. So tokens
    are spread across every subscription allowed — one change resnapshots
    ``tokens / buckets`` markets, not a full bucket — and a token that no longer
    has a stop leaves its bucket on the very next plan, freeing its item.
    """

    def __init__(self, *, max_buckets: int, per_bucket: int, max_tokens: int | None = None) -> None:
        self.max_buckets = max(1, int(max_buckets))
        self.per_bucket = max(1, int(per_bucket))
        ceiling = self.max_buckets * self.per_bucket
        self.capacity = ceiling if max_tokens is None else max(0, min(ceiling, int(max_tokens)))
        self._buckets: list[set[str]] = []
        self._where: dict[str, int] = {}

    def members(self, index: int) -> frozenset[str]:
        return frozenset(self._buckets[index]) if 0 <= index < len(self._buckets) else frozenset()

    def planned(self) -> set[str]:
        return set(self._where)

    def plan(self, desired: list[str], *, rerank: bool = True) -> dict[int, frozenset[str]]:
        """Fit ``desired`` (most urgent first) and return each bucket that changed.

        Over capacity, ``rerank`` takes the ``capacity`` most urgent tokens.
        Without it, tokens already placed keep their place and only freed room
        is refilled, so ordinary price moves do not churn subscriptions.
        """
        live = set(desired)
        if rerank:
            wanted = set(desired[: self.capacity])
        else:
            wanted = {token for token in self._where if token in live}
            for token in desired:
                if len(wanted) >= self.capacity:
                    break
                wanted.add(token)

        changed: set[int] = set()
        for token, index in list(self._where.items()):
            if token not in wanted:
                self._buckets[index].discard(token)
                del self._where[token]
                changed.add(index)
        for token in desired:
            if token not in wanted or token in self._where:
                continue
            index = self._roomiest()
            if index is None:
                break
            self._buckets[index].add(token)
            self._where[token] = index
            changed.add(index)
        return {index: frozenset(self._buckets[index]) for index in sorted(changed)}

    def _roomiest(self) -> int | None:
        """An emptied bucket first, then a new one while allowed, then the least loaded."""
        least = (
            min(range(len(self._buckets)), key=lambda i: (len(self._buckets[i]), i))
            if self._buckets
            else None
        )
        if least is not None and not self._buckets[least]:
            return least
        if len(self._buckets) < self.max_buckets:
            self._buckets.append(set())
            return len(self._buckets) - 1
        if least is not None and len(self._buckets[least]) < self.per_bucket:
            return least
        return None
