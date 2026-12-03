"""Split combined remember+research messages and build focused tool queries."""
from __future__ import annotations

import re
from dataclasses import dataclass

_TASK_START_PATTERNS = (
    re.compile(
        r"\bnow help me answer(?: the following)?[.:]?\s*(?P<task>.+)",
        re.I | re.DOTALL,
    ),
    re.compile(
        r"\bhelp me answer the following[.:]?\s*(?P<task>.+)",
        re.I | re.DOTALL,
    ),
    re.compile(
        r"(?P<task>(?:\n\s*)?1\.\s.+)",
        re.DOTALL,
    ),
)

_MEMORY_BLOCK_RE = re.compile(
    r"(?:before answering,?\s*)?"
    r"(?:(?:please\s+)?remember\s+(?:that\s+)?)"
    r"(?P<memory>.+?)"
    r"(?:"
    r"please remember this preference for future conversations\.?|"
    r"now help me answer|help me answer the following|(?:\n\s*)?1\.\s)"
    r"",
    re.I | re.DOTALL,
)

# Skip tool fan-out for pure memory / preference statements.
_MEMORY_ONLY_RE = re.compile(
    r"^(?:remember\b|don't forget\b|do not forget\b|my name is\b|call me\b|"
    r"i (?:like|love|prefer|hate|avoid|trade|follow)\b)",
    re.I,
)

# Explicit live-data cues — if present, do not treat as memory-only skip.
_LIVE_CUE_RE = re.compile(
    r"\b(?:news|headline|headlines|tweet|tweets|twitter|hashtag|tvl|defi|"
    r"polymarket|prediction market|smart money|whale)\b|"
    r"(?:@[\w]{1,15}\b)|(?:x\.com)",
    re.I,
)

_BRIEFING_RE = re.compile(
    r"\b(?:trading briefing|live market data|macro outlook|"
    r"things i should monitor|defi metrics|latest news)\b",
    re.I,
)

_OPENNEWS_TOPIC_CONTEXT_RE = re.compile(
    r"\b(?:about|on|regarding|for|covering|related\s+to)\s+(?P<topics>.+)",
    re.I,
)
_OPENNEWS_TOPIC_SPLIT_RE = re.compile(r"\s*(?:,|;|\band\b|\bplus\b|&)\s*", re.I)
_OPENNEWS_TOPIC_NOISE = frozenset(
    {
        "a",
        "an",
        "and",
        "about",
        "analysis",
        "breaking",
        "current",
        "discussion",
        "find",
        "for",
        "get",
        "give",
        "headline",
        "headlines",
        "info",
        "information",
        "latest",
        "market",
        "markets",
        "me",
        "news",
        "on",
        "please",
        "recent",
        "show",
        "tell",
        "the",
        "twitter",
        "update",
        "updates",
        "x",
    }
)


@dataclass(frozen=True)
class DiscussionTurn:
    raw: str
    task: str
    memory: str | None
    briefing: bool
    skip_tools: bool


def extract_task_segment(message: str) -> str | None:
    """Return the research/questions portion of a combined message."""
    text = (message or "").strip()
    if not text:
        return None
    for pattern in _TASK_START_PATTERNS:
        match = pattern.search(text)
        if match:
            task = (match.group("task") or "").strip()
            if task:
                return task
    if re.search(r"^\s*\d+\.\s", text, re.M):
        return text
    return None


def extract_memory_segment(message: str) -> str | None:
    """Return only the preference/memory portion when bundled with tasks."""
    text = (message or "").strip()
    if not text:
        return None
    match = _MEMORY_BLOCK_RE.search(text)
    if not match:
        return None
    memory = (match.group("memory") or "").strip()
    return memory or None


def split_opennews_topics(message: str, *, max_topics: int = 3) -> list[str]:
    """Extract independent, compact OpenNews searches from a combined request.

    OpenNews keyword search is intentionally precise: giving it a sentence
    that combines unrelated subjects can require one article to match every
    subject.  This helper recognizes common request phrasing such as "news
    about A and B" and returns ``["A", "B"]`` for separate API calls.
    """
    if max_topics < 2:
        return []
    text = re.sub(r"\s+", " ", (message or "").strip())
    if not text:
        return []

    context = _OPENNEWS_TOPIC_CONTEXT_RE.search(text)
    candidate = context.group("topics") if context else text
    parts = _OPENNEWS_TOPIC_SPLIT_RE.split(candidate.rstrip("?.!"))
    if len(parts) < 2:
        return []

    topics: list[str] = []
    seen: set[str] = set()
    for part in parts:
        tokens = re.findall(r"[\w$#-]+", part)
        while tokens and tokens[0].casefold() in _OPENNEWS_TOPIC_NOISE:
            tokens.pop(0)
        while tokens and tokens[-1].casefold() in _OPENNEWS_TOPIC_NOISE:
            tokens.pop()
        topic = " ".join(tokens[:6]).strip()
        key = topic.casefold()
        if len(topic) < 2 or key in seen:
            continue
        seen.add(key)
        topics.append(topic)
        if len(topics) >= max_topics:
            break
    return topics if len(topics) >= 2 else []


def is_research_briefing(message: str) -> bool:
    """True when the user expects a multi-section research answer."""
    return parse_discussion_turn(message).briefing


def _should_skip_tools(raw: str, task: str, memory: str | None) -> bool:
    if not task:
        return True
    has_numbered = bool(re.search(r"^\s*\d+\.\s", raw, re.M))
    # Bundled remember + research tasks → never skip.
    if memory and task != raw:
        return False
    if memory and task == raw and _MEMORY_ONLY_RE.search(raw):
        return True
    if _MEMORY_ONLY_RE.search(raw) and not has_numbered:
        return not bool(_LIVE_CUE_RE.search(task))
    return False


def parse_discussion_turn(message: str) -> DiscussionTurn:
    """Single parse for routing, fetching, and briefing detection."""
    raw = (message or "").strip()
    if not raw:
        return DiscussionTurn(
            raw="",
            task="",
            memory=None,
            briefing=False,
            skip_tools=True,
        )

    task_segment = extract_task_segment(raw)
    task = task_segment or raw
    memory = extract_memory_segment(raw)
    numbered = len(re.findall(r"^\s*\d+\.\s", raw, re.M))
    briefing = bool(task_segment) or numbered >= 2 or bool(_BRIEFING_RE.search(raw))
    skip_tools = _should_skip_tools(raw, task, memory)

    return DiscussionTurn(
        raw=raw,
        task=task,
        memory=memory,
        briefing=briefing,
        skip_tools=skip_tools,
    )
