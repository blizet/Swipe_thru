"""Zep identifier derivations, with no dependency on the Zep SDK.

These are pure string functions, but they used to live beside ``Zep`` in
``graph.zep_client``, whose module scope imports ``zep_cloud``. That made a
name like ``agent_graph_user_id`` unreachable from any service that does not
ship the SDK -- and the event dispatcher is one: ``config_snapshot`` calls
``agent_graph_user_id`` to stamp ``zep_user_id`` onto each graph binding, so
on 2026-09-20 every snapshot load there died on ``No module named
'zep_cloud'``. The dispatcher then shipped wakes with no ``config``, the
worker fell back to the control-plane bootstrap, and the wake died on
"sandbox config snapshot missing".

Adding the SDK to that image would fix the symptom by shipping a Zep client
to a process that never talks to Zep. Splitting the derivations out instead
keeps the dependency where the client is.

``zep_client`` re-exports every name here, so existing importers are
unaffected; new callers that need only an identifier should import from this
module.
"""
from __future__ import annotations


def zep_identity_user_id(user_id: str) -> str:
    """Legacy-stable Zep projection of the app's canonical auth user id.

    The v2 rebuild keyed every DB table on the raw Supabase auth uuid, while
    Zep identities minted before it carry the ``sb-<uuid>`` handle. Every
    Zep-side derivation goes through this projection so existing graphs and
    memories keep their owners unchanged.
    """
    uid = str(user_id or "")
    if uid.startswith("sb-"):
        return uid
    return f"sb-{uid}"


def memory_graph_user_id(user_id: str, graph_id: str) -> str:
    """Stable Zep user id that physically isolates one reusable memory graph."""
    return f"{zep_identity_user_id(user_id)}-orchestrator-graph-{graph_id}"


def memory_graph_thread_id(zep_user_id: str) -> str:
    """Stable thread for one reusable memory graph."""
    return f"{zep_user_id}-memory"


def brainstorm_session_thread_id(zep_user_id: str, session_id: str) -> str:
    """Stable thread for one Brainstorm session, isolated within its graph's Zep user."""
    return f"{zep_user_id}-brainstorm-{session_id}"


def shape_thread_id(zep_user_id: str, shape_id: str) -> str:
    """Stable thread for one Shape workspace, isolated within its graph's Zep user."""
    return f"{zep_user_id}-shape-{shape_id}"


# Compatibility aliases for existing persisted graph identifiers and callers.
agent_graph_user_id = memory_graph_user_id
agent_thread_id = memory_graph_thread_id


__all__ = [
    "agent_graph_user_id",
    "agent_thread_id",
    "brainstorm_session_thread_id",
    "memory_graph_thread_id",
    "memory_graph_user_id",
    "shape_thread_id",
    "zep_identity_user_id",
]
