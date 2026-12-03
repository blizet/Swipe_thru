"""Turn a Brainstorm request into short, literal provider search terms."""
from __future__ import annotations

import re
from typing import Literal

SearchSource = Literal["markets", "news", "twitter"]

_REQUEST_WORDS = frozenset({
    "a", "about", "an", "and", "any", "are", "at", "be", "by",
    "being", "can", "check", "could", "current", "did", "discussion", "do",
    "does", "find", "for", "from", "get", "give", "has", "have", "how",
    "i", "in", "info", "information", "is", "it", "know", "latest", "live",
    "look", "me", "my", "news", "now", "of", "on", "or", "people",
    "please", "post", "posts", "pull", "recent", "say", "says", "search",
    "should", "show", "tell", "that", "the", "there", "this", "to",
    "tweet", "tweets", "twitter", "up", "us", "what", "whats", "when",
    "where", "which", "who", "why", "will", "with", "would", "x", "you", "your",
    # Asking for a view, not naming a subject: "what do you think about ...".
    "think", "thinking", "thoughts", "opinion", "opinions", "situation",
    "currently", "happening", "overall",
    # Pointing back at the conversation, not naming a subject: "give me related
    # markets for that", "what should I keep an eye on based on what I told you".
    "related", "relevant", "similar", "suggest", "suggestion", "suggestions",
    "recommend", "recommendation", "recommendations", "keep", "keeping", "eye",
    "based", "told", "thing", "things",
})
_SOURCE_WORDS: dict[SearchSource, frozenset[str]] = {
    "markets": frozenset({
        "ask", "asks", "bid", "bids", "book", "contract", "contracts",
        "depth", "fills", "liquidity", "market", "markets", "odds", "order",
        "polymarket", "prediction", "price", "priced", "pricing", "spread",
        "trade", "trades", "trading", "volume", "win", "wins", "winning",
        "yes", "no",
    }),
    "news": frozenset({
        "article", "articles", "breaking", "headline", "headlines", "news", "update",
        "updates",
    }),
    "twitter": frozenset({
        "post", "posts", "said", "saying", "social", "talking", "tweet",
        "tweets", "twitter", "x",
    }),
}
_WORD_RE = re.compile(r"[$#]?[a-z0-9]+", re.I)


def search_keywords(message: str, source: SearchSource, *, max_words: int = 4) -> str:
    """Keep distinctive nouns, names, amounts and years in their original order.

    The market provider already widens a specific query when it is empty. This
    function supplies a clean first query; news and X use the same keyword
    selection without assuming their APIs share market-search behavior.
    """
    text = re.sub(r"(?<=\d),(?=\d{3}\b)", "", str(message or "").lower())
    noise = _REQUEST_WORDS | _SOURCE_WORDS[source]
    words: list[str] = []
    seen: set[str] = set()
    for match in _WORD_RE.finditer(text):
        word = match.group()
        key = word.lstrip("$#")
        if key in noise or len(key) < 2 or word in seen:
            continue
        seen.add(word)
        words.append(word)
        if len(words) >= max_words:
            break
    return " ".join(words)
