"""What a Brainstorm conversation is about, kept between turns without an LLM.

A follow-up names nothing: "what's the smart money on it?", "and the news?".
Routing, tool planning and graph search read only the current message, so a
follow-up asked the tools for "smart money" and "news", and a smart-money
lookup with no condition id in the message failed outright. The working set
carries the markets the conversation has looked at and the subjects it has
named, updated from each turn's own message and tool results, so a follow-up
resolves to them. Each chat has its own; a new chat starts empty.

Pure: every input is an argument.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Iterable, Sequence

from chat.brainstorm.search_terms import search_keywords

MAX_MARKETS = 10
MAX_SUBJECTS = 10
#: Words a subject keeps: enough to search on, short enough to sit in a query.
SUBJECT_WORDS = 4
MAX_TITLE_CHARS = 160
MAX_THESIS_CHARS = 400
MAX_SUMMARY_CHARS = 2400
#: Markets the reply sees; the tools can reach all of them.
REPLY_MARKETS = 5

# A Polymarket condition id: 0x followed by 64 hex digits.
_CONDITION_ID_RE = re.compile(r"(?<![0-9A-Za-z:_])0x[0-9a-fA-F]{64}(?![0-9A-Za-z])")
_FULL_CONDITION_ID_RE = re.compile(r"^0x[0-9a-fA-F]{64}$")

# Words that say which tool or angle a follow-up wants, not what it is about.
# ``search_keywords`` already drops request words ("what", "it", "the") and
# market vocabulary ("odds", "price", "market").
_FOLLOW_UP_WORDS = frozenset({
    # smart money and positioning
    "smart", "money", "wallet", "wallets", "whale", "whales", "holder", "holders",
    "trader", "traders", "buyer", "buyers", "seller", "sellers", "positioning",
    "positioned", "flow", "flows", "leaderboard", "pnl", "sentiment",
    "buying", "selling", "bought", "sold", "accumulating",
    # news and social
    "headline", "headlines", "article", "articles", "update", "updates",
    "breaking", "said", "saying", "social", "talking", "chart", "charts",
    # conversational follow-ups
    "more", "else", "again", "also", "then", "them", "they", "those", "these",
    "its", "their", "one", "ones", "same", "think", "thoughts", "view", "views",
    "take", "opinion", "happening", "going", "deeper", "dig", "explain",
    "expand", "elaborate", "compare", "versus", "vs", "like", "just", "ok",
    "okay", "yeah", "sure", "thanks", "first", "second", "last", "previous",
    "earlier", "above", "mean", "means", "doing", "look", "looks", "looking",
})


@dataclass(frozen=True)
class MarketRef:
    """A market the conversation has seen, as it was when seen."""

    condition_id: str
    title: str
    yes_price: float | None = None
    seen_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "condition_id": self.condition_id,
            "title": self.title,
            "yes_price": self.yes_price,
            "seen_at": self.seen_at,
        }

    @classmethod
    def from_dict(cls, raw: Any) -> MarketRef | None:
        if not isinstance(raw, dict):
            return None
        condition_id = _condition_id(raw.get("condition_id"))
        title = str(raw.get("title") or "").strip()[:MAX_TITLE_CHARS]
        if not condition_id or not title:
            return None
        return cls(
            condition_id=condition_id,
            title=title,
            yes_price=_probability(raw.get("yes_price")),
            seen_at=str(raw.get("seen_at") or ""),
        )


@dataclass(frozen=True)
class WorkingSet:
    """Markets (newest first), subjects (newest first) and the working thesis."""

    markets: tuple[MarketRef, ...] = ()
    subjects: tuple[str, ...] = ()
    thesis: str = ""

    def is_empty(self) -> bool:
        return not (self.markets or self.subjects or self.thesis)

    def to_dict(self) -> dict[str, Any]:
        return {
            "markets": [market.to_dict() for market in self.markets],
            "subjects": list(self.subjects),
            "thesis": self.thesis,
        }

    @classmethod
    def from_dict(cls, raw: Any) -> WorkingSet:
        """Lenient: a stored row may predate a field, so junk entries drop."""
        if not isinstance(raw, dict):
            return cls()
        markets = [MarketRef.from_dict(item) for item in raw.get("markets") or []]
        subjects = [
            str(item).strip() for item in raw.get("subjects") or [] if isinstance(item, str)
        ]
        return cls(
            markets=_newest_first([m for m in markets if m], (), _market_key, MAX_MARKETS),
            subjects=_newest_first([s for s in subjects if s], (), str.casefold, MAX_SUBJECTS),
            thesis=str(raw.get("thesis") or "").strip()[:MAX_THESIS_CHARS],
        )

    def updated(
        self,
        *,
        user_message: str,
        market_cards: Iterable[dict[str, Any]] = (),
        thesis: str | None = None,
        subjects: Sequence[str] = (),
        seen_at: datetime,
    ) -> WorkingSet:
        """This set after one turn: its markets and subjects go first.

        ``subjects`` are the ones the turn classifier named; without them the
        message's own search words stand in.
        """
        seen = seen_at.isoformat()
        markets = [ref for ref in (market_ref(card, seen) for card in market_cards) if ref]
        named = [" ".join(s.split()[:SUBJECT_WORDS]) for s in subjects if s.strip()]
        if not named:
            subject = turn_subject(user_message)
            named = [subject] if subject else []
        return WorkingSet(
            markets=_newest_first(markets, self.markets, _market_key, MAX_MARKETS),
            subjects=_newest_first(named, self.subjects, str.casefold, MAX_SUBJECTS),
            thesis=(thesis or "").strip()[:MAX_THESIS_CHARS] or self.thesis,
        )

    def merged_over(self, older: WorkingSet) -> WorkingSet:
        """This set first, then what only ``older`` holds."""
        return WorkingSet(
            markets=_newest_first(self.markets, older.markets, _market_key, MAX_MARKETS),
            subjects=_newest_first(self.subjects, older.subjects, str.casefold, MAX_SUBJECTS),
            thesis=self.thesis or older.thesis,
        )


def _market_key(market: MarketRef) -> str:
    return market.condition_id


def _newest_first(new: Iterable[Any], old: Iterable[Any], key: Any, limit: int) -> tuple:
    kept: dict[Any, Any] = {}
    for item in [*new, *old]:
        kept.setdefault(key(item), item)
    return tuple(list(kept.values())[:limit])


def _condition_id(value: Any) -> str:
    text = str(value or "").strip()
    return text.lower() if _FULL_CONDITION_ID_RE.match(text) else ""


def _probability(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if 0.0 <= number <= 1.0 else None


def _yes_price(card: dict[str, Any]) -> float | None:
    prices = card.get("outcomePrices") or card.get("outcome_prices")
    if isinstance(prices, str):
        try:
            prices = json.loads(prices)
        except ValueError:
            prices = None
    if isinstance(prices, list) and prices:
        return _probability(prices[0])
    for key in ("yes_price", "probability"):
        if card.get(key) is not None:
            return _probability(card.get(key))
    return None


def market_ref(card: dict[str, Any], seen_at: str) -> MarketRef | None:
    """A market card from this turn's tools, as the working set keeps it."""
    if not isinstance(card, dict):
        return None
    condition_id = _condition_id(card.get("conditionId") or card.get("condition_id"))
    title = str(card.get("question") or card.get("title") or "").strip()[:MAX_TITLE_CHARS]
    if not condition_id or not title:
        return None
    return MarketRef(condition_id, title, _yes_price(card), seen_at)


def turn_subject(message: str) -> str:
    """The subject a message names, as search words; "" for a bare follow-up."""
    words = [
        word
        for word in search_keywords(message, "markets", max_words=16).split()
        if word.lstrip("$#") not in _FOLLOW_UP_WORDS
    ]
    return " ".join(words[:SUBJECT_WORDS])


def with_subject(message: str, subjects: Sequence[str]) -> str:
    """The message, plus the conversation's latest subject when it names none.

    For search queries only: routing still reads the user's own words.
    """
    text = (message or "").strip()
    if not subjects or turn_subject(text):
        return text
    return f"{text} ({subjects[0]})"


# Words that point back at a market already on the table.
_MARKET_REFERENCE_RE = re.compile(
    r"\b(?:it|this|that|these|those|same|the\s+(?:market|contract|one))\b", re.I
)


def smart_money_market(markets: Sequence[MarketRef], message: str) -> str | None:
    """The market a smart-money question is about; ``None`` to scan across markets.

    "Smart money on it?" means the market just discussed, and "smart money on
    the Hormuz market" the one that shares its words. "What are smart wallets
    buying?" names no market and points at none, so it asks across all of them.
    """
    if (
        not condition_ids_in(message)
        and not turn_subject(message)
        and not _MARKET_REFERENCE_RE.search(message or "")
    ):
        return None
    return resolve_market(markets, message)


def condition_ids_in(message: str) -> list[str]:
    return list(dict.fromkeys(ref.lower() for ref in _CONDITION_ID_RE.findall(message or "")))


def resolve_market(markets: Sequence[MarketRef], message: str) -> str | None:
    """The condition id a message refers to: its own, else the conversation's.

    A message that names no subject means the market just discussed. One that
    names a subject means the newest market whose title shares a word with
    it; ``None`` when none does, so the caller discovers the market instead of
    answering about the wrong one.
    """
    explicit = condition_ids_in(message)
    if explicit:
        return explicit[0]
    if not markets:
        return None
    subject = turn_subject(message)
    if not subject:
        return markets[0].condition_id
    words = set(subject.split())

    def overlap(market: MarketRef) -> int:
        return len(words & set(search_keywords(market.title, "markets", max_words=32).split()))

    best = max(markets, key=overlap)
    return best.condition_id if overlap(best) else None


def _price_text(market: MarketRef) -> str:
    if market.yes_price is None:
        return ""
    percent = f"{market.yes_price * 100:.1f}".rstrip("0").rstrip(".")
    when = _seen_text(market.seen_at)
    return f"YES {percent}%" + (f" when seen {when}" if when else "")


def _seen_text(seen_at: str) -> str:
    try:
        seen = datetime.fromisoformat(seen_at)
    except ValueError:
        return ""
    return seen.strftime("%b %d %H:%M UTC")


def _market_lines(markets: Sequence[MarketRef], *, with_ids: bool) -> list[str]:
    lines = []
    for market in markets:
        bits = [f'"{market.title}"']
        price = _price_text(market)
        if price:
            bits.append(price)
        if with_ids:
            bits.append(f"condition_id {market.condition_id}")
        lines.append("- " + " · ".join(bits))
    return lines


def render_for_reply(working_set: WorkingSet) -> str:
    """The compact block the reply reads each turn, after the cached prefix."""
    if working_set.is_empty():
        return ""
    lines = [
        "What this conversation has covered so far. Prices are as they were "
        "when seen, not live: quote live numbers only from <live_data>."
    ]
    if working_set.markets:
        lines.append("Markets, newest first:")
        lines.extend(_market_lines(working_set.markets[:REPLY_MARKETS], with_ids=False))
    if working_set.subjects:
        lines.append("Subjects: " + "; ".join(working_set.subjects))
    if working_set.thesis:
        lines.append(f"Working thesis: {working_set.thesis}")
    return "<session_context>\n" + "\n".join(lines) + "\n</session_context>"


def render_for_planner(working_set: WorkingSet) -> str:
    """What the tool planner may resolve "it" or "that market" against."""
    if not (working_set.markets or working_set.subjects):
        return ""
    lines = [
        "Earlier in this conversation. Use these only when the question refers "
        "back to them; a condition_id must be copied from here or the question."
    ]
    if working_set.markets:
        lines.append("Markets, newest first:")
        lines.extend(_market_lines(working_set.markets, with_ids=True))
    if working_set.subjects:
        lines.append("Subjects: " + "; ".join(working_set.subjects))
    return "\n".join(lines)


def render_session_memory(summary: str) -> str:
    """The cached block for this chat's turns the history window no longer shows.

    Changes only when turns fold out of the window, so it sits in the cached
    prefix ahead of the history.
    """
    own = (summary or "").strip()
    if not own:
        return ""
    return (
        "<session_memory>\nEarlier in this chat, before the turns shown below:\n"
        + own
        + "\n</session_memory>"
    )
