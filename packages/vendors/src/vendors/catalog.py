"""Every vendor tool by name: which vendor serves it and the function that runs it.

Unified MCP's registry wraps these same functions for agents (adding prose,
capability and ``server_only``); the control plane calls them directly. One
function per name in both processes is what makes an MCP fallback a pure
transport switch — the envelope is identical either way.
``tests/contract/test_tool_catalog.py`` asserts the registry and this table
name the same functions.
"""
from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from vendors.envelope import err
from vendors.exa import websearch
from vendors.opennews import (
    get_company_info,
    get_company_report_text,
    get_crypto_holding_changes,
    get_crypto_holdings,
    get_news_by_signal,
    list_news_types,
    search_companies,
    search_news_advanced,
)
from vendors.opentwitter import (
    get_twitter_tweet_by_id,
    get_twitter_user,
    twitter_websearch,
)
from vendors.predexon.cp_tools import (
    cp_cohort_stats,
    cp_market_charts,
    cp_market_context,
    cp_market_detail,
    cp_markets_keyset,
    cp_similar_wallets,
    cp_smart_money_feed,
    cp_wallet_cluster,
    cp_wallet_detail,
    cp_wallet_leaderboard,
    cp_wallet_positions,
    cp_wallets_filter,
)
from vendors.predexon.tools import (
    get_event_bundle,
    get_smart_money_context,
    get_wallet_overview,
    scan_smart_activity,
)
from vendors.polymarket.tools import (
    find_markets,
    get_market_snapshot,
    get_market_snapshots,
)

logger = logging.getLogger(__name__)

#: Vendor ids. Credentials, breakers, telemetry and the control plane's MCP
#: fallback switch are all keyed by these.
PREDEXON = "predexon"
SIX551 = "six551"  # OpenNews, OpenTwitter, companies and holdings: one token
EXA = "exa"
PROVIDERS: tuple[str, ...] = (PREDEXON, SIX551, EXA)


@dataclass(frozen=True)
class VendorTool:
    name: str
    provider: str
    fn: Callable[..., Awaitable[dict[str, Any]]]


def _tools(provider: str, *fns: Callable[..., Awaitable[dict[str, Any]]]) -> list[VendorTool]:
    return [VendorTool(fn.__name__, provider, fn) for fn in fns]


VENDOR_TOOLS: dict[str, VendorTool] = {
    tool.name: tool
    for tool in (
        *_tools(
            PREDEXON,
            find_markets,
            get_market_snapshot,
            get_market_snapshots,
            get_smart_money_context,
            scan_smart_activity,
            get_event_bundle,
            get_wallet_overview,
            cp_market_detail,
            cp_markets_keyset,
            cp_market_charts,
            cp_market_context,
            cp_smart_money_feed,
            cp_wallet_leaderboard,
            cp_wallets_filter,
            cp_cohort_stats,
            cp_wallet_detail,
            cp_similar_wallets,
            cp_wallet_positions,
            cp_wallet_cluster,
        ),
        *_tools(
            SIX551,
            list_news_types,
            search_news_advanced,
            get_news_by_signal,
            search_companies,
            get_company_info,
            get_company_report_text,
            get_crypto_holdings,
            get_crypto_holding_changes,
            get_twitter_user,
            get_twitter_tweet_by_id,
            twitter_websearch,
        ),
        *_tools(EXA, websearch),
    )
}


def provider_for(name: str) -> str | None:
    tool = VENDOR_TOOLS.get(str(name or "").strip())
    return tool.provider if tool else None


async def call_vendor_tool(name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    """Run one vendor tool in this process, with the registry's error envelopes.

    Unified MCP's ``call_unified_tool`` runs the same code after its agent
    allowlist check, so both dispatchers return identical codes. An unknown
    name, invalid arguments or an exception each come back as a failed envelope,
    never as a raise, and never carry Python exception text.
    """
    import inspect

    from contracts.tool_params import validate_arguments
    from vendors.transport import ProviderError, classify_exception

    tool_name = str(name or "").strip()
    tool = VENDOR_TOOLS.get(tool_name)
    if tool is None:
        return err(tool_name or "unknown", f"unknown vendor tool: {tool_name[:60]!r}")
    args, problem = validate_arguments(tool.name, arguments if isinstance(arguments, dict) else {})
    if problem:
        return err(tool.name, problem, code="invalid_input")
    try:
        inspect.signature(tool.fn).bind(**args)
    except TypeError:
        return err(tool.name, f"invalid arguments for {tool.name}", code="invalid_input")
    try:
        return await tool.fn(**args)
    except Exception as exc:  # noqa: BLE001
        logger.warning("vendor tool %s failed: %s", tool.name, exc)
        code = classify_exception(exc)
        # ProviderError text is written to be shown to a model; anything else is not.
        message = str(exc) if isinstance(exc, ProviderError) else f"{tool.name} failed ({code})"
        return err(tool.name, message, exc=exc, code=code)
