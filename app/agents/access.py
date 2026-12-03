"""Durable approval state for the agents section."""
from __future__ import annotations

import os
import uuid
from datetime import datetime, timezone
from typing import Any

import httpx
from fastapi import Depends, HTTPException

from providers.supabase_auth import AuthedUser, get_current_user

DEFAULT_ACCESS_EMAILS = frozenset({"demo@conduence.xyz", "test@conduence.xyz"})


def normalized_email(email: str | None) -> str:
    return (email or "").strip().lower()


def is_default_access_email(email: str | None) -> bool:
    return normalized_email(email) in DEFAULT_ACCESS_EMAILS


class AgentAccessStore:
    def __init__(self, url: str, service_key: str, *, transport: httpx.BaseTransport | None = None) -> None:
        self.endpoint = f"{url.rstrip('/')}/rest/v1/agent_access_requests"
        self.headers = {
            "apikey": service_key,
            "Authorization": f"Bearer {service_key}",
            "Content-Type": "application/json",
        }
        self.transport = transport

    def _client(self) -> httpx.Client:
        return httpx.Client(timeout=10.0, trust_env=False, transport=self.transport)

    def get(self, user_id: str) -> dict[str, Any] | None:
        with self._client() as client:
            response = client.get(self.endpoint, headers=self.headers, params={
                "user_id": f"eq.{user_id}", "select": "*", "limit": "1",
            })
        response.raise_for_status()
        rows = response.json()
        return rows[0] if rows else None

    def get_by_request_id(self, request_id: str) -> dict[str, Any] | None:
        with self._client() as client:
            response = client.get(self.endpoint, headers=self.headers, params={
                "request_id": f"eq.{request_id}", "select": "*", "limit": "1",
            })
        response.raise_for_status()
        rows = response.json()
        return rows[0] if rows else None

    def request(self, user: AuthedUser, name: str) -> dict[str, Any]:
        current = self.get(user.user_id)
        if current and current["status"] in {"pending", "approved"}:
            return current
        payload = {
            "request_id": str(uuid.uuid4()),
            "user_id": user.user_id,
            "email": normalized_email(user.email),
            "name": name,
            "status": "pending",
            "requested_at": datetime.now(timezone.utc).isoformat(),
            "notified_at": None,
            "decided_at": None,
        }
        with self._client() as client:
            response = client.post(
                self.endpoint,
                headers={**self.headers, "Prefer": "resolution=merge-duplicates,return=representation"},
                params={"on_conflict": "user_id"},
                json=payload,
            )
        response.raise_for_status()
        return response.json()[0]

    def mark_notified(self, request_id: str) -> None:
        with self._client() as client:
            response = client.patch(
                self.endpoint,
                headers=self.headers,
                params={"request_id": f"eq.{request_id}", "status": "eq.pending"},
                json={"notified_at": datetime.now(timezone.utc).isoformat()},
            )
        response.raise_for_status()

    def decide(self, request_id: str, decision: str) -> dict[str, Any] | None:
        with self._client() as client:
            response = client.patch(
                self.endpoint,
                headers={**self.headers, "Prefer": "return=representation"},
                params={"request_id": f"eq.{request_id}", "status": "eq.pending"},
                json={"status": decision, "decided_at": datetime.now(timezone.utc).isoformat()},
            )
        response.raise_for_status()
        rows = response.json()
        return rows[0] if rows else None


def get_agent_access_store() -> AgentAccessStore:
    url = (os.getenv("SUPABASE_URL") or "").strip()
    key = (os.getenv("SUPABASE_SERVICE_ROLE_KEY") or "").strip()
    if not url or not key:
        raise RuntimeError("Agent access store is not configured.")
    return AgentAccessStore(url, key)


def access_status(user: AuthedUser, store: AgentAccessStore | None = None) -> str:
    if is_default_access_email(user.email):
        return "approved"
    row = (store or get_agent_access_store()).get(user.user_id)
    return str(row["status"]) if row else "none"


def require_agent_access(user: AuthedUser = Depends(get_current_user)) -> AuthedUser:
    try:
        status = access_status(user)
    except (RuntimeError, httpx.HTTPError) as exc:
        raise HTTPException(status_code=503, detail="Agent access is unavailable.") from exc
    if status != "approved":
        raise HTTPException(status_code=403, detail="Request access to use agents.")
    return user
