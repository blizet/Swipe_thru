"""Wire-safe execution exceptions. No Privy, CLOB, or TradingService imports.

Sandbox RemoteExecutor and control-plane LocalExecutor raise the same types so
a refusal keeps its meaning across the HTTP hop.
"""
from __future__ import annotations

from trading.config import ConfigError
from trading.domain.models import (
    KillSwitchActiveError,
    MarketNotTradableError,
    OrderExpiredError,
    TokenUnresolvedError,
)
from trading.pricing import PriceOutOfRangeError, SlippageExceededError


class TradingBlocked(Exception):
    """A live order was refused by a hard gate (pause, cap, arming, credential)."""


class OperationBlocked(TradingBlocked):
    """A hard gate refused ONE operation: its id, its stake, its market, its book.

    The refusal says nothing about the intent's other operations, so they still
    run: an entry over its cap must not strand the exit behind it. On the wire it
    keeps the ``trading_blocked`` code, so a peer that predates it reads a
    ``TradingBlocked``, and adds ``scope: "operation"``, which a newer peer reads
    back as this class.
    """


class WalletUnavailableError(Exception):
    """This agent's owner has no usable trading wallet.

    Successor to the old ``trading.credentials.CredentialError``. The wire code
    ``"credential"`` is deliberately unchanged: a sandbox and the control plane
    are deployed separately, so renaming the code would break refusal mapping
    across a rolling deploy.
    """


class ExecutionTransportError(Exception):
    """The control plane could not be reached or returned an unusable reply."""


#: Wire code → exception, so a refusal keeps its meaning across the HTTP hop.
#: ``live.py`` branches on these (a closed market becomes pending settlement,
#: a blocked order does not), which collapses if everything arrives as a 500.
_ERROR_CODES: dict[str, type[Exception]] = {
    "trading_blocked": TradingBlocked,
    "kill_switch": KillSwitchActiveError,
    "not_armed": ConfigError,
    "credential": WalletUnavailableError,
    "token_unresolved": TokenUnresolvedError,
    "market_not_tradable": MarketNotTradableError,
    "order_expired": OrderExpiredError,
    "slippage": SlippageExceededError,
    "price_out_of_range": PriceOutOfRangeError,
}


def error_code_for(exc: BaseException) -> str:
    for code, kind in _ERROR_CODES.items():
        if isinstance(exc, kind):
            return code
    return "execution_failed"


def error_scope_for(exc: BaseException) -> str:
    """``"operation"`` for a refusal that concerns one operation, else ``""``."""
    return "operation" if isinstance(exc, OperationBlocked) else ""


def raise_for_code(code: str, message: str, *, scope: str = "") -> None:
    kind = _ERROR_CODES.get(str(code or "").strip())
    if kind is TradingBlocked and str(scope or "").strip() == "operation":
        raise OperationBlocked(message)
    if kind is KillSwitchActiveError:
        raise KillSwitchActiveError()
    if kind is not None:
        raise kind(message)
    raise ExecutionTransportError(message)


__all__ = [
    "ExecutionTransportError",
    "OperationBlocked",
    "TradingBlocked",
    "WalletUnavailableError",
    "error_code_for",
    "error_scope_for",
    "raise_for_code",
]
