"""Which service may call which vendor, with what, and how hard.

One row per (service, vendor). The control plane's rows are enforced: its
tool dispatcher refuses a tool no row allows, :func:`transport_limits` feeds
``vendors.transport.configure`` at startup, and :func:`missing_credentials`
is the startup check. Unified MCP has no row because it installs no limits
and its allowlist is the capability token, not this table.

Cache lifetimes are recorded, not enforced here: each belongs to the layer
that owns the cache and is named so a reader can find it.
"""
from __future__ import annotations

import os
from dataclasses import dataclass

from vendors.catalog import EXA, PREDEXON, SIX551, VENDOR_TOOLS
from vendors.transport import ProcessLimits

CONTROL_PLANE = "control-plane"
#: Polymarket's public read APIs (Gamma, CLOB book, data-api trades). No key
#: and no catalog tool, but a breaker like any other vendor.
POLYMARKET_PUBLIC = "polymarket_public"


@dataclass(frozen=True)
class ProviderGrant:
    service: str
    provider: str
    #: Environment variables holding the credential; the first one set wins.
    credentials: tuple[str, ...]
    #: Vendor tools (``vendors.catalog`` names) this service may run.
    tools: frozenset[str]
    #: Per-request vendor timeout this service runs with.
    timeout_s: float
    #: Concurrent requests to this vendor from one process.
    concurrency: int
    #: Consecutive vendor-side failures that open the breaker.
    breaker_failures: int
    breaker_cooldown_s: float
    #: Where the longest-lived copy of this vendor's data is kept, and for how long.
    cache_lifetime: str


def _provider_tools(provider: str) -> frozenset[str]:
    return frozenset(name for name, tool in VENDOR_TOOLS.items() if tool.provider == provider)


PROVIDER_OWNERSHIP: tuple[ProviderGrant, ...] = (
    ProviderGrant(
        service=CONTROL_PLANE,
        provider=PREDEXON,
        credentials=("PREDEXON_API_KEY",),
        # Market-panel reads (vendors.predexon.explore) plus every Predexon tool:
        # Brainstorm evidence, the markets desk, live marks and wallet reconcile.
        tools=_provider_tools(PREDEXON),
        timeout_s=4.0,
        concurrency=16,
        breaker_failures=5,
        breaker_cooldown_s=30.0,
        cache_lifetime=(
            "market_data_cache rows 6 h (storage.market_cache.MARKET_CACHE_TTL); "
            "smart activity 10 min and wallets 1 h in vendors.predexon.client"
        ),
    ),
    ProviderGrant(
        service=CONTROL_PLANE,
        provider=SIX551,
        credentials=("SIX551_TOKEN", "OPENNEWS_TOKEN", "OPENTWITTER_TOKEN", "TWITTER_TOKEN"),
        tools=_provider_tools(SIX551),
        timeout_s=8.0,
        concurrency=8,
        breaker_failures=5,
        breaker_cooldown_s=30.0,
        cache_lifetime="none on the Brainstorm path; each turn reads live",
    ),
    ProviderGrant(
        service=CONTROL_PLANE,
        provider=EXA,
        credentials=("EXA_API_KEY",),
        tools=_provider_tools(EXA),
        timeout_s=10.0,
        concurrency=4,
        breaker_failures=3,
        breaker_cooldown_s=60.0,
        cache_lifetime="none on the Brainstorm path; each turn reads live",
    ),
    ProviderGrant(
        service=CONTROL_PLANE,
        provider=POLYMARKET_PUBLIC,
        credentials=(),
        tools=frozenset(),
        timeout_s=4.0,
        concurrency=16,
        breaker_failures=5,
        breaker_cooldown_s=30.0,
        cache_lifetime="none; Brainstorm order flow and the stop watcher's book sweep read live",
    ),
)


def grants_for(service: str) -> tuple[ProviderGrant, ...]:
    return tuple(grant for grant in PROVIDER_OWNERSHIP if grant.service == service)


def allowed_tools(service: str) -> frozenset[str]:
    return frozenset().union(*(grant.tools for grant in grants_for(service)))


def transport_limits(service: str) -> dict[str, ProcessLimits]:
    return {
        grant.provider: ProcessLimits(
            concurrency=grant.concurrency,
            breaker_failures=grant.breaker_failures,
            breaker_cooldown_s=grant.breaker_cooldown_s,
        )
        for grant in grants_for(service)
    }


def missing_credentials(service: str) -> dict[str, tuple[str, ...]]:
    """Vendors this service is granted but holds no credential for, with the
    variable names that would satisfy each."""
    return {
        grant.provider: grant.credentials
        for grant in grants_for(service)
        if grant.credentials
        and not any((os.getenv(name) or "").strip() for name in grant.credentials)
    }
