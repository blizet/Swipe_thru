"""Hermetic fixtures for the order-flow module tests.

The flow starts at the worker's ``/wake`` and ends at a signed order body handed
to the Polymarket CLOB, so it crosses two services. It is hermetic all the same:
the model, the agent tools, Privy's HTTP API and Polymarket's HTTP APIs are the
edges, each replaced by a recording fake. The socket ban that ``tests/integration``
otherwise lifts is put back by reusing the orchestrator folder's fixtures.
"""
from __future__ import annotations

from tests.integration.orchestrator_agent.conftest import (  # noqa: F401  (autouse fixtures)
    _fresh_worker,
    _hermetic_unless_live,
)
