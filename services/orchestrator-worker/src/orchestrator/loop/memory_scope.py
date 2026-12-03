"""What a wake may research and trade: its operator's memory, walked forward.

The audit that prompted this found an agent whose memory gate said "related"
on 43 of 45 wakes and entered ten markets its memory never mentioned. The gate
was one boolean the model answered for itself; nothing after it tied a market
to memory. This module is the deterministic half of the replacement:

- the planner names the memory entities an event is about (``seed_node_ids``);
- ``compute_scope`` walks cause→effect edges forward from them, up to the
  agent's hop limit, so a teaching "Trump's posts move the Strait of Hormuz"
  puts Hormuz — and whatever Hormuz moves — in scope for a Trump post;
- discovery is tagged with the in-scope entity it is for, and an entry must
  cite the entity and the path that reaches it, which ``validate_path`` checks.

Everything runs on the snapshot the wake already holds (``loop.memory``), with
no Zep call: a local search over a few hundred facts takes under a millisecond
where Zep's search took ~300 ms per wake.

Which way an edge runs is the ontology's (``app/graph/ontology.py``):
``INFLUENCES`` and ``INVALIDATES`` say the source acts on the target, so they
are walked forward only; ``CO_RELATES`` is symmetric; the rest describe the
operator's rules about an entity and attach to it without widening scope.
"""
from __future__ import annotations

import json
import logging
import math
import os
import re
from collections import Counter, defaultdict, deque
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from formatting.untrusted import neutralize_markup

if TYPE_CHECKING:
    from orchestrator.loop.state import WakeState

logger = logging.getLogger(__name__)

TRAVERSE_FORWARD = "forward"
TRAVERSE_BOTH = "both"
TRAVERSE_CONTEXT = "context"
_TRAVERSALS = (TRAVERSE_FORWARD, TRAVERSE_BOTH, TRAVERSE_CONTEXT)

DEFAULT_EDGE_SEMANTICS: dict[str, str] = {
    "INFLUENCES": TRAVERSE_FORWARD,
    "INVALIDATES": TRAVERSE_FORWARD,
    "CO_RELATES": TRAVERSE_BOTH,
    "REQUIRES": TRAVERSE_CONTEXT,
    "DEFINES": TRAVERSE_CONTEXT,
    "STANCE": TRAVERSE_CONTEXT,
    "MONITORS": TRAVERSE_CONTEXT,
}
EDGE_SEMANTICS_ENV = "ORCHESTRATOR_MEMORY_EDGE_SEMANTICS"

DEFAULT_SCOPE_HOPS = 3
MAX_SCOPE_HOPS = 3
# An INFLUENCES edge the operator marked this unsure of is reached but not
# walked beyond: a weak link is not a chain.
MIN_TRAVERSE_CONFIDENCE = 0.3
MAX_SEED_CANDIDATES = 12
MAX_RULES_PER_NODE = 8
# A stake on an entity this many hops out is scaled by this much. Deeper is
# more inference between the event and the market, so less conviction.
HOP_STAKE_MULTIPLIER = {0: 1.0, 1: 1.0, 2: 0.75, 3: 0.5}
# From this hop on, an entry must also cite evidence that the intermediate
# link actually moved — not merely that memory says it can.
EVIDENCE_REQUIRED_FROM_HOP = 2


SCOPE_ENFORCE_ENV = "ORCHESTRATOR_MEMORY_SCOPE_ENFORCE"
DISCOVERY_TOOLS = frozenset({"find_markets", "get_event_bundle"})
# Research that reads the open world: web, news and social search take free
# text the model writes, so each question must name an entity in the scope.
EXTERNAL_RESEARCH_TOOLS = frozenset({"websearch", "twitter_websearch", "search_news_advanced"})
# Tools whose results are the market itself (its question, prices, book). A
# claim resting only on these states a quote, not a belief, so it does not
# count for or against the memory floor.
MARKET_DATA_TOOLS = frozenset({"find_markets", "get_event_bundle", "get_market_snapshot"})
SEEDED_DISCOVERY_CAP = 8
# Of the seeded searches, how many are kept for hop >= 2 entities when the
# scope has more entities than the cap. Without a reserve, a wide hop 0-1
# layer filled every slot and second/third-order entities were never searched.
# Unused deep slots go back to the shallow layer. To be tuned from scope audits.
SEEDED_DEEP_RESERVE = 3
# A causal link with no stated confidence ranks as this, between the walk's
# own cut-off (MIN_TRAVERSE_CONFIDENCE) and certainty.
DEFAULT_PATH_CONFIDENCE = 0.5

# When the planner names no valid seed: "off" fails closed as before;
# "shadow" (default) records which entities the event names outright and how
# big a scope they would open, without changing the verdict; "on" seeds the
# wake from them. Only an entity whose whole name appears in the event's own
# words qualifies, so a fallback seed is still the operator's memory, named by
# the event itself.
SEED_FALLBACK_ENV = "ORCHESTRATOR_SEED_FALLBACK"
SEED_FALLBACK_MODES = ("off", "shadow", "on")
SEED_FALLBACK_MAX = 3


def seed_fallback_mode() -> str:
    raw = os.environ.get(SEED_FALLBACK_ENV, "shadow").strip().lower()
    return raw if raw in SEED_FALLBACK_MODES else "shadow"


def enforcement_enabled() -> bool:
    """The emergency switch; on unless explicitly turned off."""
    return os.environ.get(SCOPE_ENFORCE_ENV, "on").strip().lower() not in {"0", "off", "false", "no"}


def confined(state: WakeState) -> bool:
    """Whether the wake must stay inside its memory scope: a ``low`` temperature.

    Confined, an event nothing in memory is about ends the wake, discovery
    outside the scope is dropped, and an entry outside it is refused. Above
    ``low`` all three go on and are flagged instead.
    """
    from orchestrator.loop import checks

    return checks.memory_temperature(state) == checks.LOW


def enforced_for(state: WakeState) -> bool:
    """Whether this wake researches and enters only inside a memory scope.

    An agent that has memory bound to it (a graph, or its personal graph) and
    is not a book wake: managing what is held never waits on memory. With the
    pin switched off there is no snapshot to scope from, so nothing is enforced.
    """
    from core.config import orchestrator_memory_pin_enabled

    return bool(
        enforcement_enabled()
        and orchestrator_memory_pin_enabled()
        and state.memory.graph_manifest
        and str(state.wake_role or "unified") != "book"
    )


def edge_semantics() -> dict[str, str]:
    """The table, with any operator override from the environment applied.

    With the ``invalidates_as_context`` check on, INVALIDATES stops widening
    the scope: a falsifier is an argument against what it targets, not a
    cause of it. It then attaches to its target as a rule (a counter-rule the
    entry must answer). An explicit table override still wins.
    """
    from orchestrator.loop import checks

    table = dict(DEFAULT_EDGE_SEMANTICS)
    if checks.check_mode(checks.INVALIDATES_AS_CONTEXT) == "on":
        table["INVALIDATES"] = TRAVERSE_CONTEXT
    raw = os.environ.get(EDGE_SEMANTICS_ENV, "").strip()
    if not raw:
        return table
    try:
        override = json.loads(raw)
    except ValueError:
        logger.warning("%s is not JSON; ignored", EDGE_SEMANTICS_ENV)
        return table
    if isinstance(override, dict):
        for name, mode in override.items():
            mode = str(mode or "").strip().lower()
            if mode in _TRAVERSALS:
                table[str(name).strip().upper()] = mode
    return table


def traversal_for(edge_name: str, table: dict[str, str] | None = None) -> str:
    table = table if table is not None else edge_semantics()
    return table.get(str(edge_name or "").strip().upper(), TRAVERSE_CONTEXT)


def scope_hops(config: Any) -> int:
    """The agent's own hop limit, 1..3 (default 3), by the rule both sides share."""
    from contracts.agent.config import normalize_memory_scope_hops

    return normalize_memory_scope_hops(getattr(config, "memory_scope_hops", None))


# ---------------------------------------------------------------------------
# Local search over the snapshot
# ---------------------------------------------------------------------------

_STOP = frozenset(
    "the a an and or of to in on for with by at from as is are was were be been "
    "it its this that these those not no but if than then into about over after "
    "before under said says say new will would could may might has have had his "
    "her their our your user users operator".split()
)


def tokens(text: Any) -> list[str]:
    out: list[str] = []
    for word in re.findall(r"[a-z0-9]+", str(text or "").lower()):
        if len(word) <= 2 or word in _STOP:
            continue
        if len(word) > 4 and word.endswith("s") and not word.endswith("ss"):
            word = word[:-1]
        out.append(word)
    return out


@dataclass
class _Bm25:
    docs: list[tuple[str, list[str]]]
    k1: float = 1.2
    b: float = 0.75
    _tf: list[Counter] = field(default_factory=list)
    _idf: dict[str, float] = field(default_factory=dict)
    _avg: float = 1.0

    def __post_init__(self) -> None:
        self._tf = [Counter(words) for _key, words in self.docs]
        df = Counter(word for _key, words in self.docs for word in set(words))
        n = max(1, len(self.docs))
        self._idf = {w: math.log(1 + (n - c + 0.5) / (c + 0.5)) for w, c in df.items()}
        self._avg = (sum(len(words) for _key, words in self.docs) / n) or 1.0

    def search(self, text: Any, *, limit: int) -> list[tuple[str, float]]:
        wanted = set(tokens(text))
        if not wanted:
            return []
        scored: list[tuple[float, str]] = []
        for (key, words), tf in zip(self.docs, self._tf):
            score = 0.0
            for word in wanted:
                count = tf.get(word)
                if count:
                    norm = count + self.k1 * (1 - self.b + self.b * len(words) / self._avg)
                    score += self._idf[word] * count * (self.k1 + 1) / norm
            if score > 0:
                scored.append((score, key))
        scored.sort(key=lambda row: (-row[0], row[1]))
        return [(key, round(score, 4)) for score, key in scored[:limit]]


@dataclass
class ScopeIndex:
    """Built once per snapshot and cached on it: directed edges and two indexes."""

    out_edges: dict[str, list[Any]]
    in_edges: dict[str, list[Any]]
    by_fact_id: dict[str, Any]
    nodes: _Bm25
    facts: _Bm25


def scope_index(memory: Any) -> ScopeIndex:
    cached = getattr(memory, "_scope_index", None)
    if cached is not None:
        return cached
    out_edges: dict[str, list[Any]] = defaultdict(list)
    in_edges: dict[str, list[Any]] = defaultdict(list)
    touching: dict[str, list[str]] = defaultdict(list)
    for fact in memory.facts:
        if fact.source:
            out_edges[fact.source].append(fact)
            touching[fact.source].append(fact.text)
        if fact.target:
            in_edges[fact.target].append(fact)
            if fact.target != fact.source:
                touching[fact.target].append(fact.text)
    node_docs = []
    for uuid, (name, _labels) in memory.nodes.items():
        if memory.is_hub(uuid):
            continue
        # The name weighs three times its facts: a node is about its name first.
        words = tokens(name) * 3
        for text in touching.get(uuid, [])[:30]:
            words += tokens(text)
        if words:
            node_docs.append((uuid, words))
    fact_docs = [
        (fact.id, tokens(f"{fact.text} {memory.node_name(fact.source)} {memory.node_name(fact.target)}"))
        for fact in memory.facts
    ]
    index = ScopeIndex(
        out_edges=dict(out_edges),
        in_edges=dict(in_edges),
        by_fact_id={fact.id: fact for fact in memory.facts},
        nodes=_Bm25(node_docs),
        facts=_Bm25([doc for doc in fact_docs if doc[1]]),
    )
    try:
        memory._scope_index = index
    except AttributeError:
        pass
    return index


def candidate_seeds(memory: Any, texts: list[str], *, limit: int = MAX_SEED_CANDIDATES) -> list[tuple[str, float]]:
    """Memory entities the event's own words match, best first (hints only)."""
    if memory is None or not getattr(memory, "facts", None):
        return []
    index = scope_index(memory)
    best: dict[str, float] = {}
    for text in texts:
        for uuid, score in index.nodes.search(text, limit=limit):
            best[uuid] = max(best.get(uuid, 0.0), score)
    ranked = sorted(best.items(), key=lambda row: (-row[1], row[0]))
    return ranked[:limit]


def _names_phrase(name_words: list[str], text_words: list[str]) -> bool:
    """True when ``name_words`` appear in ``text_words`` as one unbroken run."""
    n = len(name_words)
    return any(text_words[i : i + n] == name_words for i in range(len(text_words) - n + 1))


def named_seeds(
    memory: Any, texts: list[str], *, limit: int = SEED_FALLBACK_MAX, temperature: str = "low"
) -> list[str]:
    """Memory entities the event names outright: the entity's name appears as
    one phrase inside a single event text. Best keyword match first.

    The deterministic fallback when the planner names no seed. Stricter than
    the probe's hints on purpose: a hint may share one word with the event;
    a fallback seed must be named by it. Words scattered across the event
    ("strait" in one sentence, "Hormuz" in another text) do not name an entity.

    Every non-hub entity is checked, not only the top keyword hits: an entity
    with a short document can rank below fact-heavy ones the event mentions
    only in passing, and being named outright must not depend on that rank.
    """
    if memory is None or not getattr(memory, "facts", None):
        return []
    text_words = [words for words in (tokens(text) for text in texts) if words]
    if not text_words:
        return []
    named: list[str] = []
    for uuid, (name, _labels) in memory.nodes.items():
        if memory.is_hub(uuid) or placeholder_rejected(memory, uuid, temperature=temperature):
            continue
        name_words = tokens(name)
        if name_words and any(_names_phrase(name_words, words) for words in text_words):
            named.append(uuid)
    if not named:
        return []
    index = scope_index(memory)
    score: dict[str, float] = {}
    for text in texts:
        for uuid, value in index.nodes.search(text, limit=len(index.nodes.docs) or 1):
            score[uuid] = max(score.get(uuid, 0.0), value)
    named.sort(key=lambda uuid: (-score.get(uuid, 0.0), uuid))
    return named[:limit]


def matching_facts(memory: Any, texts: list[str], *, limit: int) -> list[Any]:
    if memory is None or not getattr(memory, "facts", None):
        return []
    index = scope_index(memory)
    best: dict[str, float] = {}
    for text in texts:
        for fact_id, score in index.facts.search(text, limit=limit):
            best[fact_id] = max(best.get(fact_id, 0.0), score)
    ranked = sorted(best.items(), key=lambda row: (-row[1], row[0]))[:limit]
    return [index.by_fact_id[fid] for fid, _ in ranked if fid in index.by_fact_id]


# ---------------------------------------------------------------------------
# The scope
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ScopeNode:
    uuid: str
    short_id: str
    name: str
    hop: int
    path: tuple[str, ...]  # f- ids from a seed to this node, in order


@dataclass
class MemoryScope:
    seeds: list[str] = field(default_factory=list)
    nodes: dict[str, ScopeNode] = field(default_factory=dict)
    rules: dict[str, list[str]] = field(default_factory=dict)
    max_hops: int = DEFAULT_SCOPE_HOPS
    unclassified_edge_types: list[str] = field(default_factory=list)
    rejected_seed_ids: list[str] = field(default_factory=list)
    # "planner" or "auto" (the event named them; see ``named_seeds``).
    seed_source: str = "planner"
    # Entities the loop searched for markets on its own, in order.
    seeded: list[str] = field(default_factory=list)

    @property
    def active(self) -> bool:
        return bool(self.nodes)

    def contains(self, uuid: str) -> bool:
        return str(uuid or "") in self.nodes

    def by_short_id(self, short_id: str) -> ScopeNode | None:
        wanted = str(short_id or "").strip().lower().strip("[]")
        return next((node for node in self.nodes.values() if node.short_id == wanted), None)

    def ordered(self) -> list[ScopeNode]:
        return sorted(self.nodes.values(), key=lambda node: (node.hop, node.name.lower(), node.uuid))

    def to_audit(self) -> dict[str, Any]:
        return {
            "seeds": [self.nodes[s].short_id for s in self.seeds if s in self.nodes],
            "seed_source": self.seed_source,
            "seeded": list(self.seeded),
            "rejected_seed_ids": list(self.rejected_seed_ids),
            "max_hops": self.max_hops,
            "nodes": [
                {"id": node.short_id, "name": node.name, "hop": node.hop, "path": list(node.path)}
                for node in self.ordered()
            ],
            "rules": {
                self.nodes[uuid].short_id: list(ids)
                for uuid, ids in sorted(self.rules.items())
                if uuid in self.nodes
            },
            "unclassified_edge_types": list(self.unclassified_edge_types),
        }


def placeholder_rejected(memory: Any, uuid: str, *, temperature: str = "low") -> bool:
    """A placeholder entity ("named exchange") is refused as a seed when the
    ``placeholder_entity`` check is on for the agent's temperature: its scope
    would be every market of its kind. In shadow it is kept, and the entry
    veto records it."""
    from orchestrator.loop import checks, grounding

    return checks.check_mode(
        checks.PLACEHOLDER_ENTITY, temperature=temperature
    ) == "on" and grounding.is_placeholder_name(memory.node_name(uuid))


def anchoring_node(scope: Any, text: Any) -> "ScopeNode | None":
    """The nearest in-scope entity whose own words the text uses, or ``None``.

    "Specific" words only: "market", "price" or "event" tie a question to any
    entity and so to none (``grounding.GENERIC_TOKENS``).
    """
    from orchestrator.loop import grounding

    if scope is None or not getattr(scope, "active", False):
        return None
    words = grounding.specific_tokens(text)
    if not words:
        return None
    for node in scope.ordered():
        if words & grounding.specific_tokens(node.name):
            return node
    return None


def _research_questions(args: dict[str, Any]) -> list[str]:
    queries = args.get("queries")
    if isinstance(queries, list) and queries:
        return [str(q or "") for q in queries]
    coins = args.get("coins")
    coin_text = " ".join(str(c) for c in coins) if isinstance(coins, list) else str(coins or "")
    return [" ".join(str(args.get(k) or "") for k in ("query", "keyword")) + " " + coin_text]


def anchor_external(scope: Any, args: dict[str, Any]) -> tuple[dict[str, Any], list[str], int]:
    """An external research call reduced to the questions that name a scope entity.

    Returns ``(args, dropped, kept)``: the arguments with only the anchored
    questions (a single-question call is unchanged), the questions that name no
    scope entity, and how many questions are kept. ``kept == 0`` means no
    question of the call may run.
    """
    questions = _research_questions(args)
    anchored = [bool(anchoring_node(scope, q)) for q in questions]
    dropped = [q.strip() for q, ok in zip(questions, anchored) if not ok]
    kept = sum(anchored)
    out = dict(args)
    if isinstance(args.get("queries"), list) and args.get("queries") and dropped and kept:
        out["queries"] = [q for q, ok in zip(args["queries"], anchored) if ok]
    return out, dropped, kept


def resolve_seeds(memory: Any, seed_ids: Any, *, temperature: str = "low") -> tuple[list[str], list[str]]:
    """``(valid node uuids, rejected ids)``; a hub or an unknown id is rejected,
    and so is a placeholder entity once that check is on."""
    valid: list[str] = []
    rejected: list[str] = []
    for raw in seed_ids if isinstance(seed_ids, list) else []:
        short = str(raw or "").strip().lower().strip("[]")
        if not short:
            continue
        uuid = memory.node_by_short_id(short) if memory is not None else ""
        if not uuid or memory.is_hub(uuid) or placeholder_rejected(memory, uuid, temperature=temperature):
            rejected.append(short)
        elif uuid not in valid:
            valid.append(uuid)
    return valid, rejected


def node_sign(memory: Any, node: ScopeNode) -> int:
    """Which way memory says this entity moves with the event: +1 with it, -1
    against it, 0 unstated. The seed itself is +1 (it is the event's entity)."""
    from orchestrator.loop import grounding

    if not node.path:
        return 1
    index = scope_index(memory)
    signs = []
    for fact_id in node.path:
        fact = index.by_fact_id.get(fact_id)
        signs.append(grounding.edge_sign(fact.attributes) if fact is not None else 0)
    return grounding.path_sign(signs)


def _confidence(fact: Any) -> float | None:
    raw = fact.attributes.get("confidence")
    try:
        return float(raw) if raw is not None else None
    except (TypeError, ValueError):
        return None


def compute_scope(
    memory: Any,
    seed_uuids: list[str],
    *,
    max_hops: int = DEFAULT_SCOPE_HOPS,
    table: dict[str, str] | None = None,
) -> MemoryScope:
    """Breadth-first from the seeds along cause→effect edges, shortest path kept."""
    table = table if table is not None else edge_semantics()
    max_hops = max(1, min(MAX_SCOPE_HOPS, int(max_hops)))
    scope = MemoryScope(max_hops=max_hops)
    if memory is None or not seed_uuids:
        return scope
    index = scope_index(memory)
    unclassified: set[str] = set()
    queue: deque[str] = deque()
    stop_at: set[str] = set()
    for uuid in seed_uuids:
        if uuid in scope.nodes or memory.is_hub(uuid):
            continue
        scope.seeds.append(uuid)
        scope.nodes[uuid] = ScopeNode(uuid, memory.node_ids.get(uuid, ""), memory.node_name(uuid), 0, ())
        queue.append(uuid)
    while queue:
        here = queue.popleft()
        node = scope.nodes[here]
        steps: list[tuple[Any, str]] = []
        for fact in index.out_edges.get(here, []):
            mode = traversal_for(fact.name, table)
            if fact.name.upper() not in table:
                unclassified.add(fact.name.upper() or "RELATES_TO")
            if mode in (TRAVERSE_FORWARD, TRAVERSE_BOTH):
                steps.append((fact, fact.target))
        for fact in index.in_edges.get(here, []):
            if traversal_for(fact.name, table) == TRAVERSE_BOTH:
                steps.append((fact, fact.source))
        if node.hop >= max_hops or here in stop_at:
            continue
        for fact, other in steps:
            if not other or other == here or memory.is_hub(other) or other in scope.nodes:
                continue
            scope.nodes[other] = ScopeNode(
                other, memory.node_ids.get(other, ""), memory.node_name(other), node.hop + 1, (*node.path, fact.id)
            )
            confidence = _confidence(fact)
            if confidence is not None and confidence < MIN_TRAVERSE_CONFIDENCE:
                stop_at.add(other)
            queue.append(other)
    for uuid in scope.nodes:
        rules: list[str] = []
        for fact in [*index.out_edges.get(uuid, []), *index.in_edges.get(uuid, [])]:
            if traversal_for(fact.name, table) == TRAVERSE_CONTEXT and fact.id not in rules:
                rules.append(fact.id)
        if rules:
            scope.rules[uuid] = rules[:MAX_RULES_PER_NODE]
    scope.unclassified_edge_types = sorted(unclassified)
    return scope


def path_confidence(memory: Any, node: ScopeNode) -> float:
    """How strongly the operator's links carry the event to ``node``: the
    product of the confidences along its path (unstated = 0.5)."""
    index = scope_index(memory)
    strength = 1.0
    for fact_id in node.path:
        fact = index.by_fact_id.get(fact_id)
        confidence = _confidence(fact) if fact is not None else None
        strength *= DEFAULT_PATH_CONFIDENCE if confidence is None else max(0.0, min(1.0, confidence))
    return strength


def seeded_discovery_nodes(
    memory: Any,
    scope: MemoryScope,
    texts: list[str],
    *,
    limit: int,
    skip_names: set[str] | None = None,
    normalize: Any = None,
) -> list[ScopeNode]:
    """Which in-scope entities the loop searches for markets on its own.

    Every unsearched entity when they all fit. When they do not, up to
    ``SEEDED_DEEP_RESERVE`` slots (never more than half of ``limit``, so a
    one-slot wave still searches the seed) go to hop >= 2 entities and the rest to
    hop 0-1 in nearest-first order (the seeds, then their direct effects);
    unused shallow room goes back to the deep layer. Deep entities rank by how
    well the event's words match them, then by the stronger causal path.
    Entities already searched (``skip_names``, compared through ``normalize``)
    never take a slot.
    """
    norm = normalize if callable(normalize) else (lambda s: str(s or "").strip().lower())
    skip = skip_names or set()
    nodes = [n for n in scope.ordered() if n.name and norm(n.name) not in skip]
    if limit <= 0 or not nodes:
        return []
    if len(nodes) <= limit:
        return nodes

    relevance: dict[str, float] = {}
    if memory is not None and texts:
        index = scope_index(memory)
        for text in texts:
            for uuid, score in index.nodes.search(text, limit=len(index.nodes.docs) or 1):
                relevance[uuid] = max(relevance.get(uuid, 0.0), score)

    def rank(layer: list[ScopeNode]) -> list[ScopeNode]:
        return sorted(
            layer,
            key=lambda n: (-relevance.get(n.uuid, 0.0), -path_confidence(memory, n), n.hop, n.name.lower()),
        )

    shallow = [n for n in nodes if n.hop <= 1]
    deep = rank([n for n in nodes if n.hop >= 2])
    # The reserve is at most half the room: when the wave has little space
    # the seeds and their direct effects must still be searched first.
    deep_take = deep[: min(SEEDED_DEEP_RESERVE, limit // 2, len(deep))]
    # The shallow layer keeps its nearest-first order: the seeds themselves,
    # then their direct effects.
    shallow_take = shallow[: limit - len(deep_take)]
    picked = shallow_take + deep_take
    if len(picked) < limit:
        picked += [n for n in deep if n not in deep_take][: limit - len(picked)]
    return picked


def validate_path(memory: Any, scope: MemoryScope, node_uuid: str, fact_ids: Any) -> str:
    """``""`` when ``fact_ids`` walk from a seed to ``node_uuid``; else why not.

    The code-computed shortest path always passes; so does any other chain of
    traversable facts from a seed that is no longer than the agent's hop limit.
    """
    node = scope.nodes.get(str(node_uuid or ""))
    if node is None:
        return "node_not_in_scope"
    cited = [str(x or "").strip().lower().strip("[]") for x in (fact_ids if isinstance(fact_ids, list) else [])]
    cited = [x for x in cited if x]
    if list(node.path) == cited or (node.hop == 0 and not cited):
        return ""
    if not cited:
        return "path_missing"
    if len(cited) > scope.max_hops:
        return "path_too_long"
    index = scope_index(memory)
    table = edge_semantics()
    for start in scope.seeds:
        here = start
        for fact_id in cited:
            fact = index.by_fact_id.get(fact_id)
            if fact is None:
                return "unknown_fact_id"
            mode = traversal_for(fact.name, table)
            if mode == TRAVERSE_FORWARD and fact.source == here:
                here = fact.target
            elif mode == TRAVERSE_BOTH and here in (fact.source, fact.target):
                here = fact.target if fact.source == here else fact.source
            else:
                here = ""
                break
        if here == node.uuid:
            return ""
    return "path_does_not_reach_node"


HELD_IN_SCOPE = "in_scope"
HELD_PATH_BROKEN = "path_broken"
HELD_SCOPE_UNKNOWN = "scope_unknown"
# Opened outside memory on purpose, under a medium or high memory temperature.
HELD_OUTSIDE_MEMORY = "outside_memory"


def held_path_status(memory: Any, path: Any) -> str:
    """Whether a held position's booked memory path still holds in this memory.

    ``scope_unknown``: booked before scopes existed, or with no path at all.
    ``path_broken``: the entity is gone, or a fact on the path was invalidated,
    removed, or no longer runs cause→effect. A new position cannot be opened
    out of scope; a held one gets here when the operator's memory changes
    under it, or the agent is rebound to another graph.
    """
    if isinstance(path, dict) and path.get("outside_memory"):
        return HELD_OUTSIDE_MEMORY
    if not isinstance(path, dict) or not path.get("scope_node"):
        return HELD_SCOPE_UNKNOWN
    if memory is None or not getattr(memory, "active", False):
        return HELD_SCOPE_UNKNOWN
    node_uuid = str(path.get("node_uuid") or "") or memory.node_by_short_id(path.get("scope_node"))
    if not node_uuid or node_uuid not in memory.nodes or memory.is_hub(node_uuid):
        return HELD_PATH_BROKEN
    by_uuid = {fact.uuid: fact for fact in memory.facts}
    fact_uuids = [str(u) for u in path.get("fact_uuids") or [] if str(u)]
    if not fact_uuids and path.get("fact_ids"):
        index = scope_index(memory)
        resolved = [index.by_fact_id.get(str(f)) for f in path.get("fact_ids") or []]
        if any(fact is None for fact in resolved):
            return HELD_PATH_BROKEN
        fact_uuids = [fact.uuid for fact in resolved]
    table = edge_semantics()
    here = ""
    for i, fact_uuid in enumerate(fact_uuids):
        fact = by_uuid.get(fact_uuid)
        if fact is None:
            return HELD_PATH_BROKEN
        mode = traversal_for(fact.name, table)
        if mode == TRAVERSE_CONTEXT:
            return HELD_PATH_BROKEN
        if i == 0:
            here = fact.source
        if mode == TRAVERSE_FORWARD and fact.source == here:
            here = fact.target
        elif mode == TRAVERSE_BOTH and here in (fact.source, fact.target):
            here = fact.target if fact.source == here else fact.source
        else:
            return HELD_PATH_BROKEN
    if fact_uuids and here != node_uuid:
        return HELD_PATH_BROKEN
    return HELD_IN_SCOPE


def held_scope_block(statuses: dict[str, dict[str, str]]) -> str:
    """What the book wake reads about its holdings' memory scope. Per wake."""
    # A position opened outside memory on purpose is the agent's to manage as
    # it sees fit; it is not a holding whose memory went away.
    outside = {
        k: v for k, v in statuses.items() if v.get("status") not in (HELD_IN_SCOPE, HELD_OUTSIDE_MEMORY)
    }
    if not outside:
        return ""
    lines = [
        "Memory scope of what you hold — these positions no longer sit on (or "
        "were opened before) your operator's memory scope. Add nothing to them: "
        "no revision that clears their exit levels or raises their conviction. "
        'For each one whose memory path broke, answer in "held_reviews": hold '
        "it or exit it, and say why. An exit is also an exits row."
    ]
    for key, row in sorted(outside.items()):
        why = "its memory path broke" if row["status"] == HELD_PATH_BROKEN else "opened without a memory path"
        lines.append(f"- {row.get('title') or key} ({key}): {why}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# What the agent reads
# ---------------------------------------------------------------------------


def seed_candidates_block(memory: Any, candidates: list[tuple[str, float]]) -> str:
    """The probe, as entity hints the planner may name as seeds. Per wake."""
    if not candidates:
        return (
            "Memory entities this event's words match: none. A keyword search of "
            "your operator's memory on this event's own words found no entity. "
            "Name a seed only if the pinned memory plainly covers the event."
        )
    lines = [
        "Memory entities this event's words match — a keyword search of your "
        "operator's memory, a hint and not a verdict (name the ones the event "
        "is really about as seed_node_ids):"
    ]
    for uuid, _score in candidates:
        lines.append(f"- {memory.node_label(uuid)}")
    return "\n".join(lines)


def scope_block(memory: Any, scope: MemoryScope) -> str:
    """The scope every later step works inside. Per wake, after every breakpoint."""
    if scope is None or not scope.active:
        return ""
    lines = [
        f"Memory scope for this wake — the entities you named, then what they "
        f"affect, walked forward along your operator's cause→effect links up to "
        f"{scope.max_hops} hop(s). Research and enter ONLY markets about one of "
        f"these entities; your mandate does not widen this list. Every entry "
        f'cites "memory_path": {{"scope_node": "n-…", "fact_ids": [the path shown]}}. '
        f"Deeper hops are more inference: a hop-2 entry is sized at 75% and a "
        f"hop-3 entry at 50%, and from hop 2 its rationale must cite evidence "
        f"[ev-…] that the intermediate link actually moved. Each entity shows "
        f"which way your operator's links say it moves with this event; state "
        f'"yes_means_for_node" (does the market\'s YES mean the entity goes up '
        f"or down?) and take the side that follows. Cite the [f-…]/[m-…] your "
        f"case rests on, and answer your operator's rules on the entity."
    ]
    index = scope_index(memory)
    for node in scope.ordered():
        via = f" via {' → '.join(node.path)}" if node.path else " (seed)"
        direction = _DIRECTION_WORDS[node_sign(memory, node)]
        lines.append(f"- hop {node.hop}: [{node.short_id}] {node.name}{via} — {direction}")
        for rule_id in scope.rules.get(node.uuid) or []:
            fact = index.by_fact_id.get(rule_id)
            if fact is not None:
                lines.append(f"    rule [{rule_id}] {fact.name}: {neutralize_markup(fact.text)}")
    return "\n".join(lines)


_DIRECTION_WORDS = {
    1: "memory: moves WITH the event",
    -1: "memory: moves AGAINST the event",
    0: "memory: direction not stated",
}
