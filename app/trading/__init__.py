"""Live Polymarket execution.

Paper paths never import this package. Two processes share it and do
different halves of the job: the sandbox turns a decision into an order
intent and posts it to the control plane, and the control plane checks the
owner's shared wallet, signs with the Privy-custodied key and talks to the
CLOB -- only ever through ``TradingService``. No agent key is decrypted
anywhere, and no sandbox reaches the venue.
"""
from __future__ import annotations

from trading.config import (
    ConfigError,
    assert_live_armed,
    live_trading_armed,
    trading_kill_switch,
)

__all__ = [
    "ConfigError",
    "assert_live_armed",
    "live_trading_armed",
    "trading_kill_switch",
]
