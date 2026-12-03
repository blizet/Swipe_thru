"""Which Brainstorm messages are market lookups, and the pure parts of answering them.

"Show me markets related to geopolitics" used to reach ``find_markets``, which
searches market titles; no title contains "geopolitics", so the reply said no
markets exist. A category is a tag, not a word in a title. Ported from the
Polymarket desk (commit 5fbbc26, ``app/polymarket/market_tools``):

* a named category offers its most active sub-topics as chips first;
* "what's trending" offers the most active categories as chips;
* "show me markets" / "what's hot" lists the most active markets;
* a name that spans several categories ("Elon Musk") offers those areas as
  chips; a name that sits in one goes straight to that category's markets;
* a picked set of chips fetches each pick's markets and shares the list
  between them.

Rankings use 24-hour volume. Pure: every input is an argument.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from chat.brainstorm.market_groups import dedupe_markets, market_key, market_volume

#: Polymarket's navigation categories (the desk's list); "Trending" is its own path.
CATEGORIES: tuple[str, ...] = (
    "Politics", "Geopolitics", "Crypto", "Sports", "Tech", "Culture", "Finance",
    "Economy", "Elections", "Esports", "Weather", "World Cup", "Breaking", "Iran",
    "Mentions",
)
#: The broad categories. The narrower ones (Iran, Elections, World Cup) are
#: also sub-topics of a broad one, so a ranking of sub-topics keeps them.
_BROAD_CATEGORIES = frozenset(
    {
        "politics", "geopolitics", "crypto", "sports", "tech", "culture", "finance",
        "economy",
        # Polymarket's other top-level sections, which Explore shelves.
        "world", "business", "science", "pop culture", "pop-culture",
    }
)
#: Only broad words: a specific name is an entity, not a category.
_ALIASES: dict[str, tuple[str, ...]] = {
    "Trending": ("trending", "hot", "popular"),
    "World Cup": ("world cup", "fifa"),
    "Breaking": ("breaking", "breaking news"),
    "Politics": ("politics", "political"),
    "Sports": ("sports", "sport"),
    "Crypto": ("crypto", "cryptocurrency"),
    "Esports": ("esports", "e sports", "gaming"),
    "Iran": ("iran", "iranian"),
    "Finance": ("finance", "financial", "stocks", "rates"),
    "Geopolitics": ("geopolitics", "geopolitical", "global tensions"),
    "Tech": ("tech", "technology", "artificial intelligence"),
    "Culture": ("culture", "entertainment", "movies", "music"),
    "Economy": ("economy", "economic", "gdp", "inflation", "recession"),
    "Weather": ("weather", "hurricane", "storm"),
    "Mentions": ("mentions", "celebrity", "celebrities"),
    "Elections": ("election", "elections", "vote", "voting"),
}

#: Markets one reply lists at most.
RESULT_LIMIT = 25
#: Markets a category's or the whole site's ranking is drawn from.
SAMPLE_LIMIT = 100
#: Markets a name is sampled with to see which categories it spans.
ENTITY_SAMPLE_LIMIT = 50
SUBTOPIC_CHIPS = 5
AREA_CHIPS = 5
DOMINANT_SHARE = 0.75
SECONDARY_MAX_SHARE = 0.20
RELEVANCE_FLOOR = 0.02
ALL_CHIP_LABEL = "All of the above"
_MAX_SELECTIONS = 10
_MAX_TAGS_PER_SELECTION = 10

#: Tags that group markets for Polymarket's own pages, not by subject.
_GENERIC_TAGS = frozenset({
    "all", "recurring", "featured", "hide from new", "new", "trending", "breaking",
    "earn 4%", "rewards", "daily", "weekly", "monthly", "yearly", "games",
})

_STOP_WORDS = frozenset({
    "a", "about", "all", "an", "and", "any", "are", "bring", "but", "can", "could",
    "do", "does", "explore", "fetch", "find", "for", "from", "get", "give", "grab",
    "have", "how", "i", "im", "in", "is", "it", "like", "list", "live", "load", "look",
    "market", "markets", "me", "my", "need", "no", "not", "of", "on", "open", "or",
    "please", "polymarket", "predexon", "prediction", "pull", "related", "see", "show",
    "some", "tell", "that", "the", "there", "they", "this", "to", "up", "us", "want",
    "we", "what", "when", "where", "which", "who", "why", "with", "would", "you", "your",
    "contract", "contracts", "bets", "around", "regarding", "covering", "tied",
    "ok", "okay", "hey", "just", "let", "wanna", "love", "also", "cover", "covers",
})
_TRENDING_WORDS = frozenset({
    "active", "area", "areas", "biggest", "categories", "category", "currently",
    "domain", "domains", "high", "hot", "hottest", "liquid", "movers", "mover", "most",
    "now", "popular", "right", "today", "trending", "volume",
})
_GENERIC_TRENDING_RE = tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        r"\bshow\s+me\s+(?:some\s+)?markets?\b",
        r"\bhottest\s+markets?\b",
        r"\btrending\s+markets?\b",
        r"\bwhat(?:'s|s)\s+hot(?:\s+right\s+now)?\b",
        r"\bmost\s+active\s+markets?\b",
        r"\bhigh[-\s]?volume\s+markets?\b",
        r"\bmost\s+liquid\s+markets?\b",
    )
)
_TRENDING_CATEGORY_RE = tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        r"\bwhat(?:'s|s|\s+are)\s+(?:the\s+)?(?:hottest|trending)\s+categor",
        r"\bhottest\s+categor",
        r"\btrending\s+categor",
        r"\bwhat\s+categor(?:y|ies)\s+are\s+active",
        r"\bwhat(?:'s|s)\s+trending\b",
        r"\bwhich\s+categor(?:y|ies)\b",
        r"\bactive\s+categor(?:y|ies)\b",
    )
)
#: Words that may open a request before its verb: "ok, can you show me ...".
_REQUEST_LEAD = (
    r"(?:^|[.?!;:,]\s*)"
    r"(?:(?:ok(?:ay)?|now|so|and|then|also|hey|just|please|pls|"
    r"(?:can|could|would|will)\s+(?:you|i|we)|may\s+i|let\s+me|help\s+me|"
    r"i\s+(?:want|need)\s+to|i\s+wanna|i(?:'d|\s+would)\s+(?:like|love)\s+to)\s+){0,3}"
)
#: An explicit ask to see markets: "show me markets related to X", "fetch me
#: the Iran markets", "which markets cover the Fed", a bare "crypto markets".
#: A message that only mentions markets or contracts in passing is not one: a
#: pasted thesis ("ceasefire contracts resolve on a defined agreement") opened
#: the topic picker when it should have been stress-tested.
_LISTING_RE = re.compile(
    _REQUEST_LEAD
    + r"(?:show|find|list|give|get|see|browse|explore|pull|fetch|bring|load|open|display)\b"
    r"[^.?!]{0,60}?\b(?:markets?|polymarket)\b"
    r"|(?:^|[.?!;:]\s*)(?:what|which|any|are\s+there)\s+"
    r"(?!(?:do|does|did|would|will|could|should|can)\b)(?:[\w&'-]+\s+){0,3}?markets?\b"
    r"|^\s*(?:[\w&'-]+\s+){0,3}markets?\s*[?.!]*\s*$",
    re.IGNORECASE,
)
#: One contract's price or book: the snapshot path answers that.
_DETAIL_RE = re.compile(
    r"\b(?:priced|pricing|current\s+(?:price|odds)|yes\s+price|order\s*book|"
    r"(?:best\s+)?(?:bid|ask)|spread|depth|recent\s+(?:trades|fills))\b",
    re.IGNORECASE,
)
# A Polymarket condition id: 0x followed by 64 hex digits.
_CONDITION_ID_RE = re.compile(r"(?<![0-9A-Za-z:_])0x[0-9a-fA-F]{64}(?![0-9A-Za-z])")
_WALLET_RE = re.compile(r"\b0x[0-9a-fA-F]{40}\b")


def _normalized(text: str) -> str:
    return re.sub(r"[^a-z0-9&]+", " ", re.sub(r"['’]", " ", (text or "").lower())).strip()


def _tokens(text: str) -> set[str]:
    return set(_normalized(text).split())


def _names(category: str, text: str) -> bool:
    normalized = _normalized(text)
    tokens = set(normalized.split())
    if category.lower() in tokens:
        return True
    for term in _ALIASES.get(category, (category.lower(),)):
        if (" " in term and term in normalized) or term in tokens:
            return True
    return False


def named_category(text: str) -> str | None:
    """The first category the text names, "Trending" included."""
    for category in ("Trending", *CATEGORIES):
        if _names(category, text):
            return category
    return None


def _topic_words(text: str) -> list[str]:
    return [
        word for word in _normalized(text).split()
        if len(word) >= 2 and word not in _STOP_WORDS and word not in _TRENDING_WORDS
    ]


def _words_beyond(text: str, category: str) -> list[str]:
    own = {category.lower(), *category.lower().split()}
    for term in _ALIASES.get(category, ()):
        own.update(term.split())
    return [word for word in _topic_words(text) if word not in own]


def topic_query(text: str, *, max_words: int = 3) -> str:
    """The name a listing asks about, as a literal title search."""
    words = [
        word for word in re.sub(r"[^a-z0-9&'\-]+", " ", (text or "").lower()).split()
        if word not in _STOP_WORDS
    ]
    return " ".join(words[:max_words])


@dataclass(frozen=True)
class LookupRequest:
    """``kind``: trending_categories, trending_markets, category or entity."""

    kind: str
    category: str = ""
    search: str = ""


def wallet_address(text: str) -> str | None:
    match = _WALLET_RE.search(text or "")
    if not match or _CONDITION_ID_RE.search(text or ""):
        return None
    return match.group(0).lower()


def classify_lookup(text: str) -> LookupRequest | None:
    """The market lookup a message asks for, or ``None`` for a normal turn."""
    message = (text or "").strip()
    if not message or _CONDITION_ID_RE.search(message) or _WALLET_RE.search(message):
        return None
    tokens = _tokens(message)
    category = named_category(message)
    lists_markets = bool(tokens & {"market", "markets"})

    if (
        not lists_markets
        and (category in (None, "Trending"))
        and not _topic_words(message)
        and any(pattern.search(message) for pattern in _TRENDING_CATEGORY_RE)
    ):
        return LookupRequest("trending_categories")
    listing = _LISTING_RE.search(message)
    if listing is None or _DETAIL_RE.search(message):
        return None
    # The ask alone: a thesis pasted ahead of "show me markets on X" is not
    # what the markets are searched for. An ask naming no subject ("Iran is
    # escalating. Show me markets") takes it from the rest of the message.
    ask = message[listing.start():].lstrip(" .?!;:,")
    if named_category(ask) in (None, "Trending") and not _topic_words(ask):
        ask = message
    category = named_category(ask)
    lists_markets = bool(_tokens(ask) & {"market", "markets"})
    if category in (None, "Trending") and not _topic_words(ask) and (
        lists_markets or any(pattern.search(ask) for pattern in _GENERIC_TRENDING_RE)
    ):
        return LookupRequest("trending_markets")
    if category and category != "Trending" and not _words_beyond(ask, category):
        return LookupRequest("category", category=category)
    search = topic_query(ask)
    return LookupRequest("entity", search=search) if len(search) >= 3 else None


# --------------------------------------------------------------------------
# Chips and what a pick asks for
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class Chip:
    display_label: str
    tags: tuple[str, ...]
    market_count: int = 0
    search: str | None = None

    @property
    def is_all(self) -> bool:
        return self.display_label.strip().lower() == ALL_CHIP_LABEL.lower()

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "display_label": self.display_label,
            "tags": list(self.tags),
            "market_count": self.market_count,
        }
        if self.search:
            payload["search"] = self.search
        return payload


@dataclass(frozen=True)
class Selection:
    tags: tuple[str, ...]
    display_label: str = ""
    search: str | None = None


def parse_selections(raw: Any) -> list[Selection]:
    """The chips a page submitted, bounded; malformed entries drop."""
    if not isinstance(raw, list):
        return []
    selections: list[Selection] = []
    for item in raw[:_MAX_SELECTIONS]:
        if not isinstance(item, dict):
            continue
        tags = tuple(
            str(tag).strip()[:80] for tag in (item.get("tags") or [])[:_MAX_TAGS_PER_SELECTION]
            if str(tag or "").strip()
        )
        if not tags:
            continue
        search = str(item.get("search") or "").strip()[:100] or None
        label = str(item.get("display_label") or item.get("label") or "").strip()[:120]
        selections.append(Selection(tags=tags, display_label=label or tags[0], search=search))
    return selections


def selections_from_chips(chips: list[Chip]) -> list[Selection]:
    return [
        Selection(tags=chip.tags, display_label=chip.display_label, search=chip.search)
        for chip in chips
        if chip.tags and not chip.is_all
    ]


_ALL_PICK_RE = re.compile(
    r"\b(?:all\s+of\s+(?:the\s+above|them|those|these)|all\s+(?:the\s+|those\s+|these\s+)?"
    r"(?:areas|categories|options)|everything|every\s+one|both(?:\s+of\s+them)?)\b",
    re.IGNORECASE,
)


def _chip_named(chip: Chip, text: str, normalized: str, words: set[str], skip: set[str]) -> bool:
    label = _normalized(chip.display_label)
    if label and f" {label} " in normalized:
        return True
    if chip.display_label in _ALIASES and _names(chip.display_label, text):
        return True
    terms = {
        word for word in label.split()
        if len(word) >= 3 and word not in _STOP_WORDS and word not in skip
    }
    for tag in chip.tags:
        tag_norm = _normalized(tag)
        if tag_norm and not set(tag_norm.split()) <= skip:
            terms.add(tag_norm)
    return any((" " in term and f" {term} " in normalized) or term in words for term in terms)


def spoken_picks(
    text: str, choices: list[dict[str, Any]], *, entity_search: str = ""
) -> list[Selection]:
    """The offered chips a spoken reply names, or every chip for "all of them".

    Words of the looked-up entity itself ("Elon", "Musk") never count as a
    pick, so "politics for Elon Musk" names only the Politics chip.
    """
    chips = [
        Chip(
            str(choice.get("display_label") or "").strip(),
            tuple(str(tag).strip() for tag in choice.get("tags") or [] if str(tag or "").strip()),
            search=str(choice.get("search") or "").strip() or None,
        )
        for choice in choices or []
        if isinstance(choice, dict)
    ]
    picks = [chip for chip in chips if chip.display_label and chip.tags and not chip.is_all]
    if _ALL_PICK_RE.search(text or ""):
        named = picks
    else:
        normalized = f" {_normalized(text)} "
        words = set(normalized.split())
        skip = set(_normalized(entity_search).split())
        named = [chip for chip in picks if _chip_named(chip, text, normalized, words, skip)]
    search = (entity_search or "").strip() or None
    return [
        Selection(tags=chip.tags, display_label=chip.display_label, search=chip.search or search)
        for chip in named
    ][:_MAX_SELECTIONS]


def with_all_chip(chips: list[Chip]) -> list[Chip]:
    if len(chips) < 2:
        return chips
    tags = tuple(dict.fromkeys(tag for chip in chips for tag in chip.tags))
    return [*chips, Chip(ALL_CHIP_LABEL, tags, sum(chip.market_count for chip in chips))]


def should_show_all_at_once(chips: list[Chip]) -> bool:
    """Picking is pointless when every choice together fits one list."""
    picks = [chip for chip in chips if not chip.is_all]
    combined = sum(max(0, chip.market_count) for chip in picks)
    return len(picks) >= 2 and 0 < combined < RESULT_LIMIT


# --------------------------------------------------------------------------
# Rankings, all by 24-hour volume
# --------------------------------------------------------------------------
def _tag_labels(market: dict[str, Any]) -> list[str]:
    labels: list[str] = []
    for raw in market.get("tagsList") or market.get("tags") or []:
        label = str(raw.get("label") or raw.get("slug") or "") if isinstance(raw, dict) else str(raw or "")
        label = label.strip()
        if label:
            labels.append(label)
    return labels


def _volume_1d(market: dict[str, Any]) -> float:
    metrics = market.get("rollingMetrics")
    if isinstance(metrics, dict):
        try:
            value = float(metrics.get("volume_1d") or 0)
        except (TypeError, ValueError):
            value = 0.0
        if value > 0:
            return value
    return market_volume(market)


def rank_subtopics(markets: list[dict[str, Any]], category: str) -> list[Chip]:
    """The category's most traded sub-topics: its markets' other tags, by
    summed 24-hour volume. Another broad category or a page-grouping tag is
    not a sub-topic, and a tag on one market is not a topic yet."""
    skip = _BROAD_CATEGORIES | _GENERIC_TAGS | {category.lower()}
    volumes: dict[str, float] = {}
    counts: dict[str, int] = {}
    names: dict[str, str] = {}
    for market in markets:
        volume = _volume_1d(market)
        seen: set[str] = set()
        for label in _tag_labels(market):
            key = label.lower()
            if key in skip or key in seen:
                continue
            seen.add(key)
            counts[key] = counts.get(key, 0) + 1
            volumes[key] = volumes.get(key, 0.0) + volume
            names.setdefault(key, label)
    ranked = sorted(
        (key for key, count in counts.items() if count >= 2),
        key=lambda key: (-volumes[key], -counts[key], key),
    )
    # "U.S. x Iran" and "Iran Ceasefire" sit inside "Iran": picking Iran
    # already lists them, so their slots go to other topics.
    chosen: list[str] = []
    for key in ranked:
        words = set(re.findall(r"[a-z0-9]+", key))
        if any(set(re.findall(r"[a-z0-9]+", kept)) <= words for kept in chosen):
            continue
        chosen.append(key)
        if len(chosen) >= SUBTOPIC_CHIPS:
            break
    return [Chip(names[key], (names[key],), counts[key]) for key in chosen]


def rank_categories(markets: list[dict[str, Any]]) -> list[Chip]:
    """The most traded categories across a sample of the busiest markets."""
    if not markets:
        return []
    volumes: dict[str, float] = {}
    counts: dict[str, int] = {}
    canonical = {c.lower(): c for c in CATEGORIES}
    for market in markets:
        volume = _volume_1d(market)
        seen: set[str] = set()
        for label in _tag_labels(market):
            category = canonical.get(label.lower())
            if category and category not in seen:
                seen.add(category)
                counts[category] = counts.get(category, 0) + 1
                volumes[category] = volumes.get(category, 0.0) + volume
    size = len(markets)
    ranked = sorted(
        (c for c in counts if counts[c] / size > RELEVANCE_FLOOR),
        key=lambda c: (-volumes[c], -counts[c], c),
    )
    return [Chip(c, (c,), counts[c]) for c in ranked[:AREA_CHIPS]]


def entity_areas(markets: list[dict[str, Any]]) -> tuple[str | None, list[str], dict[str, int]]:
    """``(dominant, areas, counts)`` for the categories a name's markets carry.

    One category holding at least three quarters of them, with none other
    above a fifth, is where the name lives. Otherwise every category above 2%
    is an area to ask about.
    """
    size = len(markets)
    if not size:
        return None, [], {}
    canonical = {c.lower(): c for c in CATEGORIES}
    counts: dict[str, int] = {}
    for market in markets:
        seen: set[str] = set()
        for label in _tag_labels(market):
            category = canonical.get(label.lower())
            if category and category not in seen:
                seen.add(category)
                counts[category] = counts.get(category, 0) + 1
    if not counts:
        return None, [], counts
    ranked = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    top, top_count = ranked[0]
    if top_count / size >= DOMINANT_SHARE and all(
        count / size <= SECONDARY_MAX_SHARE for _, count in ranked[1:]
    ):
        return top, [], counts
    areas = [category for category, count in ranked if count / size > RELEVANCE_FLOOR]
    return None, areas[:AREA_CHIPS], counts


# --------------------------------------------------------------------------
# Several picks, one list
# --------------------------------------------------------------------------
def share_between_picks(
    pools: list[list[dict[str, Any]]], *, total: int = RESULT_LIMIT
) -> list[dict[str, Any]]:
    """Each pick keeps at least half an equal share of the list (25 over three
    picks is four each), then the rest is filled one pick at a time."""
    pools = [dedupe_markets(pool) for pool in pools if pool]
    if not pools:
        return []
    if len(pools) == 1:
        return pools[0][:total]
    quota = max(1, total // (2 * len(pools)))
    chosen: list[dict[str, Any]] = []
    used: set[str] = set()

    def take(market: dict[str, Any]) -> bool:
        key = market_key(market)
        if key and key in used:
            return False
        chosen.append(market)
        if key:
            used.add(key)
        return True

    for pool in pools:
        taken = 0
        for market in pool:
            if taken >= quota:
                break
            taken += int(take(market))
    rest = [[m for m in pool if market_key(m) not in used] for pool in pools]
    while len(chosen) < total and any(rest):
        for pool in rest:
            while pool and len(chosen) < total:
                if take(pool.pop(0)):
                    break
    return chosen[:total]


# --------------------------------------------------------------------------
# What the reply model reads
# --------------------------------------------------------------------------
def _percent(value: Any) -> str:
    try:
        return f"{float(value) * 100:.1f}".rstrip("0").rstrip(".") + "%"
    except (TypeError, ValueError):
        return ""


def _usd(value: Any) -> str:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return ""
    if abs(number) >= 1_000_000:
        return f"${number / 1_000_000:.1f}M"
    if abs(number) >= 1_000:
        return f"${number / 1_000:.1f}K"
    return f"${number:,.0f}"


def markets_context(markets: list[dict[str, Any]], label: str) -> str:
    """The listed markets as the reply's live data, with how to use them."""
    lines = [
        "<live_data>",
        f"The user asked to see markets for {label}. The list below is shown to them "
        "as cards under your reply, so do not list the markets again. Write a short "
        "read of what stands out across them: the leaders by volume, where prices "
        "sit, and anything that looks mispriced or worth a closer look. Cite only "
        "facts and numbers from this block, as [[source:markets:N|claim]].",
    ]
    for index, market in enumerate(markets, start=1):
        bits = [str(market.get("question") or "").strip()]
        prices = market.get("outcomePrices") or []
        if isinstance(prices, list) and prices:
            bits.append(f"YES {_percent(prices[0])}")
        volume = _usd(market.get("volume24hr"))
        if volume:
            bits.append(f"24h volume {volume}")
        end = str(market.get("endDate") or "")[:10]
        if end:
            bits.append(f"ends {end}")
        lines.append(f"[markets:{index}] " + " · ".join(bit for bit in bits if bit))
    lines.append("</live_data>")
    return "\n".join(lines)


def wallet_context(wallet: dict[str, Any], address: str) -> str:
    """One wallet as the reply's live data: who, how it trades, what it holds."""
    identity = wallet.get("identity") if isinstance(wallet.get("identity"), dict) else {}
    summary = wallet.get("summary") if isinstance(wallet.get("summary"), dict) else {}
    name = str(identity.get("display_name") or identity.get("pseudonym") or address)
    lines = [
        "<live_data>",
        f"The user asked about the Polymarket wallet {address}. Its card is shown under "
        "your reply, so do not repeat every number. Read how it trades and what it is "
        "betting on. Cite only facts from this block, as [[source:wallets:1|claim]].",
        f"[wallets:1] {name}: total PnL {_usd(summary.get('total_pnl'))}, realized "
        f"{_usd(summary.get('realized_pnl'))}, unrealized {_usd(summary.get('unrealized_pnl'))}"
        + (f", style {summary['primary_style']}" if summary.get("primary_style") else ""),
    ]
    trading = str(wallet.get("trading_summary") or "").strip()
    if trading:
        lines.append(trading)
    positions = wallet.get("open_positions") if isinstance(wallet.get("open_positions"), list) else []
    for position in positions[:8]:
        if not isinstance(position, dict):
            continue
        title = str(position.get("title") or position.get("question") or "").strip()
        side = str(position.get("outcome") or position.get("side") or "").strip()
        value = _usd(position.get("current_value") or position.get("value_usd") or position.get("size_usd"))
        pnl = _usd(position.get("pnl") or position.get("cash_pnl") or position.get("unrealized_pnl"))
        detail = " · ".join(bit for bit in (side, value and f"value {value}", pnl and f"PnL {pnl}") if bit)
        if title:
            lines.append(f"- open: {title}" + (f" ({detail})" if detail else ""))
    lines.append("</live_data>")
    return "\n".join(lines)


def wallet_source_row(wallet: dict[str, Any], address: str) -> dict[str, Any]:
    """The wallet as one Evidence row: who it is and its PnL."""
    identity = wallet.get("identity") if isinstance(wallet.get("identity"), dict) else {}
    summary = wallet.get("summary") if isinstance(wallet.get("summary"), dict) else {}
    return {
        "title": str(identity.get("display_name") or identity.get("pseudonym") or address),
        "address": address,
        "total_pnl": summary.get("total_pnl"),
        "realized_pnl": summary.get("realized_pnl"),
        "unrealized_pnl": summary.get("unrealized_pnl"),
        "open_positions": len(wallet.get("open_positions") or []),
        "url": f"https://polymarket.com/profile/{address}",
    }


def card_wallet(wallet: dict[str, Any], address: str) -> dict[str, Any]:
    """The wallet payload the card renders, bounded so a stored turn stays small."""
    card = dict(wallet)
    for key, cap in (("open_positions", 25), ("recent_activity", 20), ("recent_redeems", 20), ("similar_wallets", 5)):
        if isinstance(card.get(key), list):
            card[key] = card[key][:cap]
    card["similar_wallets_endpoint"] = f"/api/wallets/{address}/similar"
    return card


@dataclass
class LookupOutcome:
    """A lookup's answer: chips to pick from, or a list of markets."""

    status: str  # "clarify" or "markets"
    reply: str = ""
    chips: list[Chip] = field(default_factory=list)
    umbrella: str = ""
    entity_search: str = ""
    #: The list as the page shows it: one card per event.
    markets: list[dict[str, Any]] = field(default_factory=list)
    #: The same markets one by one, for the reply and the working set.
    flat: list[dict[str, Any]] = field(default_factory=list)
    label: str = ""

    def clarification_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "umbrella_tag": self.umbrella,
            "choices": [chip.to_dict() for chip in self.chips],
        }
        if self.entity_search:
            payload["entity_search"] = self.entity_search
        return payload
