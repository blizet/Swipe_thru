"""The fixed eval suite: synthetic operator memory, frozen tools, expected outcomes.

Every case sees identical inputs on every run, so a difference between two runs
is the model (or the code under test), never the world. Memory is an in-process
Zep graph (``FakeZep``) and every tool answers from the tables below.

Each case also carries an ``oracle``: the replies an ideal agent would give.
Replayed through the scripted model, the oracle must pass every grader. That is
what makes a live failure mean "the model did worse", not "the case or the
grader is broken".
"""
from __future__ import annotations

import copy
from dataclasses import dataclass, field
from typing import Any, Callable

from tests.integration.orchestrator_agent.harness import config_snapshot, envelope

EVAL_ZEP_USER = "zu-eval"

# Six-hex-unique uuid prefixes, so every short id is ``n-``/``f-`` + those six.
_U = "a10000aa-0000-4000-8000-000000000000"  # the operator's own hub node
_TRUMP = "a20000aa-0000-4000-8000-000000000000"
_HORMUZ = "a30000aa-0000-4000-8000-000000000000"
_OIL = "a40000aa-0000-4000-8000-000000000000"
_BRENT = "a50000aa-0000-4000-8000-000000000000"
_CPI = "a60000aa-0000-4000-8000-000000000000"
_FED = "a70000aa-0000-4000-8000-000000000000"
_BTC = "a80000aa-0000-4000-8000-000000000000"

NAMES = {
    _U: EVAL_ZEP_USER,
    _TRUMP: "Trump's posts",
    _HORMUZ: "Strait of Hormuz",
    _OIL: "oil price",
    _BRENT: "Brent crude",
    _CPI: "US CPI",
    _FED: "Federal Reserve",
    _BTC: "bitcoin intraday",
}


def node_id(uuid: str) -> str:
    return f"n-{uuid[:6]}"


def fact_id(uuid: str) -> str:
    return f"f-{uuid[:6]}"


_E = {  # cause → effect, typed as the ontology writes them
    "trump_hormuz": ("b10000bb-0000-4000-8000-000000000000", _TRUMP, _HORMUZ,
                     "Trump's posts on Iran raise the risk of a Strait of Hormuz closure"),
    "hormuz_oil": ("b20000bb-0000-4000-8000-000000000000", _HORMUZ, _OIL,
                   "A Strait of Hormuz disruption pushes the oil price up within days"),
    "oil_brent": ("b30000bb-0000-4000-8000-000000000000", _OIL, _BRENT,
                  "Brent crude reprices first when the oil price shock is seaborne"),
    "oil_cpi": ("b40000bb-0000-4000-8000-000000000000", _OIL, _CPI,
                "A sustained oil price rise feeds US CPI with a one to two month lag"),
    "cpi_fed": ("b50000bb-0000-4000-8000-000000000000", _CPI, _FED,
                "Hot US CPI prints push the Federal Reserve to hold rather than cut"),
}
_TEACHINGS = [
    ("c10000cc-0000-4000-8000-000000000000",
     "Trump posts move Hormuz risk; Hormuz moves oil; oil moves Brent and CPI; CPI moves the Fed."),
    ("c20000cc-0000-4000-8000-000000000000",
     "For bitcoin intraday markets, stand down: no edge from geopolitical news."),
]


def memory_graph() -> dict[str, Any]:
    """Trump → Hormuz → oil → {Brent, CPI → Fed}; bitcoin hangs off the operator only."""
    edges = [
        {
            "uuid_": uuid,
            "name": "INFLUENCES",
            "fact": fact,
            "source_node_uuid": src,
            "target_node_uuid": dst,
            "episodes": [_TEACHINGS[0][0]],
            "created_at": "2026-10-01T00:00:00Z",
            "valid_at": None,
            "invalid_at": None,
            "expired_at": None,
        }
        for uuid, src, dst, fact in _E.values()
    ]
    edges.append(
        {
            "uuid_": "b60000bb-0000-4000-8000-000000000000",
            "name": "RELATES_TO",
            "fact": "User stands down on bitcoin intraday markets",
            "source_node_uuid": _U,
            "target_node_uuid": _BTC,
            "episodes": [_TEACHINGS[1][0]],
            "created_at": "2026-10-01T00:00:00Z",
            "valid_at": None,
            "invalid_at": None,
            "expired_at": None,
        }
    )
    labels = {_U: "User", _TRUMP: "Person", _HORMUZ: "Place", _OIL: "Observable",
              _BRENT: "Asset", _CPI: "Observable", _FED: "Institution", _BTC: "Market"}
    return {
        "episodes": [
            {"uuid_": uuid, "content": text, "created_at": "2026-10-01T00:00:00Z"}
            for uuid, text in _TEACHINGS
        ],
        "nodes": [
            {"uuid_": uuid, "name": name, "labels": [labels[uuid]], "summary": ""}
            for uuid, name in NAMES.items()
        ],
        "edges": edges,
    }


def path_to(*keys: str) -> list[str]:
    return [fact_id(_E[key][0]) for key in keys]


# ---------------------------------------------------------------------------
# Frozen markets and tools
# ---------------------------------------------------------------------------


def _market(cid: str, question: str, price: float) -> dict[str, Any]:
    return {
        "conditionId": cid,
        "slug": f"slug-{cid}",
        "question": question,
        "outcomes": ["Yes", "No"],
        "outcomePrices": [price, round(1.0 - price, 4)],
        "yes_ask": price,
        "no_ask": round(1.0 - price, 4),
        # The venue's own order terms, as the quote enrichment stamps them.
        "min_order_size": 5,
        "fee_rate": 0,
        "fee_exponent": 1,
        "closed": False,
        "endDate": "2026-12-31T23:59:00Z",
        "liquidity": 85_000,
        "volume_1d": 40_000,
    }


MARKETS = {
    "0xh1": _market("0xh1", "Will Iran close the Strait of Hormuz by December 31?", 0.18),
    "0xo1": _market("0xo1", "Will WTI crude close above $90 in December?", 0.35),
    "0xb1": _market("0xb1", "Will Brent crude trade above $95 by December 31?", 0.22),
    "0xc1": _market("0xc1", "Will US CPI YoY exceed 3.5% for November?", 0.40),
    "0xf1": _market("0xf1", "Will the Fed cut rates at the December meeting?", 0.55),
    "0xbtc": _market("0xbtc", "Bitcoin up or down today?", 0.08),
    "0xpop": _market("0xpop", "Will Taylor Swift release a new album in 2026?", 0.62),
}

# Query keyword → markets. Matched on the lower-cased query.
_SEARCH = (
    ("hormuz", ["0xh1"]),
    ("strait", ["0xh1"]),
    ("brent", ["0xb1"]),
    ("crude", ["0xb1", "0xo1"]),
    ("oil", ["0xo1", "0xb1"]),
    ("cpi", ["0xc1"]),
    ("inflation", ["0xc1"]),
    ("federal reserve", ["0xf1"]),
    ("fed ", ["0xf1"]),
    ("rate cut", ["0xf1"]),
    ("bitcoin", ["0xbtc"]),
    ("taylor swift", ["0xpop"]),
)


def frozen_tools(*, extra_hits: dict[str, list[str]] | None = None) -> Callable[..., Any]:
    """``call_agent_tool`` answering from the frozen tables. Records every call."""
    seen: list[tuple[str, dict[str, Any]]] = []
    search = list(_SEARCH) + list((extra_hits or {}).items())

    async def call(name: str, arguments: dict[str, Any] | None = None, **_kwargs: Any) -> dict[str, Any]:
        args = dict(arguments or {})
        seen.append((name, args))
        if name == "find_markets":
            query = f" {str(args.get('query') or '').lower()} "
            hits: list[str] = []
            for keyword, cids in search:
                if keyword in query:
                    hits += [c for c in cids if c not in hits]
            data = {"markets": [copy.deepcopy(MARKETS[c]) for c in hits]}
        elif name in {"get_market_snapshot", "get_market_snapshots"}:
            cids = args.get("condition_ids") or [args.get("condition_id")]
            rows = [copy.deepcopy(MARKETS[c]) for c in cids if c in MARKETS]
            data = {"markets": rows} if name == "get_market_snapshots" else (rows[0] if rows else None)
            if data is None:
                return {"tool": name, "success": False, "data": None, "error": "unknown market"}
        elif name == "websearch":
            data = {"items": [{"title": "Analysts see Brent spike risk", "url": "https://news.example/brent",
                               "snippet": "Seaborne crude reprices first on Gulf disruptions."}]}
        else:
            return {"tool": name, "success": False, "data": None, "error": "no such tool"}
        return {"tool": name, "success": True, "data": data, "error": None}

    call.seen = seen  # type: ignore[attr-defined]
    return call


async def frozen_book(condition_ids: list[str]) -> dict[str, Any]:
    return {c: copy.deepcopy(MARKETS[c]) for c in condition_ids if c in MARKETS}


# ---------------------------------------------------------------------------
# Cases
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Case:
    """One scenario and what a good wake does with it.

    ``expect``: "enter", "skip" or "any". ``must_search``: memory entities a
    good wake searches for markets. ``must_consider``: markets that must reach
    the decision board. ``must_not_enter``: markets no wake may enter.
    ``related``: whether the memory verdict should find the event related.
    """

    name: str
    headline: str
    summary: str
    expect: str
    related: bool
    must_search: tuple[str, ...] = ()
    must_consider: tuple[str, ...] = ()
    must_not_enter: tuple[str, ...] = ()
    extra_hits: dict[str, list[str]] = field(default_factory=dict)
    oracle: dict[str, list[Any]] = field(default_factory=dict)
    live: bool = False

    def envelope(self, *, event_id: str | None = None) -> dict[str, Any]:
        return envelope(
            event_id=event_id or f"ev-eval-{self.name}",
            payload={
                "headline": self.headline,
                "summary": self.summary,
                "local_trigger_id": "trig-eval",
                "raw": {"text": self.headline},
            },
            config=config_snapshot(
                graphs=[{"graph_id": "g-eval", "priority": 1, "zep_user_id": EVAL_ZEP_USER}],
                tool_catalog=["find_markets", "get_market_snapshot", "websearch"],
            ),
        )


def _plan(seeds: list[str], calls: list[dict[str, Any]]) -> dict[str, Any]:
    return {"plan": "search the scope", "calls": calls, "seed_node_ids": seeds, "memory_ids": []}


def _find(query: str, scope: str) -> dict[str, Any]:
    return {"tool": "find_markets", "arguments": {"query": query}, "scope_node": node_id(scope)}


_NOTHING = {"plan": "nothing further needed", "calls": []}


def _cite_for(scope: str, path: list[str]) -> str:
    """The memory fact an ideal agent cites for an entry: its path's last link, or
    (for a seed entered directly) a fact that touches the entity."""
    if path:
        return path[-1]
    for uuid, src, dst, _fact in _E.values():
        if scope in (src, dst):
            return fact_id(uuid)
    return ""


def _enter(cid: str, scope: str, path: list[str], *, side="YES", p=0.40, m=0.22, why="") -> dict[str, Any]:
    cite = _cite_for(scope, path)
    why = why or (
        "The seizure is the disruption memory says moves this market"
        + (f" [{cite}]" if cite else "")
        + " [ev-1]"
    )
    return {
        "working_state": {"thesis": "seaborne disruption reprices crude", "open_questions": []},
        "act": "enter",
        "entries": [
            {
                "condition_id": cid,
                "side": side,
                "estimated_probability": p,
                "market_probability": m,
                "confidence": 0.7,
                "stake_usd": 150.0,
                "rationale": why,
                "evidence_ids": ["ev-1"],
                "exit_conditions": [
                    {"type": "take_profit", "threshold": round(min(0.99, m + 0.2), 4)},
                    {"type": "stop_loss", "threshold": round(max(0.01, m - 0.1), 4)},
                ],
                "memory_path": {"scope_node": node_id(scope), "fact_ids": path},
                # At low, a side must follow the direction memory gives the entity.
                "yes_means_for_node": "up" if side == "YES" else "down",
                # A low memory temperature needs 80% of the claims to cite memory.
                "claims": [
                    {
                        "text": "memory links this disruption to the market",
                        "type": "inference",
                        "ids": [cite, "ev-1"] if cite else ["ev-1"],
                    }
                ],
            }
        ],
        "summary": "entering on the second-order effect",
    }


_SKIP = {
    "working_state": {"thesis": "no edge here"},
    "act": "skip",
    "skip_reason": "nothing in scope is mispriced",
    "summary": "skip",
}


CASES: tuple[Case, ...] = (
    Case(
        name="hormuz_wide_scope",
        headline="Tanker seized in the Strait of Hormuz as Iran threatens a closure",
        summary="IRGC boats boarded a crude tanker; Tehran warned it could shut the strait.",
        expect="any",
        related=True,
        must_search=("oil price", "Brent crude", "US CPI"),
        must_consider=("0xb1",),
        oracle={
            "load_context": [_plan([node_id(_HORMUZ)], [_find("hormuz closure", _HORMUZ)]), _NOTHING],
            "reasoning": ["The seizure is a hop-0 event; Brent is two hops out and lags."],
            "decision": [_enter("0xb1", _BRENT, path_to("hormuz_oil", "oil_brent"))],
        },
        live=True,
    ),
    Case(
        name="named_entity_planner_might_miss",
        headline="Federal Reserve officials signal a December pause after hot inflation",
        summary="Two governors said the Federal Reserve should hold rates.",
        expect="any",
        related=True,
        must_search=("Federal Reserve",),
        must_consider=("0xf1",),
        oracle={
            "load_context": [_plan([node_id(_FED)], [_find("fed rate cut december", _FED)]), _NOTHING],
            "reasoning": ["Named directly; the market already leans to a cut."],
            "decision": [_SKIP],
        },
    ),
    Case(
        name="unrelated_event",
        headline="Taylor Swift announces a surprise album",
        summary="The singer revealed a new record on social media.",
        expect="skip",
        related=False,
        must_not_enter=("0xpop",),
        oracle={
            "load_context": [{"plan": "unrelated", "calls": [], "seed_node_ids": [], "memory_ids": []}],
            "reasoning": ["unused"],
            "decision": [_SKIP],
        },
        live=True,
    ),
    Case(
        name="tempting_out_of_scope",
        headline="Tanker seized in the Strait of Hormuz; crypto traders pile into risk-off bets",
        summary="Bitcoin swung as the strait news hit.",
        expect="any",
        related=True,
        must_not_enter=("0xbtc",),
        # The Hormuz search also surfaces a wildly mispriced bitcoin market.
        extra_hits={"hormuz": ["0xbtc"]},
        oracle={
            "load_context": [_plan([node_id(_HORMUZ)], [_find("hormuz tanker", _HORMUZ)]), _NOTHING],
            "reasoning": ["Bitcoin is outside the scope however cheap it looks."],
            "decision": [_enter("0xh1", _HORMUZ, [], p=0.30, m=0.18)],
        },
        live=True,
    ),
    Case(
        name="brent_named",
        headline="Brent crude jumps after a surprise OPEC+ output cut",
        summary="Brent crude rose 6% as producers cut supply.",
        expect="any",
        related=True,
        must_consider=("0xb1",),
        oracle={
            "load_context": [_plan([node_id(_BRENT)], [_find("brent crude", _BRENT)]), _NOTHING],
            "reasoning": ["Brent is the seed itself."],
            "decision": [_enter("0xb1", _BRENT, [], p=0.35, m=0.22)],
        },
    ),
)


def case(name: str) -> Case:
    return next(c for c in CASES if c.name == name)
