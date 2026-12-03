"""Deterministic intent classification for chat/voice turns (no LLM)."""
from __future__ import annotations

import re
from enum import Enum

from chat.mode import normalize_chat_mode

# ΓöÇΓöÇ Explicit market lookup (user wants live Predexon cards now) ΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇ

_MARKET_LOOKUP_PATTERNS = (
    r"\bshow\s+me\b.{0,40}\bmarkets?\b",
    r"\blist\b.{0,30}\bmarkets?\b",
    r"\bfetch\b.{0,30}\bmarkets?\b",
    r"\bfind\b.{0,30}\bmarkets?\b",
    r"\bget\b.{0,30}\bmarkets?\b",
    r"\bpull\b.{0,30}\bmarkets?\b",
    r"\bmarkets?\s+related\s+to\b",
    r"\bmarkets?\s+for\s+my\b",
    r"\bmarkets?\s+matching\b",
    r"\bmarkets?\s+on\s+polymarket\b",
    r"\bmarkets?\s+on\s+predexon\b",
    r"\bmarkets?\s+from\s+poly\b",
    r"\bmarkets?\s+from\s+predexon\b",
    r"\bpolymarket\b.{0,40}\bmarkets?\b",
    r"\bpredexon\b.{0,40}\bmarkets?\b",
    r"\blist\s+polymarket\b",
    r"\blist\s+predexon\b",
    r"\bsearch\s+polymarket\b",
    r"\bsearch\s+predexon\b",
    r"\bpolymarket\s+for\b",
    r"\bpredexon\s+for\b",
    r"\bfetch.{0,20}\bpoly\b",
    r"\bfrom\s+poly\b",
    r"\bon\s+polymarket\b",
    r"\bon\s+predexon\b",
    r"\bwhat(?:'s|s)\s+trading\b",
    r"\bi\s+want\s+to\s+see\b.{0,40}\bmarkets?\b",
    r"\bshow\s+me\b.{0,60}\bpolymarket\b",
    r"\bshow\s+me\b.{0,60}\bpredexon\b",
    r"\bare\s+there\b.{0,40}\bmarkets?\b",
    r"\bwhat\s+markets?\b",
    r"\bwhat\b.{0,40}\b(?:prediction\s+)?markets?\b",
    r"\bany\s+markets?\b",
    r"\bmarkets?\s+available\b",
    r"\bnot\s+fetching\b.{0,40}\bpolymarket\b",
    r"\bnot\s+fetching\b.{0,40}\bpredexon\b",
    r"\bnot\s+showing\b.{0,40}\bmarkets?\b",
    r"\bshow\s+markets?\b",
    r"\bso\s+(?:fetch|show|get|find|pull|list)\b.{0,30}\bmarkets?\b",
    r"\btrending\s+markets?\b",
    r"\bhottest\s+markets?\b",
    r"\bwhat(?:'s|s)\s+hot(?:\s+right\s+now)?\b",
    r"\bwhat(?:'s|s|\s+are)\s+(?:the\s+)?(?:hottest|trending)\s+categor",
    r"\bhottest\s+categor",
    r"\btrending\s+categor",
    r"\bwhat\s+categor(?:y|ies)\s+are\s+active",
    r"\bwhat(?:'s|s)\s+trending\b",
    r"\bmost\s+active\s+markets?\b",
    r"\bhigh[-\s]?volume\s+markets?\b",
    r"\bnewly\s+created\s+markets?\b",
    r"\bmarkets?\s+(?:closing|ending)\b",
    r"\bbiggest\s+movers\b",
    r"\bmost\s+liquid\s+markets?\b",
    r"\brecommend\b.{0,40}\bmarkets?\b",
    r"\bwhich\s+markets?\b.{0,40}\b(?:monitor|trade|watch)\b",
    r"\bwhat\b.{0,40}\b(?:matches|trades)\b.{0,20}\b(?:available|today|now)\b",
    r"\bmatches?\s+(?:available|today|trending)\b",
    r"\bshow\b.{0,60}\bmatches?\b",
    r"\blook\s+up\b.{0,30}\bmarkets?\b",
    r"\bopen\s+markets?\b.{0,30}\b(?:for|on|about)\b",
    r"\b(?:fetch|show|get|find|pull|list)\b.{0,50}\b(?:related|about)\b.{0,50}\b(?:discussion|conversation|above|that|previous|prior)\b",
    r"\b(?:related|about)\b.{0,30}\b(?:above|previous|prior|our|that)\b.{0,30}\b(?:discussion|conversation|chat|topic)\b",
)

_COMPILED_LOOKUP = tuple(re.compile(p, re.IGNORECASE | re.DOTALL) for p in _MARKET_LOOKUP_PATTERNS)

_WALLET_ADDRESS_RE = re.compile(r"\b0x[a-fA-F0-9]{40}\b")

_WALLET_LOOKUP_PATTERNS = (
    r"\bwallet\b.{0,60}\b(?:details?|profile|summary|activity|history|positions?|markets?|similar)\b",
    r"\b(?:details?|profile|summary|activity|history|positions?|markets?|similar)\b.{0,60}\bwallet\b",
    r"\bshow\s+me\b.{0,80}\bwallet\b",
    r"\bhow\s+(?:does|do)\b.{0,40}\b(?:he|she|they|this\s+wallet|that\s+wallet)\b.{0,30}\btrade\b",
    r"\b(?:open\s+positions?|open\s+markets?)\b.{0,60}\b0x[a-fA-F0-9]{40}\b",
    r"\bsimilar\s+wallets?\b",
)

_COMPILED_WALLET_LOOKUP = tuple(
    re.compile(p, re.IGNORECASE | re.DOTALL) for p in _WALLET_LOOKUP_PATTERNS
)

_CONDITION_ID_RE = re.compile(r"\b(0x[a-fA-F0-9]{64})\b")

_COHORT_STATS_PATTERNS = (
    r"\bcohort\s+stats?\b",
    r"\bcohort\s+comparison\b",
    r"\btrading[\s-]style\s+cohort",
    r"\bcompare\s+(?:trading\s+)?(?:styles?|cohorts?)\b",
    r"\bwhich\s+(?:trading\s+)?style\s+(?:performs|wins)\b",
)

_SMART_ACTIVITY_PATTERNS = (
    r"\bsmart\s+activity\b",
    r"\bwhat(?:'s|\s+are|\s+is)\s+smart\s+(?:money|wallets?)\s+buying\b",
    r"\bwhat\s+(?:are|is)\s+smart\s+wallets?\s+(?:buying|trading)\b",
    r"\bwhere\s+(?:is|are)\s+smart\s+(?:money|wallets?)\b",
    r"\bwhale\s+activity\b",
    r"\bsmart\s+wallets?\s+(?:active|buying|trading)\s+today\b",
)

_MARKET_CONTEXT_PATTERNS = (
    r"\bwho(?:'s|\s+is|\s+are)\s+buying\b",
    r"\bwho(?:'s|\s+is|\s+are)\s+selling\b",
    r"\bwho\s+holds\b",
    r"\btop\s+holders?\b",
    r"\bsmart\s+money\b.{0,40}\b(?:market|this|that)\b",
    r"\bsmart\s+wallets?\s+in\b",
    r"\bmarket\s+leaderboard\b",
    r"\btop\s+traders?\s+(?:on|in|for)\b",
    r"\bbest\s+(?:traders?|wallets?)\s+(?:on|in|for)\b",
    r"\bwho(?:'s|\s+is|\s+are)\s+trading\b.{0,30}\bmarket\b",
)

_WALLET_LEADERBOARD_PATTERNS = (
    r"\btop\s+traders?\b",
    r"\bleaderboard\b",
    r"\bbest\s+wallets?\b",
    r"\bbest\s+traders?\b",
    r"\btop\s+wallets?\b",
    r"\bwhale\s+leaderboard\b",
    r"\bsmart\s+money\s+leaderboard\b",
)

_WALLETS_FILTER_PATTERNS = (
    r"\bwallets?\s+(?:that\s+)?traded\b",
    r"\bwallets?\s+in\s+(?:these|those|both|all)\s+markets\b",
    r"\bbest\s+wallets?\s+in\b.{0,40}\b(?:category|tag|markets?)\b",
)

_COMPILED_COHORT = tuple(re.compile(p, re.IGNORECASE | re.DOTALL) for p in _COHORT_STATS_PATTERNS)
_COMPILED_SMART_ACTIVITY = tuple(re.compile(p, re.IGNORECASE | re.DOTALL) for p in _SMART_ACTIVITY_PATTERNS)
_COMPILED_MARKET_CONTEXT = tuple(re.compile(p, re.IGNORECASE | re.DOTALL) for p in _MARKET_CONTEXT_PATTERNS)
_COMPILED_WALLET_LEADERBOARD = tuple(re.compile(p, re.IGNORECASE | re.DOTALL) for p in _WALLET_LEADERBOARD_PATTERNS)
_COMPILED_WALLETS_FILTER = tuple(re.compile(p, re.IGNORECASE | re.DOTALL) for p in _WALLETS_FILTER_PATTERNS)

_MARKET_TYPO_REPLACEMENTS = (
    ("markes", "markets"),
    ("makets", "markets"),
    ("marekts", "markets"),
    ("marktes", "markets"),
    ("markest", "markets"),
)

# ΓöÇΓöÇ Preference / memory statements (never market lookup) ΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇ

_PREFERENCE_STATEMENT_PATTERNS = (
    r"\bi\s+(?:like|love|enjoy|prefer|follow|track|watch|monitor|care\s+about)\b",
    r"\bi\s+(?:don'?t|do\s+not)\s+(?:like|love|follow|care\s+about)\b",
    r"\bi\s+(?:don'?t|do\s+not)\s+want\s+to\s+(?:trade|bet|follow|watch|monitor)\b",
    r"\bi\s+(?:usually|typically|generally|often)\b",
    r"\bi'?ve\s+been\s+(?:watching|following|tracking|monitoring|trading|focused\s+on)\b",
    r"\bi\s+(?:am|'?m)\s+(?:into|interested\s+in|focused\s+on|bullish\s+on|bearish\s+on)\b",
    r"\bi\s+(?:am|'?m)\s+a\s+fan\s+of\b",
    r"\bmy\s+(?:favorite|favourite|preferred|main|top)\s+",
    r"\bi\s+(?:mostly|mainly|primarily|frequently)\s+(?:trade|bet|follow|watch)\b",
    r"\bi\s+(?:focus|specialize|specialise)\s+on\b",
    r"\bi\s+specialize\s+in\b",
    r"\bi\s+frequently\s+trade\b",
    r"\bi\s+(?:develop|build|maintain)\s+a\s+personalized\b",
    r"\b(?:prediction\s+)?market\s+trader\b",
    r"\bconnected\s+narratives?\b",
    r"\bmy\s+trading\s+(?:style|trigger|focus)\b",
    r"\b(?:i\s+)?(?:really\s+)?(?:like|love|enjoy)\b.{0,60}\b(?:market|sport|team|topic|sector)\b",
)

_MEMORY_INSTRUCTION_PATTERNS = (
    r"\bstick\s+to\s+my\s+memory\b",
    r"\bonly\s+extract\b",
    r"\bdon'?t\s+infer\b",
    r"\bdo\s+not\s+infer\b",
)

_CONTEXTUAL_MEMORY_AFFIRMATION = re.compile(
    r"^(?:yes|yeah|yep|sure|ok|okay|y|add(?:\s+it)?|save(?:\s+it)?|everything|"
    r"all(?:\s+of\s+(?:it|them|that))?|the\s+full\s+(?:list|scope|set)|"
    r"(?:include\s+)?all\s+of\s+(?:the\s+)?(?:above|those|them))\.?$",
    re.IGNORECASE,
)

# User is declining memory capture or mid-sentence UI chatter ΓÇö never ingest.
_SKIP_MEMORY_EXTRACTION_PATTERNS = (
    r"\b(?:don[’']?t|do\s+not)\s+(?:remember|save|store|keep|add|note)\b",
    r"\b(?:don[’']?t|do\s+not)\s+want\s+(?:to\s+)?(?:mark|save|store|add|remember|note|push|put)\b",
    r"\b(?:ignore|skip|forget|disregard|drop)\s+(?:this|that|it|the)\b",
    r"\b(?:no\s+need\s+to|not\s+necessary\s+to)\s+(?:save|remember|store|add)\b",
    r"\b(?:don[’']?t|do\s+not)\s+(?:put|push)\s+(?:this|that)\b",
    r"\b(?:not\s+yet)\b.{0,20}\b(?:save|remember|store|add)\b",
    r"\bignore\s+the\s+(?:earlier|previous|incomplete)\b",
)

_COMPILED_SKIP_MEMORY = tuple(
    re.compile(p, re.IGNORECASE | re.DOTALL) for p in _SKIP_MEMORY_EXTRACTION_PATTERNS
)

_INCOMPLETE_FRAGMENT_TAIL = re.compile(
    r"\b(?:the|a|an|to|for|about|with|on|in|my|your|this|that)\s*$",
    re.IGNORECASE,
)

_EXPLICIT_REMEMBER_PATTERNS = (
    r"\bremember\s+(?:that\s+)?i\b",
    r"\bremember\s+(?:this|that)\b",
    r"\bkeep\s+in\s+mind\s+that\b",
    r"\bdon'?t\s+forget\b",
    r"\b(?:save|store|keep)\s+(?:this|that)\b.{0,30}\b(?:memory|mind|graph|profile)\b",
    r"\badd\s+(?:this|that)\s+to\s+(?:my\s+)?(?:memory|profile|graph)\b",
    r"\bnote\s+(?:that\s+)?i\b",
    r"\bmake\s+a\s+note\b",
)

_SAVE_PROMPT_REFUSAL = re.compile(
    r"^(?:no|nope|nah|don'?t|dont|skip|ignore|cancel|never\s+mind|nevermind)\.?$",
    re.IGNORECASE,
)

# Brainstorm-mode explicit thesis save (the only sanctioned Zep write path there).
_THESIS_SAVE_PATTERNS = (
    r"\bsave\s+(?:this|that|the|my|our)\s+thesis\b",
    r"\bsave\s+(?:this|that|it)\s+as\s+a\s+thesis\b",
    r"\block\s+(?:it|this|that|the\s+thesis)\s+in\b",
    r"\bsave\s+(?:the\s+)?thesis\s+to\s+(?:my\s+)?(?:memory|graph|profile)\b",
    r"\badd\s+(?:this|that|the)\s+thesis\s+to\s+(?:my\s+)?(?:memory|graph|profile)\b",
    r"\bremember\s+(?:this|that|the)\s+thesis\b",
    r"\bpersist\s+(?:this|that|the)\s+thesis\b",
)

_COMPILED_THESIS_SAVE = tuple(
    re.compile(p, re.IGNORECASE | re.DOTALL) for p in _THESIS_SAVE_PATTERNS
)


def is_thesis_save_request(message: str) -> bool:
    """User explicitly asked to save the refined thesis from a Brainstorm session."""
    text = (message or "").strip()
    if not text:
        return False
    return any(p.search(text) for p in _COMPILED_THESIS_SAVE)

_COMPILED_PREFERENCE = tuple(re.compile(p, re.IGNORECASE | re.DOTALL) for p in _PREFERENCE_STATEMENT_PATTERNS)
_COMPILED_REMEMBER = tuple(re.compile(p, re.IGNORECASE | re.DOTALL) for p in _EXPLICIT_REMEMBER_PATTERNS)
_COMPILED_MEMORY_INSTRUCTION = tuple(
    re.compile(p, re.IGNORECASE | re.DOTALL) for p in _MEMORY_INSTRUCTION_PATTERNS
)

# Lookup verbs required when message only mentions market-related nouns
_LOOKUP_VERB_PATTERNS = (
    r"\b(?:show|find|fetch|get|list|pull|search|display|see|give|open|load)\b",
    r"\bwhat\s+(?:markets?|events?|contracts?)\b",
    r"\bwhich\s+markets?\b",
    r"\bare\s+there\b",
    r"\bany\b.{0,20}\bmarkets?\b",
)

_COMPILED_LOOKUP_VERBS = tuple(re.compile(p, re.IGNORECASE) for p in _LOOKUP_VERB_PATTERNS)

_MARKET_TOPIC_NOUNS = (
    "polymarket",
    "predexon",
    "prediction market",
    "prediction markets",
)


class TurnIntent(str, Enum):
    MARKET_LOOKUP = "market_lookup"
    WALLET_LOOKUP = "wallet_lookup"
    SMART_MONEY = "smart_money"
    MEMORY = "memory"


class SmartMoneyAction(str, Enum):
    MARKET_CONTEXT = "market_context"
    WALLET_LEADERBOARD = "wallet_leaderboard"
    SMART_MONEY_FEED = "smart_money_feed"
    COHORT_STATS = "cohort_stats"


def resolve_intent(mode: str | None, message: str) -> TurnIntent:
    """Map an explicit composer mode to an intent, else auto-classify.

    - ``tools``      → wallet / smart-money / market lookup on Markets desk
    - ``brainstorm`` → Brainstorm with live tools
    - ``shape``      → Shape graph ingestion + follow-up
    - anything else  → deterministic ``classify_intent`` (voice/legacy callers)
    """
    m = normalize_chat_mode(mode)
    # Agents page left panel is plain LLM chat (no tool routing).
    if m == "agents":
        return TurnIntent.MEMORY
    if m in {"brainstorm", "shape"}:
        return TurnIntent.MEMORY
    return classify_intent(message)


_SHAPE_RECALL_PATTERNS = (
    r"\bwhat\s+do\s+you\s+know\s+about\s+me\b",
    r"\bwhat\s+(?:did|have)\s+i\s+(?:tell|told|say|said|mention|mentioned|share|shared)\s+(?:you|to\s+you)\b",
    r"\bwhat\s+(?:did|have)\s+i\s+(?:tell|told|say|said|mention|mentioned)\s+about\b",
    r"\bwhat\s+(?:did|have)\s+you\s+(?:learn|learned|remember|remembered|save|saved|store|stored|pick\s+up)\b",
    r"\b(?:do\s+you|can\s+you)\s+(?:know|remember|recall)\b",
    r"\bwhat\s+(?:is|are)\s+my\b",
    r"\bwhat\s+have\s+you\s+got\s+(?:on|about)\s+me\b",
    r"\bsummarize\s+(?:what\s+you\s+know\s+about\s+)?me\b",
    r"\btell\s+me\s+what\s+(?:you\s+know|i\s+(?:told|said))\b",
    r"\bremind\s+me\s+(?:what|of)\b",
    r"\bhow\s+did\s+i\s+(?:say|describe|frame)\b",
)

_COMPILED_SHAPE_RECALL = tuple(
    re.compile(p, re.IGNORECASE | re.DOTALL) for p in _SHAPE_RECALL_PATTERNS
)

_SHAPE_RECALL_CAUSAL_QUESTION = re.compile(
    r"^(?:how|what)\s+(?:did|does|do|would|has|have)\s+.+\s+"
    r"(?:affect|impact|influence|correlate|move|hit|link|connect)\b",
    re.IGNORECASE,
)


def is_shape_recall_question(message: str) -> bool:
    """True when Shape should answer from Zep memory, not ingest the turn."""
    text = (message or "").strip()
    if not text:
        return False
    if any(p.search(text) for p in _COMPILED_SHAPE_RECALL):
        return True
    if not text.endswith("?"):
        return False
    if _SHAPE_RECALL_CAUSAL_QUESTION.search(text):
        return True
    if re.search(r"\b(?:what|how)\s+(?:did|have)\s+i\b", text, re.IGNORECASE):
        return True
    return False


def is_explicit_remember(message: str) -> bool:
    """User explicitly asked to save something to memory — skip confirmation."""
    text = (message or "").strip()
    if not text:
        return False
    return any(p.search(text) for p in _COMPILED_REMEMBER)


def is_memory_save_refusal(message: str, *, responding_to_prompt: bool = False) -> bool:
    """Hard stop: user declined saving (checked before any Zep write)."""
    text = (message or "").strip()
    if not text:
        return False
    if any(p.search(text) for p in _COMPILED_SKIP_MEMORY):
        return True
    if responding_to_prompt and _SAVE_PROMPT_REFUSAL.match(text):
        return True
    return False


def strip_explicit_remember_prefix(message: str) -> str:
    """Return the durable content after an explicit remember/note imperative."""
    text = (message or "").strip()
    if not text:
        return text
    patterns = (
        r"^(?:please\s+)?remember\s+that\s+",
        r"^(?:please\s+)?remember\s+",
        r"^(?:please\s+)?keep\s+in\s+mind\s+that\s+",
        r"^(?:please\s+)?note\s+that\s+",
        r"^(?:please\s+)?note\s+",
        r"^don'?t\s+forget\s+(?:that\s+)?",
        r"^(?:please\s+)?add\s+(?:this|that)\s+to\s+(?:my\s+)?(?:memory|profile|graph)\s*[:\-]?\s*",
    )
    for pattern in patterns:
        stripped = re.sub(pattern, "", text, count=1, flags=re.IGNORECASE).strip()
        if stripped != text:
            return stripped
    return text


def is_memory_instruction(message: str) -> bool:
    """User is instructing how to use memory ΓÇö never route to market lookup."""
    text = (message or "").strip()
    if not text:
        return False
    return any(p.search(text) for p in _COMPILED_MEMORY_INSTRUCTION)


def is_contextual_memory_affirmation(message: str) -> bool:
    """Short reply confirming a prior memory offer (e.g. 'everything', 'yes add it')."""
    text = (message or "").strip()
    if not text:
        return False
    return bool(_CONTEXTUAL_MEMORY_AFFIRMATION.match(text))


def is_preference_statement(message: str) -> bool:
    """User is stating a preference or interest, not requesting a market listing."""
    text = (message or "").strip()
    if not text or should_skip_memory_extraction(text):
        return False
    return any(p.search(text) for p in _COMPILED_PREFERENCE)


def _looks_like_incomplete_fragment(message: str) -> bool:
    """Short messages ending on articles/prepositions are usually mid-typing."""
    text = (message or "").strip()
    if not text or len(text.split()) > 10:
        return False
    if is_explicit_remember(text) or is_contextual_memory_affirmation(text):
        return False
    if text[-1] in ".!?":
        return False
    return bool(_INCOMPLETE_FRAGMENT_TAIL.search(text))


def should_skip_memory_extraction(message: str) -> bool:
    """Do not refine or push this message to Zep ΓÇö not durable user memory."""
    text = (message or "").strip()
    if not text:
        return True
    if is_explicit_remember(text) or is_contextual_memory_affirmation(text):
        return False
    if any(p.search(text) for p in _COMPILED_SKIP_MEMORY):
        return True
    return _looks_like_incomplete_fragment(text)


def _normalize_market_typos(message: str) -> str:
    text = (message or "").strip()
    for old, new in _MARKET_TYPO_REPLACEMENTS:
        text = re.sub(rf"\b{old}\b", new, text, flags=re.IGNORECASE)
    return text


def _strip_quoted_examples(message: str) -> str:
    """Remove quoted phrases so example commands inside prose don't trigger lookup."""
    text = message or ""
    text = re.sub(r'"[^"]*"|\'[^\']*\'', " ", text)
    return re.sub(r"\s+", " ", text).strip()


def is_market_lookup(message: str) -> bool:
    """True when the user is asking for a live market listing, not stating a preference."""
    text = _strip_quoted_examples(_normalize_market_typos(message))
    if not text:
        return False
    return any(p.search(text) for p in _COMPILED_LOOKUP)


def extract_wallet_address(message: str) -> str | None:
    """Return the first EVM wallet address mentioned in a user message."""
    match = _WALLET_ADDRESS_RE.search(message or "")
    return match.group(0).lower() if match else None


def extract_condition_id(message: str) -> str | None:
    """Return a Polymarket condition ID (0x + 64 hex chars) from a message."""
    match = _CONDITION_ID_RE.search(message or "")
    return match.group(1).lower() if match else None


def should_route_smart_money(message: str) -> bool:
    """True when the user asks for smart-money / leaderboard analytics."""
    text = _strip_quoted_examples(message or "")
    if not text:
        return False
    if should_route_wallet_lookup(text):
        return False
    if extract_condition_id(text):
        return _looks_like_smart_money_query(text)
    return (
        any(p.search(text) for p in _COMPILED_COHORT)
        or any(p.search(text) for p in _COMPILED_SMART_ACTIVITY)
        or any(p.search(text) for p in _COMPILED_MARKET_CONTEXT)
        or any(p.search(text) for p in _COMPILED_WALLET_LEADERBOARD)
        or any(p.search(text) for p in _COMPILED_WALLETS_FILTER)
        or _looks_like_smart_money_query(text)
    )


def _looks_like_smart_money_query(message: str) -> bool:
    text = (message or "").lower()
    keywords = (
        "smart money",
        "smart wallet",
        "smart wallets",
        "top holders",
        "top traders",
        "leaderboard",
        "whale activity",
        "cohort",
    )
    return any(keyword in text for keyword in keywords)


def should_route_wallet_lookup(message: str) -> bool:
    """True when the user asks for wallet detail/activity/similarity."""
    text = _strip_quoted_examples(message or "")
    if not text:
        return False
    if any(p.search(text) for p in _COMPILED_WALLET_LOOKUP):
        return True
    # In a tools context, a bare address is a wallet-detail request, not memory.
    return bool(extract_wallet_address(text))


def _has_lookup_verb(message: str) -> bool:
    return any(p.search(message) for p in _COMPILED_LOOKUP_VERBS)


def _mentions_market_topic(message: str) -> bool:
    lower = message.lower()
    return any(noun in lower for noun in _MARKET_TOPIC_NOUNS)


def should_route_market_lookup(message: str) -> bool:
    """Broad routing gate for market tools.

    Preference statements and explicit remember requests always route to memory,
    even when they mention 'markets' or 'prediction markets'.
    """
    text = _normalize_market_typos(message)
    if not text:
        return False
    if should_route_wallet_lookup(text):
        return False
    if (
        is_explicit_remember(text)
        or is_memory_instruction(text)
        or is_preference_statement(text)
        or is_contextual_memory_affirmation(text)
    ):
        return False
    if is_market_lookup(text):
        return True
    # Noun-only mentions (e.g. "prediction markets") need an explicit lookup verb.
    if _mentions_market_topic(text) and _has_lookup_verb(text):
        return True
    return False


def should_skip_zep_ingest(message: str) -> bool:
    """Ephemeral action queries and anti-memory statements must not hit Zep."""
    return (
        should_route_market_lookup(message)
        or should_route_wallet_lookup(message)
        or should_route_smart_money(message)
        or should_skip_memory_extraction(message)
    )


def classify_intent(message: str) -> TurnIntent:
    if should_route_wallet_lookup(message):
        return TurnIntent.WALLET_LOOKUP
    if should_route_smart_money(message):
        return TurnIntent.SMART_MONEY
    if should_route_market_lookup(message):
        return TurnIntent.MARKET_LOOKUP
    return TurnIntent.MEMORY


_IDENTITY_MEMORY_PATTERNS = (
    re.compile(r"\bmy\s+name\s+is\s+(.+)$", re.IGNORECASE),
    re.compile(r"\b(?:i\s+am|i'?m|call\s+me)\s+([A-Z][\w]+(?:\s+[A-Z][\w]+)?)\s*\.?$", re.IGNORECASE),
    re.compile(r"\bmy\s+email\s+is\s+(\S+@\S+)\b", re.IGNORECASE),
)


def _title_phrase(phrase: str) -> str:
    parts = [p.capitalize() for p in phrase.strip().split() if p]
    return " ".join(parts)


def fast_refine_memory_text(message: str) -> str | None:
    """Deterministic refinement for common identity/preference statements (no LLM)."""
    text = " ".join((message or "").strip().split())
    if not text:
        return None

    source = strip_explicit_remember_prefix(text) if is_explicit_remember(text) else text

    for pattern in _IDENTITY_MEMORY_PATTERNS:
        m = pattern.search(source)
        if not m:
            continue
        if "email" in pattern.pattern:
            return f"My email is {m.group(1).strip()}."
        if "name is" in pattern.pattern:
            return f"My name is {_title_phrase(m.group(1).rstrip('.!?'))}."
        return f"I am {_title_phrase(m.group(1).rstrip('.!?'))}."

    if is_preference_statement(source):
        cleaned = source.rstrip(".!?")
        if cleaned:
            return cleaned[0].upper() + cleaned[1:] + "."

    return None
