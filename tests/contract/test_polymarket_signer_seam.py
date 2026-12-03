"""``trading.signers`` and the installed polymarket-client must still agree.

The SDK offers no way to supply an external signer, so
``polymarket_adapter._install_signer_seam`` substitutes ``Account`` in one SDK
module. That is safe only while three things hold, and all three are properties
of a pinned third-party package rather than of this repo — so they are asserted
here instead of trusted.

If any of these fails after a dependency bump, the failure mode without this file
is not an ImportError. It is orders signed by a key we do not hold, or a
``UserInputError: Invalid private_key`` surfacing mid-trade.
"""
from __future__ import annotations

import inspect
import re
from pathlib import Path

from trading.clients.polymarket_adapter import _seam_target_exists
from trading.signers import PrivySigner

REPO = Path(__file__).resolve().parents[2]
APP = REPO / "app"

#: Members ``PrivySigner`` implements. ``sign_transaction`` is here because it is
#: implemented as a loud raise: the SDK reaches it only on the raw-EOA broadcast
#: path, which a Deposit Wallet never takes.
IMPLEMENTED = {"address", "sign_typed_data", "sign_message", "sign_transaction"}


def _sdk_root() -> Path:
    import polymarket

    return Path(inspect.getfile(polymarket)).parent


def test_the_sdk_still_calls_account_from_key_where_we_patch_it() -> None:
    assert _seam_target_exists(), (
        "AsyncSecureClient._create no longer references Account by name, so "
        "polymarket_adapter._install_signer_seam is a silent no-op and every "
        "order would be signed by a key this process does not have. Re-verify "
        "the seam against the installed SDK."
    )


def test_the_sdk_needs_no_signer_member_we_do_not_implement() -> None:
    """The signer surface is small; a bump that widens it must be noticed here."""
    accessed: set[str] = set()
    pattern = re.compile(r"\b_?signer\.([a-zA-Z_][a-zA-Z0-9_]*)")
    for path in _sdk_root().rglob("*.py"):
        if "__pycache__" in path.parts:
            continue
        accessed.update(pattern.findall(path.read_text(encoding="utf-8", errors="replace")))
    missing = sorted(accessed - IMPLEMENTED)
    assert not missing, (
        f"polymarket-client now reads signer.{{{','.join(missing)}}}, which "
        "trading.signers.PrivySigner does not implement. Add them, or the first "
        "call reaching one gets AttributeError from inside the SDK."
    )
    assert all(hasattr(PrivySigner, name) for name in accessed - {"address"}), (
        "PrivySigner is missing a member the SDK reads"
    )


def test_this_repo_imports_neither_the_sync_client_nor_perps() -> None:
    """Patching one SDK module is only sufficient while this holds.

    ``clients/secure.py``, ``_internal/actions/perps/credentials.py`` and
    ``perps/signing.py`` each hold their own ``Account`` global, unpatched.
    """
    offenders: list[str] = []
    banned = re.compile(
        r"from polymarket[.\w]* import [^\n]*\b(SecureClient|PerpsClient)\b"
        r"|from polymarket\.clients\.secure import"
        r"|from polymarket[.\w]*perps"
    )
    for path in APP.rglob("*.py"):
        text = path.read_text(encoding="utf-8", errors="replace")
        for match in banned.finditer(text):
            line = text[: match.start()].count("\n") + 1
            offenders.append(f"{path.relative_to(REPO)}:{line}")
    assert not offenders, (
        "These import a polymarket client whose Account global the signer seam "
        f"does not patch: {offenders}. Either patch those module globals in "
        "polymarket_adapter._install_signer_seam, or drop the import."
    )
