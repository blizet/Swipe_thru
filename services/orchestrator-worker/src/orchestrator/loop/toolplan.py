"""Deterministic repair of the tool calls the planner asked for.

The planner is an LLM, so its calls get checked before they run:

- the tool must be in this agent's allowlist;
- a query must be real keywords, not a URL or a whole headline;
- an identifier passed to a detail tool must be one an earlier tool returned;
- a call already made **this wake** is not made again — the dedupe set spans
  every pass, so going back to Load Context cannot re-fetch the same thing;
- discovery runs before the follow-ups that depend on it.

None of this is judgement. It only stops calls that would fail or waste a slot.
"""
from __future__ import annotations

import json
import re
from typing import Any

from orchestrator.mcp.memory_tools import MEMORY_TOOL_NAMES, normalize_memory_depth

# Detail tools: each needs an identifier that some earlier tool surfaced.
# Discovery tools introduce identifiers, so they run first.
GROUNDED_FOLLOWUP_TOOLS = frozenset(
    {
        "get_market_snapshot",
        "get_smart_money_context",
        "get_twitter_tweet_by_id",
        "get_wallet_overview",
    }
)

# Tools whose free-text query must be sanitised before it goes out.
SEARCH_QUERY_TOOLS = frozenset(
    {
        "find_markets",
        "get_event_bundle",
        "search_news_advanced",
        "websearch",
        "twitter_websearch",
        # The planner chooses whether and when graph retrieval is useful. This
        # only prevents an accidental full-headline/empty query from wasting a
        # focused search once it has made that choice.
        "search_memory_graph",
        "load_memory_graph",
    }
)

# Search tools that work without a query: the call is a valid filter or feed read.
QUERY_OPTIONAL_TOOLS = frozenset({"search_news_advanced"})

# Tools whose provider accepts a ``queries`` list (several questions, one call).
BATCH_QUERY_TOOLS = frozenset({"websearch"})

# Tools whose provider matches the query literally, word for word and in order
# (Predexon's keyset ``search``), so word order and inflection change the answer.
LITERAL_QUERY_TOOLS = frozenset({"find_markets"})

_GROUNDED_ID_ARG_KEYS: dict[str, str] = {
    "condition_id": "condition_id",
    "conditionId": "condition_id",
    "slug": "slug",
    "market_slug": "slug",
    "tweet_id": "tweet_id",
    "tweetId": "tweet_id",
    "graph_id": "graph_id",
    # get_wallet_overview's own parameter. Its absence meant the tool was
    # listed as grounded and gated on nothing.
    "wallet": "wallet",
    "wallet_address": "wallet",
    "address": "wallet",
    "company_id": "company_id",
    "companyId": "company_id",
}

# Orchestration vocabulary that must never reach a search backend as a topic.
_QUERY_STOPWORDS = frozenset(
    {
        "trigger",
        "event",
        "assess",
        "tradable",
        "tradeable",
        "impact",
        "breaking",
        "relevant",
        "news",
        "newly",
        "discovered",
        "market",
        "markets",
        "alignment",
        "reevaluate",
        "evaluate",
        "open",
        "theses",
        "thesis",
        "under",
        "focus",
        "update",
        "graph",
        "rule",
        "gather",
        "context",
    }
)


# Keeps ``site:example.com`` whole; everything else is a plain word token.
_QUERY_TOKEN_RE = re.compile(r"[a-z0-9]+(?::[a-z0-9.\-]+)?")


def _stem(token: str) -> str:
    """Collapse the inflections that make one intent look like three.

    Guarded at four characters so real words are not truncated into
    collisions: ``polls``/``polling``/``poll`` converge, ``gas`` stays ``gas``.

    Only ``-ing`` and ``-s`` are stripped. Adding ``-es`` looks tempting but
    sends ``strikes`` to ``strik`` while ``strike`` stays put, so the pair stops
    matching — the exact case this is for. A missed collapse costs one extra
    search; a wrong one silently drops research, so the rules stay few.
    """
    for suffix in ("ing", "s"):
        if token.endswith(suffix) and len(token) - len(suffix) >= 4:
            return token[: -len(suffix)]
    return token


def normalize_query(text: Any) -> str:
    """Case-, order- and inflection-insensitive identity of a search query."""
    tokens = _QUERY_TOKEN_RE.findall(str(text or "").lower())
    return " ".join(sorted(_stem(tok) for tok in tokens if tok not in _QUERY_STOPWORDS))


def literal_query(text: Any) -> str:
    """Identity of a literal, in-order search: case and spacing only.

    ``iran ceasefire`` and ``ceasefire iran`` are two different questions to a
    literal title match, so collapsing them would drop a search that could
    find markets the first one cannot.
    """
    return " ".join(str(text or "").lower().split())


def clean_query_list(raw: Any) -> list[str]:
    """Ordered, whitespace-normalised, case-insensitively deduped questions.

    Mirrors the provider's own coalescing so a batch is deduped before it is
    billed rather than after.
    """
    if isinstance(raw, str):
        values: list[Any] = [raw]
    elif isinstance(raw, (list, tuple)):
        values = list(raw)
    else:
        return []
    terms: list[str] = []
    seen: set[str] = set()
    for value in values:
        text = re.sub(r"\s+", " ", str(value or "")).strip()
        if not text:
            continue
        key = text.lower()
        if key in seen:
            continue
        seen.add(key)
        terms.append(text)
    return terms


def call_key(tool: str, arguments: dict[str, Any]) -> str:
    """Stable identity of a call, for wake-wide dedupe.

    Search tools compare on normalised query text rather than bytes. Byte
    equality caught almost nothing in practice: ``Iceland EU referendum poll``
    / ``polling`` / ``polls`` are three distinct keys and all three were
    billed. ``limit`` is excluded because asking for more results is not a
    different question. A literal-match tool (``LITERAL_QUERY_TOOLS``) keys on
    its words in order instead, since reordering them changes what it finds.
    """
    payload: Any = arguments
    if tool in SEARCH_QUERY_TOOLS and isinstance(arguments, dict):
        identity = literal_query if tool in LITERAL_QUERY_TOOLS else normalize_query
        payload = {k: v for k, v in arguments.items() if k != "limit"}
        for key in ("query", "q", "keywords"):
            if key in payload:
                payload[key] = identity(payload[key])
        if tool in MEMORY_TOOL_NAMES:
            # Keyed on the depth the search actually runs at, so an omitted
            # depth and the default are one call, and 9 is the same as 3.
            payload["depth"] = normalize_memory_depth(payload.get("depth"))
        if "queries" in payload:
            payload["queries"] = sorted(
                {identity(term) for term in clean_query_list(payload["queries"])}
            )
    try:
        args = json.dumps(payload, sort_keys=True, default=str)
    except (TypeError, ValueError):
        args = str(payload)
    return f"{tool}:{args}"


def safe_query_from_text(*parts: str) -> str:
    """Fall back to real content tokens pulled out of the wake text."""
    blob = " ".join(str(p or "") for p in parts)
    tokens = [
        tok
        for tok in re.findall(r"[a-z0-9]{3,}", blob.lower())
        if tok not in _QUERY_STOPWORDS
    ]
    return " ".join(tokens[:6]) if tokens else "market"


def is_polluted_query(query: str, *, wake_text: str = "") -> bool:
    """True when a query is a URL, orchestration metadata, or a whole headline."""
    raw = str(query or "").strip()
    if not raw:
        return True
    lowered = raw.lower()
    if lowered.startswith(("http://", "https://", "www.")) or "://" in lowered:
        return True
    normalized = re.sub(r"\s+", " ", lowered)
    if normalized == "trigger" or normalized.startswith("trigger "):
        return True
    wake = re.sub(r"\s+", " ", str(wake_text or "").strip().lower())
    # A verbatim headline is a sentence, not a search query.
    if wake and len(wake) >= 24 and normalized == wake:
        return True
    return False


def prepare_arguments(
    tool: str,
    arguments: Any,
    *,
    wake_text: str = "",
    goal: str = "",
) -> dict[str, Any]:
    """Sanitise one call's arguments in place-safe fashion."""
    args = dict(arguments) if isinstance(arguments, dict) else {}
    if tool not in SEARCH_QUERY_TOOLS:
        return args
    # Event lookup also accepts a resolved event/tag selector. Do not invent a
    # free-text query beside it, or a precise slug lookup becomes a broad search.
    if tool == "get_event_bundle" and (
        str(args.get("event_slug") or "").strip() or str(args.get("tag") or "").strip()
    ):
        return args
    # A batched research call carries its questions in ``queries``. Falling
    # through to the single-query repair below would find no ``query``, judge
    # the empty string polluted, and invent one from the wake text — one extra
    # fabricated question billed on every batch.
    batched = clean_query_list(args.get("queries"))
    if tool in BATCH_QUERY_TOOLS and batched:
        args["queries"] = clean_query_list(
            [
                safe_query_from_text(wake_text, goal)
                if is_polluted_query(term, wake_text=wake_text)
                else term
                for term in batched
            ]
        )
        args.pop("query", None)
        args.pop("q", None)
        return args
    # No other search tool accepts ``queries``; leaving it on would fail the
    # whole call as "bad arguments" rather than degrade to a single query.
    args.pop("queries", None)
    key = "query" if ("query" in args or "q" not in args) else "q"
    raw = str(args.get("query") or args.get("q") or "").strip()
    if not raw and tool in QUERY_OPTIONAL_TOOLS:
        # Its documented modes (latest feed, coins, engine_types, min_score) need
        # no query; inventing one from the wake text turned each into a topic
        # search for the wake's own headline.
        args.pop("query", None)
        args.pop("q", None)
        return args
    if is_polluted_query(raw, wake_text=wake_text):
        args[key] = safe_query_from_text(wake_text, goal)
    elif raw:
        args[key] = raw
    else:
        args[key] = safe_query_from_text(wake_text, goal)
    return args


def register_ids(
    registry: dict[str, set[str]],
    observation: dict[str, Any],
    *,
    market_ids: bool = True,
) -> None:
    """Record every identifier a tool result surfaced, so follow-ups can use them.

    ``market_ids=False`` is read-only ingest: a stage other than Load Context
    may look at a market again, but must not make a NEW one reachable. Only the
    two market buckets are withheld — a wallet or a company id surfaced while
    verifying is still a legitimate handle for a later targeted request, and
    neither can become a tradeable position on its own.
    """
    if not isinstance(observation, dict):
        return
    withheld = {"condition_id", "slug"} if not market_ids else set()

    def _add(bucket: str, value: str) -> None:
        if bucket not in withheld and value:
            registry[bucket].add(value)

    for cid in observation.get("condition_ids") or []:
        _add("condition_id", str(cid or "").strip().lower())

    def _absorb(row: Any) -> None:
        if not isinstance(row, dict):
            return
        for key, bucket in (
            ("condition_id", "condition_id"),
            ("conditionId", "condition_id"),
            ("slug", "slug"),
            ("market_slug", "slug"),
            ("tweet_id", "tweet_id"),
            ("tweetId", "tweet_id"),
            ("graph_id", "graph_id"),
            # Both were missing entirely. ``get_wallet_overview`` sits in
            # GROUNDED_FOLLOWUP_TOOLS but had no arg key below, so its address
            # was never checked against anything and an invented wallet was
            # dispatched. A bucket is what makes a targeted request checkable.
            ("wallet", "wallet"),
            ("wallet_address", "wallet"),
            ("proxyWallet", "wallet"),
            ("company_id", "company_id"),
            ("companyId", "company_id"),
        ):
            val = str(row.get(key) or "").strip().lower()
            if val and not val.startswith("http"):
                _add(bucket, val)

    def _absorb_tweet(row: Any) -> None:
        """Register one tweet row's id.

        Tweet rows key their id as plain ``id`` — that is the shape
        ``tool_observations`` builds for every tweet-returning mode. A market
        row also carries an ``id``, so this mapping is deliberately NOT part of
        ``_absorb`` above: folding it in there would file market ids in the
        tweet bucket and let the model "ground" a tweet lookup on a market.

        Without this, ``get_twitter_tweet_by_id`` was unreachable. The only
        builder emitting a registerable ``tweet_id`` was that tool's own, so a
        first call could never be grounded and every one was rejected as
        ``ungrounded_tweet_id``.
        """
        if not isinstance(row, dict):
            return
        for key in ("tweet_id", "tweetId", "id"):
            val = str(row.get(key) or "").strip().lower()
            if val and not val.startswith("http"):
                registry["tweet_id"].add(val)
                return

    def _absorb_wallet(row: Any) -> None:
        """Register one wallet address.

        Wallet rows key their address as plain ``address`` — the shape every
        holder / leaderboard / similar-wallet builder produces. ``address`` is
        NOT part of ``_absorb`` above on purpose: other row types use it for
        unrelated things, and filing one of those in the wallet bucket would
        let the model "ground" a wallet lookup on something that is not a
        wallet. Only the lists below are walked.
        """
        if not isinstance(row, dict):
            return
        val = str(
            row.get("address") or row.get("wallet") or row.get("proxyWallet") or ""
        ).strip().lower()
        if val and not val.startswith("http"):
            _add("wallet", val)

    def _absorb_company(row: Any) -> None:
        """Register a company handle.

        ``get_company_report_text`` is addressed by the ticker/cik/name that
        ``search_companies`` and ``get_company_info`` hand back, so those are
        what a later request may legally name.
        """
        if not isinstance(row, dict):
            return
        for key in ("cik", "ticker", "name"):
            val = str(row.get(key) or "").strip().lower()
            if val and not val.startswith("http"):
                _add("company_id", val)

    salient = observation.get("salient")
    if not isinstance(salient, dict):
        return
    _absorb(salient)
    for row in salient.get("markets") or []:
        _absorb(row)
    for row in salient.get("tweets") or []:
        _absorb_tweet(row)
    for key in ("holders", "market_leaderboard", "similar_wallets"):
        for row in salient.get(key) or []:
            _absorb_wallet(row)
    _absorb_wallet(salient)
    cluster = salient.get("wallet_cluster")
    if isinstance(cluster, dict):
        for member in cluster.get("members") or []:
            if isinstance(member, str) and member.strip():
                _add("wallet", member.strip().lower())
            else:
                _absorb_wallet(member)
    # search_companies / get_company_info both emit salient["rows"].
    for row in salient.get("rows") or []:
        _absorb_company(row)
    inner = salient.get("market")
    if isinstance(inner, dict):
        _absorb(inner)


# Shortest prefix worth treating as a truncated identifier. A condition_id is 66
# characters; models abbreviate them to roughly 20. Well above any real slug
# fragment, so a short slug can never be "repaired" into an unrelated market.
_MIN_PREFIX_REPAIR_LEN = 12


def resolve_id_prefixes(
    tool: str, arguments: dict[str, Any], registry: dict[str, set[str]]
) -> tuple[dict[str, Any], list[str]]:
    """Restore identifiers the model abbreviated. Returns (arguments, repairs).

    Models truncate 66-character condition_ids to about 20 when copying them
    into a tool call. The id is real and was genuinely returned this wake, so
    rejecting it as ungrounded loses a market the agent had correctly picked,
    for a reason that has nothing to do with the market.

    Only an **unambiguous** prefix is completed — exactly one known identifier
    may extend it. Two candidates means we cannot know which market was meant,
    and guessing there would fetch the wrong one, which is worse than failing.
    """
    if tool not in GROUNDED_FOLLOWUP_TOOLS:
        return arguments, []

    repairs: list[str] = []
    out = dict(arguments or {})
    for arg_key, bucket in _GROUNDED_ID_ARG_KEYS.items():
        raw = out.get(arg_key)
        if raw in (None, ""):
            continue
        val = str(raw).strip().lower()
        if len(val) < _MIN_PREFIX_REPAIR_LEN:
            continue
        # Already good in either bucket — nothing to repair.
        known = (registry.get(bucket) or set()) | (
            registry.get("slug" if bucket == "condition_id" else "condition_id") or set()
        )
        if val in known:
            continue
        matches = sorted(k for k in known if len(k) > len(val) and k.startswith(val))
        if len(matches) != 1:
            continue
        out[arg_key] = matches[0]
        repairs.append(f"{arg_key}: {val}… -> {matches[0]}")
    return out, repairs


def ungrounded_reason(
    tool: str, arguments: dict[str, Any], registry: dict[str, set[str]]
) -> str:
    """Why this call's identifier cannot be trusted — empty string when it can.

    Only detail tools are gated. Discovery tools are how identifiers enter the
    registry in the first place, so they are never blocked.
    """
    if tool not in GROUNDED_FOLLOWUP_TOOLS:
        return ""
    for arg_key, bucket in _GROUNDED_ID_ARG_KEYS.items():
        raw = arguments.get(arg_key)
        if raw in (None, ""):
            continue
        val = str(raw).strip().lower()
        if not val or val in (registry.get(bucket) or set()):
            continue
        # A condition_id slot may legitimately carry a slug and vice versa.
        if bucket == "condition_id" and val in (registry.get("slug") or set()):
            continue
        if bucket == "slug" and val in (registry.get("condition_id") or set()):
            continue
        return (
            f"ungrounded_{bucket}: {val} was not returned by any tool in this "
            "wake — call a discovery tool first"
        )
    return ""


def split_waves(
    calls: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """(discovery, follow-ups). Follow-ups run second so same-pass ids resolve."""
    discovery = [c for c in calls if str(c.get("tool") or "") not in GROUNDED_FOLLOWUP_TOOLS]
    followups = [c for c in calls if str(c.get("tool") or "") in GROUNDED_FOLLOWUP_TOOLS]
    return discovery, followups


BACKGROUND_TOOLS = frozenset({"websearch"})


def partition_background_calls(
    calls: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Split planner calls into (blocking, background).

    Background tools start as soon as the planner names them and do not sit
    inside the discovery/follow-up ``asyncio.gather``. Only ``websearch`` is
    background today so a search does not block market tools.
    """
    blocking = [c for c in calls if str(c.get("tool") or "") not in BACKGROUND_TOOLS]
    background = [c for c in calls if str(c.get("tool") or "") in BACKGROUND_TOOLS]
    return blocking, background


def normalize_calls(
    raw_calls: Any,
    *,
    allowed: set[str],
    unlocked: set[str] | None = None,
    normal: frozenset[str] | set[str] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Split the planner's requested calls into (runnable, rejected).

    Two gates, in order. ``allowed`` is what the agent owns at all. ``normal``
    plus ``unlocked`` is what it may reach for on THIS pass: a tool classed
    on-demand is expensive and answers a question about one named thing, so it
    opens only when a stage asked for it and said which thing it meant.

    Rejection rather than omission is deliberate. A tool merely left out of the
    catalog is one the planner can still name and be quietly ignored; a rejected
    call appears in ``skipped_calls`` with its reason, so the next planner turn
    is told what it may not do and why.
    """
    runnable: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    reachable = None
    if normal is not None:
        reachable = set(normal) | set(unlocked or set())
    for call in raw_calls or []:
        if not isinstance(call, dict):
            continue
        tool = str(call.get("tool") or "").strip()
        if not tool:
            continue
        args = call.get("arguments")
        entry = {"tool": tool, "arguments": args if isinstance(args, dict) else {}}
        # The memory-scope entity a discovery call is for: never a tool
        # argument, but carried to the executor so every market it surfaces
        # is attributed to that entity (``WakeState.market_scope``).
        scope_node = str(call.get("scope_node") or "").strip()
        if scope_node:
            entry["scope_node"] = scope_node
        elif call.get("outside_scope"):
            # A medium or high wake's discovery outside its memory scope,
            # counted by the executor when it runs.
            entry["outside_scope"] = True
        if tool not in allowed:
            rejected.append({**entry, "reason": "not_in_allowlist"})
            continue
        if reachable is not None and tool not in reachable:
            rejected.append({**entry, "reason": "not_unlocked"})
            continue
        runnable.append(entry)
    return runnable, rejected
