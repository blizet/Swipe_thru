#!/usr/bin/env python3
"""Mint the Polymarket Builder API key that makes every Deposit Wallet gasless.

Run once per environment, before any agent can go live. Prints the three values
to set as ``POLYMARKET_BUILDER_API_KEY`` / ``_SECRET`` / ``_PASSPHRASE`` on the
control plane.

Without them ``provision_user_wallet`` fails closed at its first gate and every
agent created live is demoted to paper — see
``app/trading/wallet_provisioning.py`` and ``app/trading/config.py``. All three
must be set together; a partial set is treated as unset.

Nothing to fund
---------------
The builder key is an HMAC credential — ``key``, ``secret``, ``passphrase`` —
with no address and no balance (``polymarket.auth.BuilderApiKey``). Polymarket's
relayer pays the Polygon gas; this key only authenticates the request as ours.
There is no prepay, top-up, or sponsorship balance anywhere in the SDK.

Not the same as the CLOB credentials
------------------------------------
``polymarket.models.clob.ApiKeyCreds`` — which ``SecureClient.create`` derives
silently on every connection — has the *same three field names* for a different
purpose. Putting those in the builder env vars passes the config check and then
fails deep inside the SDK on the first relayer call. This script only ever
prints what came back from ``create_builder_api_key``.

Idempotent: existing keys are listed first and a second key is refused without
``--force``. The secret is shown once at creation and is unreadable afterwards,
so a duplicate is not free — the old key stays active and attributable until it
is revoked.

On importing the sync client here: the signer seam in
``app/trading/clients/polymarket_adapter.py`` matters only for ``PrivySigner``.
This script authenticates with a real local private key, so the SDK's own
``Account.from_key`` is correct, and the contract test that bans the sync client
scans ``app/`` only.

    python .agents/ops/create_builder_api_key.py --dry-run
    python .agents/ops/create_builder_api_key.py --list
    python .agents/ops/create_builder_api_key.py
    python .agents/ops/create_builder_api_key.py --force
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[2]
load_dotenv(ROOT / ".env", override=True)


def _signer_address(private_key: str) -> str:
    """The EOA the builder key will belong to. Local derivation, no network."""
    from eth_account import Account

    return str(Account.from_key(private_key).address)


def _print_env_block(key: str, secret: str, passphrase: str) -> None:
    print("\nSet these on the control plane and in your local .env:\n")
    print(f"  POLYMARKET_BUILDER_API_KEY={key}")
    print(f"  POLYMARKET_BUILDER_API_SECRET={secret}")
    print(f"  POLYMARKET_BUILDER_API_PASSPHRASE={passphrase}")
    print(
        "\nAll three or none — app/trading/config.py treats a partial set as "
        "unset.\nThe secret is not readable again; if it is lost, revoke the key "
        "and mint another."
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print the account that would be used and send nothing",
    )
    parser.add_argument(
        "--list",
        action="store_true",
        dest="list_only",
        help="list existing builder keys and exit without creating one",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="create another key even though an active one already exists",
    )
    args = parser.parse_args()

    private_key = (os.getenv("POLYMARKET_PRIVATE_KEY") or "").strip()
    if not private_key:
        print("missing env: POLYMARKET_PRIVATE_KEY", file=sys.stderr)
        print(
            "\nThis is the EVM private key of the Polymarket account that will "
            "own the builder key.\nIt is used only here — no part of app/ reads "
            "it.",
            file=sys.stderr,
        )
        return 2

    try:
        address = _signer_address(private_key)
    except Exception as exc:  # noqa: BLE001
        print(f"could not read POLYMARKET_PRIVATE_KEY: {exc}", file=sys.stderr)
        return 2

    if args.dry_run:
        print("POST https://clob.polymarket.com/auth/builder-api-key")
        print(f"authenticating as: {address}")
        print(
            "\nDry run — nothing sent. A real run derives CLOB credentials for "
            "this\naccount, then asks for a builder key and prints the three "
            "values."
        )
        return 0

    from polymarket import SecureClient

    print(f"authenticating as {address} …")
    try:
        client = SecureClient.create(private_key=private_key)
    except Exception as exc:  # noqa: BLE001
        print(f"could not authenticate: {exc}", file=sys.stderr)
        print(
            "\nIf this failed deploying a Deposit Wallet, that deployment is "
            "itself the\nthing a builder key pays for. Fund and deploy this "
            "account once through\npolymarket.com, then re-run.",
            file=sys.stderr,
        )
        return 1

    try:
        try:
            existing = client.fetch_builder_api_keys()
        except Exception as exc:  # noqa: BLE001
            print(f"could not list builder keys: {exc}", file=sys.stderr)
            print(
                "\nA 401/403 here usually means this account is not enrolled as "
                "a builder.\nThat is a Polymarket-side entitlement, not a bug in "
                "this script.",
                file=sys.stderr,
            )
            return 1

        active = [info for info in existing if info.revoked_at is None]
        if existing:
            print(f"\nexisting builder keys ({len(existing)}):")
            for info in existing:
                state = "revoked" if info.revoked_at else "active"
                print(f"  {info.key}  {state}  created={info.created_at}")
        else:
            print("\nno builder keys on this account yet")

        if args.list_only:
            print(
                "\nListed only. Secrets are never returned by this endpoint — "
                "only\ncreation shows them, once."
            )
            return 0

        if active and not args.force:
            print(
                f"\n{len(active)} active key(s) already exist. Not creating "
                "another.\nIf you still hold its secret, set it and stop here. "
                "If the secret is lost,\nre-run with --force and revoke the old "
                "key in the Polymarket dashboard.",
                file=sys.stderr,
            )
            return 1

        print("\ncreating a builder API key …")
        try:
            created = client.create_builder_api_key()
        except Exception as exc:  # noqa: BLE001
            print(f"builder key creation failed: {exc}", file=sys.stderr)
            return 1
    finally:
        close = getattr(client, "close", None)
        if callable(close):
            close()

    _print_env_block(created.key, created.secret, created.passphrase)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
