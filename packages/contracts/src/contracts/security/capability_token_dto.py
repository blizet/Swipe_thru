"""CapabilityTokenV1 — DTO wrapper for the shared HMAC capability token.

The wire primitive lives in ``contracts.security.capability_tokens``; this
module adds the typed v1 envelope (agent, allowed tools, expiry, signature
verbatim) so serializers can round-trip the same object the minter and
verifier already agree on.

cleanup.md Phase 1: contracts own the DTO and the primitive; nothing here
imports the control plane.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field

from contracts.base import ContractsValidationError
from contracts.security.capability_tokens import (
    mint_capability_token,
    verify_capability_token,
)

VERSION = "CapabilityTokenV1"

# Verification leeway matches capability_tokens._EXPIRY_LEEWAY_S; the verifier
# already applies it, this keeps is_expired's own estimate in agreement.
_EXPIRY_LEEWAY_S = 30


@dataclass
class CapabilityTokenV1:
    contract_version: str = VERSION
    agent_id: str = ""
    allowed_tools: list[str] = field(default_factory=list)
    exp_unix: int = 0
    signature: str = ""

    @classmethod
    def mint(cls, *, agent_id: str, tool_catalog: list[str], ttl_s: int = 900) -> "CapabilityTokenV1":
        """Mint a fresh token via the shared HMAC minter."""
        token = mint_capability_token(
            agent_id=agent_id, tool_catalog=list(tool_catalog), ttl_s=ttl_s
        )
        return cls.from_token(token)

    @classmethod
    def from_token(cls, token: str) -> "CapabilityTokenV1":
        """Parse a minted wire token into its typed fields."""
        parts = (token or "").split("|")
        if len(parts) != 4:
            raise ContractsValidationError("CapabilityTokenV1: malformed wire token")
        agent_id, exp_s, tools_s, sig = parts
        try:
            exp = int(exp_s)
        except ValueError as exc:
            raise ContractsValidationError(
                "CapabilityTokenV1: bad expiry in wire token"
            ) from exc
        tools = sorted({t for t in tools_s.split(",") if t})
        return cls(
            contract_version=VERSION,
            agent_id=agent_id,
            allowed_tools=tools,
            exp_unix=exp,
            signature=sig,
        )

    def to_token(self) -> str:
        return (
            f"{self.agent_id}|{self.exp_unix}"
            f"|{','.join(sorted(self.allowed_tools))}|{self.signature}"
        )

    def is_expired(self, now_unix: int | None = None) -> bool:
        now = int(time.time()) if now_unix is None else int(now_unix)
        return self.exp_unix < now - _EXPIRY_LEEWAY_S

    def verify(self) -> bool:
        """Whether the underlying HMAC verifier accepts this token today."""
        return verify_capability_token(self.to_token()) == (
            self.agent_id,
            set(self.allowed_tools),
        )

    def to_dict(self) -> dict[str, str | int | list[str]]:
        return {
            "contract_version": self.contract_version,
            "token": self.to_token(),
            "agent_id": self.agent_id,
            "allowed_tools": [str(t) for t in self.allowed_tools],
            "exp_unix": int(self.exp_unix),
        }

    @classmethod
    def from_dict(cls, raw: dict[str, str | int | list[str]] | None) -> "CapabilityTokenV1":
        raw = dict(raw or {})
        if raw.get("contract_version") not in (None, "", VERSION):
            raise ContractsValidationError(
                f"CapabilityTokenV1: bad contract_version {raw.get('contract_version')!r}"
            )
        token = str(raw.get("token") or "")
        if token:
            return cls.from_token(token)
        raise ContractsValidationError("CapabilityTokenV1: token is required")
