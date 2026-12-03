#!/usr/bin/env python3
"""Create the Privy key quorum that owns every agent trading wallet.

Run once per environment, before any agent can go live. It derives the P-256
public key from ``PRIVY_AUTHORIZATION_KEY``, registers it as a 1-member quorum,
and prints the id to put in ``PRIVY_OWNER_QUORUM_ID``.

Why a quorum rather than plain app ownership: ``PATCH /v1/wallets`` requires the
*owner's* signature. A wallet owned by anything Conduence does not control could
never have its signer set adjusted or its authorization key rotated, and
``PATCH`` replaces the signer array wholesale rather than appending — so wallet
creation is the only zero-touch window. Owning via a quorum keeps rotation and
later user co-ownership (add the user as a second member, threshold stays 1)
reachable without moving any funds: adding a member does not change the wallet's
EOA, and therefore does not change the CREATE2-derived Deposit Wallet address.

Idempotent: pass ``--quorum-id`` to verify an existing quorum instead of making
a second one. Without it, a repeat run creates a new quorum, which is harmless
but leaves the old one unused — so check ``--dry-run`` output first.

    python .agents/ops/create_privy_key_quorum.py --dry-run
    python .agents/ops/create_privy_key_quorum.py
    python .agents/ops/create_privy_key_quorum.py --quorum-id <id>   # verify only
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "app"))


def _public_key_b64(authorization_key: str) -> str:
    """SPKI DER, base64 — the form Privy's ``public_keys`` expects."""
    from cryptography.hazmat.primitives import serialization

    from clients.privy import load_authorization_key

    private = load_authorization_key(authorization_key)
    der = private.public_key().public_bytes(
        encoding=serialization.Encoding.DER,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    return base64.b64encode(der).decode("ascii")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print the request that would be sent, and send nothing",
    )
    parser.add_argument(
        "--quorum-id",
        default="",
        help="verify this existing quorum instead of creating one",
    )
    parser.add_argument(
        "--display-name",
        default="conduence-agent-wallets",
        help="label shown in the Privy dashboard",
    )
    args = parser.parse_args()

    app_id = (os.getenv("PRIVY_APP_ID") or "").strip()
    app_secret = (os.getenv("PRIVY_APP_SECRET") or "").strip()
    authorization_key = (os.getenv("PRIVY_AUTHORIZATION_KEY") or "").strip()
    missing = [
        name
        for name, value in (
            ("PRIVY_APP_ID", app_id),
            ("PRIVY_APP_SECRET", app_secret),
            ("PRIVY_AUTHORIZATION_KEY", authorization_key),
        )
        if not value
    ]
    if missing:
        print(f"missing env: {', '.join(missing)}", file=sys.stderr)
        print(
            "\nGenerate an authorization key with:\n"
            "  openssl ecparam -name prime256v1 -genkey -noout -out privy-auth.pem\n"
            "  openssl pkcs8 -topk8 -nocrypt -in privy-auth.pem | "
            "grep -v '^-----' | tr -d '\\n'\n",
            file=sys.stderr,
        )
        return 2

    try:
        public_key = _public_key_b64(authorization_key)
    except Exception as exc:  # noqa: BLE001
        print(f"could not read PRIVY_AUTHORIZATION_KEY: {exc}", file=sys.stderr)
        return 2

    body = {
        "authorization_threshold": 1,
        "public_keys": [public_key],
        "display_name": args.display_name,
    }

    if args.dry_run:
        print("POST https://api.privy.io/v1/key_quorums")
        print(json.dumps(body, indent=2, sort_keys=True))
        print(
            "\nDry run — nothing sent. The public key above is derived from "
            "PRIVY_AUTHORIZATION_KEY; the private half stays on this machine."
        )
        return 0

    from clients.privy import PrivyClient, PrivyError

    client = PrivyClient(
        app_id=app_id, app_secret=app_secret, authorization_key=authorization_key
    )

    if args.quorum_id:
        # Verification path: prove the configured quorum can authorize a call.
        print(f"verifying quorum {args.quorum_id} …")
        try:
            client.create_wallet(
                owner_id=args.quorum_id,
                external_id=f"ops-verify-{args.quorum_id[:8]}",
                display_name="ops verification — safe to archive",
            )
        except PrivyError as exc:
            print(f"verification failed: {exc}", file=sys.stderr)
            return 1
        print(
            "OK — the quorum authorized a wallet creation. Archive the "
            "'ops verification' wallet in the Privy dashboard."
        )
        return 0

    try:
        created = client.create_key_quorum(
            public_keys=[public_key],
            authorization_threshold=1,
            display_name=args.display_name,
        )
    except PrivyError as exc:
        print(f"quorum creation failed: {exc}", file=sys.stderr)
        return 1

    quorum_id = str(created.get("id") or "")
    if not quorum_id:
        print(f"Privy returned no quorum id: {created}", file=sys.stderr)
        return 1
    print(f"created key quorum: {quorum_id}\n")
    print("Set this on the control plane and in your local .env:")
    print(f"  PRIVY_OWNER_QUORUM_ID={quorum_id}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
