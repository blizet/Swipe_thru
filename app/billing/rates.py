"""Versioned CP rate card. Amounts are literals; millicp is the ledger unit.

1 CP = 1_000 millicp. Customer-facing displays round millicp to two decimals
of CP. Charges round only at finalization.
"""
from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP
from typing import Any

RATE_CARD_VERSION = "v5"

MILLICP_PER_CP = 1_000
USD_PER_CP = Decimal("0.005")

# Starting credit is granted once. Monthly allowances are tracked separately.
ONBOARDING_CP = 20_000
ACCESS_GRANT_CP = 1_000  # Legacy grant; new approvals do not issue it.
MONTHLY_ALLOWANCE_CP = 4_000
TOPUP_CP = 1_000
AGENT_FLOOR_CP = 10
# Resume is user-initiated and needs strictly more than 100 CP in the wallet.
RESUME_MIN_CP = 100

ONBOARDING_MILLICP = ONBOARDING_CP * MILLICP_PER_CP
ACCESS_GRANT_MILLICP = ACCESS_GRANT_CP * MILLICP_PER_CP
MONTHLY_ALLOWANCE_MILLICP = MONTHLY_ALLOWANCE_CP * MILLICP_PER_CP
TOPUP_MILLICP = 1_000_000
AGENT_FLOOR_MILLICP = 10_000
# Strictly greater than RESUME_MIN_CP: an even 100 does not resume.
RESUME_MIN_MILLICP = RESUME_MIN_CP * MILLICP_PER_CP

# Pause now triggers only at zero or negative balance, not at the 10 CP floor.
PAUSE_BALANCE_MILLICP_MAX = 0

# PAYG floor is the historical $5 pack (1,000 CP). $1 = 200 CP at USD_PER_CP.
MIN_TOPUP_AMOUNT_CENTS = 500
MAX_TOPUP_AMOUNT_CENTS = 100_000
TOPUP_AMOUNT_CENTS = MIN_TOPUP_AMOUNT_CENTS
CP_PER_USD = 200
MILLICP_PER_TOPUP_CENT = 2_000
TOPUP_CURRENCY = "usd"

SANDBOX_BASE_MEMORY_MB = 2048
# Blaxel's published active-runtime prices.  Sandboxes/functions do not bill
# while idle, so all compute helpers below receive active wall time only.
BLAXEL_SANDBOX_USD_PER_GIB_SECOND = Decimal("0.0000115")
BLAXEL_MCP_FUNCTION_USD_PER_GIB_SECOND = Decimal("0.000007")
WAKE_MILLICP = 0
# NewsLiquid dispatches a distinct agent wake for each accepted event.
INCOMING_EVENT_MILLICP = 500

INPUT_TOKENS_PER_CP = 7_000
OUTPUT_TOKENS_PER_CP = 1_000
CACHED_INPUT_TOKENS_PER_CP = 70_000

VOICE_MILLICP_PER_MINUTE = 2_000

UNPRICED_METER_KEYS = frozenset({"opennews", "newsliquid", "opentwitter"})

WEB_SEARCH_TOOLS = frozenset({"websearch", "web-research"})

# Provider rate cards are the raw public/list or contract-amortized cost.  A
# missing price is intentionally represented as ``unpriced`` rather than a
# guessed customer debit.
EXA_SEARCH_USD_PER_QUERY = Decimal("0.007")
EXA_HIGHLIGHT_USD_PER_PAGE = Decimal("0.001")
PREDX_DEV_INCLUDED_REQUEST_USD = Decimal("0.000049")  # $49 / 1,000,000 calls

# Market-data tools every agent leans on. They cost the customer nothing: no
# provider line, no MCP compute, no row in a wake's tool breakdown.
UNBILLED_TOOLS = frozenset({"find_markets", "get_market_snapshot", "get_event_bundle"})
PREDEXON_GATED_REQUESTS = {
    "get_smart_money_context": 2,
    "scan_smart_activity": 1,
    "get_wallet_overview": 2,
}
UNPRICED_PROVIDER_TOOLS = frozenset({"opennews", "newsliquid", "opentwitter"})


def millicp_to_cp(millicp: int) -> float:
    return round(int(millicp) / MILLICP_PER_CP, 2)


def is_valid_topup_cents(
    amount_cents: object, *, currency: str = TOPUP_CURRENCY
) -> bool:
    """True for a whole-dollar USD total in [MIN, MAX]."""
    if str(currency or "").strip().lower() != TOPUP_CURRENCY:
        return False
    if isinstance(amount_cents, bool):
        return False
    if isinstance(amount_cents, int):
        cents = amount_cents
    elif isinstance(amount_cents, float) and amount_cents.is_integer():
        cents = int(amount_cents)
    else:
        return False
    return (
        cents % 100 == 0
        and MIN_TOPUP_AMOUNT_CENTS <= cents <= MAX_TOPUP_AMOUNT_CENTS
    )


def _topup_amount_error() -> ValueError:
    return ValueError(
        "amount must be a whole-dollar USD total from "
        f"${MIN_TOPUP_AMOUNT_CENTS // 100} to ${MAX_TOPUP_AMOUNT_CENTS // 100}"
    )


def millicp_for_topup_cents(amount_cents: int) -> int:
    """Ledger credit for a PAYG top-up. $5 → 1_000_000 millicp, $8 → 1_600_000."""
    if not is_valid_topup_cents(amount_cents):
        raise _topup_amount_error()
    return int(amount_cents) * MILLICP_PER_TOPUP_CENT


def topup_cents_from_usd(amount_usd: object) -> int:
    """Convert a whole-dollar USD amount into validated Stripe cents."""
    if isinstance(amount_usd, bool):
        raise _topup_amount_error()
    if isinstance(amount_usd, int):
        cents = amount_usd * 100
    elif isinstance(amount_usd, float) and amount_usd.is_integer():
        cents = int(amount_usd) * 100
    else:
        raise _topup_amount_error()
    if not is_valid_topup_cents(cents):
        raise _topup_amount_error()
    return cents


def _cp_from_usd(usd: Decimal) -> Decimal:
    return usd / USD_PER_CP if usd > 0 else Decimal("0")


def _round_units(value: Decimal, scale: int) -> int:
    return int(value.scaleb(scale).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def price_from_usd(usd: Decimal | float | str) -> dict[str, Any]:
    """Return raw price precision plus the current ledger debit precision."""
    raw_usd = Decimal(str(usd))
    raw_cp = _cp_from_usd(raw_usd)
    return {
        "raw_usd": float(raw_usd),
        "raw_cp": float(raw_cp),
        "microcp": _round_units(raw_cp, 6),
        "millicp": _round_units(raw_cp, 3),
    }


#: The published base tier the pool slot price is struck against: a
#: 2 GB node holding 6 concurrent wakes. Written out here rather than read
#: from fleet config on purpose -- see ``usd_per_pool_slot_second``.
_POOL_SLOT_BASE_TIER_MEMORY_MB = 2048
_POOL_SLOT_BASE_TIER_THREADS = 6


def usd_per_pool_slot_second() -> Decimal:
    """Cost of ONE thread-second on the shared pool.

    A node's cost is memory x time whether one slot is busy or all of them, so
    the honest unit price is the node's second divided by the threads it holds.
    That ratio is the pooling dividend: a per-user VM bills the whole node to
    one customer even at 1/6 utilisation, and this bills a sixth of it.

    Struck against the published base tier above, deliberately NOT against
    ``SANDBOX_POOL_SLOTS_PER_SANDBOX``. Pool density is an ops decision still
    being measured; wiring the customer's price to it would reprice every
    account the day someone tunes it, and would make denser packing a discount
    rather than margin. It is a literal for the same reason the divisor is
    not the live pool config: a published price must not move because a fleet
    env var did.
    """
    return _tier_usd_per_second(_POOL_SLOT_BASE_TIER_MEMORY_MB) / Decimal(
        _POOL_SLOT_BASE_TIER_THREADS
    )


def price_for_pool_slot_seconds(seconds: float) -> dict[str, Any]:
    """Full price breakdown for one slot held for ``seconds``."""
    if seconds <= 0:
        return price_from_usd(Decimal("0"))
    return price_from_usd(Decimal(str(seconds)) * usd_per_pool_slot_second())


def millicp_for_pool_slot_seconds(seconds: float) -> int:
    return int(price_for_pool_slot_seconds(seconds)["millicp"])


def price_for_mcp_memory_seconds(seconds: float, memory_mb: int) -> dict[str, Any]:
    if seconds <= 0 or int(memory_mb or 0) <= 0:
        return price_from_usd(Decimal("0"))
    return price_from_usd(
        Decimal(str(seconds))
        * Decimal(int(memory_mb))
        / Decimal(1024)
        * BLAXEL_MCP_FUNCTION_USD_PER_GIB_SECOND
    )


def _tier_usd_per_second(memory_mb: int) -> Decimal:
    """Blaxel's raw cost for one active second at a tier. Linear in memory."""
    return Decimal(int(memory_mb)) / Decimal(1024) * BLAXEL_SANDBOX_USD_PER_GIB_SECOND


def millicp_for_tokens(
    *,
    input_tokens: int = 0,
    output_tokens: int = 0,
    cache_read_tokens: int = 0,
) -> int:
    """Round once at finalization: cached input replaces normal input cost."""
    total = 0.0
    # Providers report cache reads as a subset of prompt/input tokens.  Charge
    # the remainder at the normal rate and the read portion at the cache rate;
    # adding both to all input tokens charges the same token twice.
    bounded_cache_reads = min(max(0, cache_read_tokens), max(0, input_tokens))
    uncached_input_tokens = max(0, input_tokens) - bounded_cache_reads
    if uncached_input_tokens:
        total += uncached_input_tokens * MILLICP_PER_CP / INPUT_TOKENS_PER_CP
    if output_tokens > 0:
        total += output_tokens * MILLICP_PER_CP / OUTPUT_TOKENS_PER_CP
    if bounded_cache_reads:
        total += bounded_cache_reads * MILLICP_PER_CP / CACHED_INPUT_TOKENS_PER_CP
    return int(round(total))


def millicp_for_voice_seconds(seconds: float) -> int:
    if seconds <= 0:
        return 0
    return int(round(float(seconds) / 60.0 * VOICE_MILLICP_PER_MINUTE))


def estimated_active_seconds_remaining(available_millicp: int) -> int:
    """Remaining active seconds at the pool slot rate. Not a promise.

    Every account is pooled and pays per thread-second, so there is one rate.
    This used to branch over a per-node memory tier and a thread ladder, both
    of which billed a whole VM to one customer -- a shape no account has had
    since the per-user fleet was retired.
    """
    if available_millicp <= 0:
        return 0
    per_second_cp = float(price_for_pool_slot_seconds(1.0)["raw_cp"])
    if per_second_cp <= 0:
        return 0
    return int((available_millicp / MILLICP_PER_CP) / per_second_cp)


def can_spend(available_millicp: int) -> bool:
    """New paid work requires the 10 CP floor, not merely a positive balance.

    The floor is headroom, not a display threshold: work already dispatched
    settles *after* it runs, so the balance has to stop somewhere above zero
    for that tail to land without going underwater. Gating new work at zero —
    what this predicate replaces — let a single charge jump from 60 CP to 5 CP
    and left nothing to absorb the next one.
    """
    return int(available_millicp) >= AGENT_FLOOR_MILLICP


def warning_level(available_millicp: int) -> str:
    """One low-balance warning, raised once the balance reaches the floor."""
    if available_millicp <= AGENT_FLOOR_MILLICP:
        return "floor"
    return "none"


USAGE_SERVICES = ("tokens", "tools", "events", "sandbox", "other")


def service_for_meter(meter_key: str, category: str = "") -> str:
    """Which spend bucket a ledger row belongs to. Exhaustive by construction.

    Mirrored in SQL by ``cp_usage_by_service``; the two must agree. Every debit
    row lands in exactly one bucket — including ``other`` — so the buckets sum
    to total CP used. That is the point: the billing donut used to omit token
    rows entirely and read 49.56 CP beside a 589.98 CP total.
    """
    key = str(meter_key or "").strip()
    cat = str(category or "").strip()
    if key == "tokens" or cat == "llm_reasoning":
        return "tokens"
    if key in {"incoming_event", "trigger_event"}:
        return "events"
    if key == "wake" or cat == "agent_sandbox_compute" or key == "sandbox_active_compute":
        return "sandbox"
    if (
        cat in {"mcp_active_compute", "tool_provider"}
        or key == "mcp_active_compute"
        or key.startswith("tool_provider:")
    ):
        return "tools"
    return "other"


def is_unbilled_tool(name: str) -> bool:
    return str(name or "").strip().lower() in UNBILLED_TOOLS


def is_web_search_tool(name: str) -> bool:
    raw = str(name or "").strip().lower()
    return raw in WEB_SEARCH_TOOLS or "websearch" in raw.replace("_", "")


def _exa_query_count(arguments: dict[str, Any]) -> int:
    queries = arguments.get("queries")
    if isinstance(queries, str):
        return 1 if queries.strip() else 0
    if isinstance(queries, list):
        return min(5, sum(1 for query in queries if str(query or "").strip()))
    return 1


def _positive_int(value: Any, default: int, maximum: int) -> int:
    try:
        return min(maximum, max(1, int(value)))
    except (TypeError, ValueError):
        return default


def tool_provider_price(tool_name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    """Price an upstream tool invocation, never inventing an unknown price."""
    raw = str(tool_name or "").strip().lower()
    args = arguments or {}
    if raw in PREDEXON_GATED_REQUESTS:
        requests = PREDEXON_GATED_REQUESTS[raw]
        return {
            "provider": "predexon",
            "pricing_status": "priced",
            "price_source": "predexon_dev_included_request_amortized",
            "billable_units": requests,
            "unit_type": "upstream_requests",
            **price_from_usd(PREDX_DEV_INCLUDED_REQUEST_USD * requests),
        }
    if is_web_search_tool(raw):
        queries = _exa_query_count(args)
        limit = _positive_int(args.get("limit"), default=5, maximum=20)
        # Exa auto search includes up to 10 results; requested highlighted pages
        # are charged separately, and result slots past ten are also billable.
        per_query = (
            EXA_SEARCH_USD_PER_QUERY
            + EXA_HIGHLIGHT_USD_PER_PAGE * limit
            + EXA_HIGHLIGHT_USD_PER_PAGE * max(0, limit - 10)
        )
        return {
            "provider": "exa",
            "pricing_status": "priced",
            "price_source": "exa_search_and_contents_list_price",
            "billable_units": queries,
            "unit_type": "queries",
            "requested_results_per_query": limit,
            **price_from_usd(per_query * queries),
        }
    if raw in UNPRICED_PROVIDER_TOOLS or any(key in raw for key in UNPRICED_PROVIDER_TOOLS):
        return {
            "provider": "6551",
            "pricing_status": "unpriced",
            "price_source": "contract_rate_required",
            "billable_units": 1,
            "unit_type": "calls",
            **price_from_usd(Decimal("0")),
        }
    return {
        "provider": "internal_or_unknown",
        "pricing_status": "not_applicable",
        "price_source": "none",
        "billable_units": 0,
        "unit_type": "calls",
        **price_from_usd(Decimal("0")),
    }


def units_payload(**fields: Any) -> dict[str, Any]:
    return {key: value for key, value in fields.items() if value not in (None, "", [], {})}
