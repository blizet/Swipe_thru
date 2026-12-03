"""Correlation / idempotency id helpers."""
from __future__ import annotations

import secrets
import uuid


def new_correlation_id() -> str:
    return str(uuid.uuid4())


def new_idempotency_key(prefix: str = "idem") -> str:
    return f"{prefix}_{secrets.token_hex(16)}"
