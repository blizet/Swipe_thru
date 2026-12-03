"""Composition-only control-plane server (cleanup.md Phase 2).

Every route decorator and its workflow moved into app/api/routers/*.py; this module composes the aggregate app and keeps the module-level symbols (app, config_status, settings, zep, get_current_user) that deploy entrypoints and tests import from ``api.server``.
"""
from __future__ import annotations

from api.deps import (
    app,
    config_status,
    get_current_user,
    settings,
    zep,
)
from api.routers import (
    agent_access,
    agents,
    billing,
    brainstorm,
    chat,
    config,
    graphs,
    internal_runtime,
    internal_trading,
    markets,
    memories,
    pages,
    profile,
    telegram,
    treasury,
    triggers,
    voice,
    waitlist,
    wallets,
)

ROUTERS = (
    pages,
    config,
    profile,
    billing,
    graphs,
    chat,
    voice,
    memories,
    brainstorm,
    markets,
    wallets,
    treasury,
    agents,
    agent_access,
    triggers,
    telegram,
    waitlist,
    internal_runtime,
    internal_trading,
)

# Phase 2: the app is composed from the per-domain routers below. FastAPI's
# include_router defers the included routers lazily (``_IncludedRouter``
# wrappers inside ``app.routes``); the API contract test expands them with the
# same effective-candidate walk the runtime uses.
for router_module in ROUTERS:
    app.include_router(router_module.router)

# External importers patch these names on ``api.server``; re-export them.
__all__ = ["app", "config_status", "settings", "zep", "get_current_user"]

if __name__ == "__main__":
    import logging
    import os
    import uvicorn

    logging.basicConfig(level=logging.INFO, format="%(levelname)s:     %(name)s - %(message)s")
    print(f"Using LLM provider: {settings.llm_provider} ({settings.model})")
    if not config_status.ready:
        print("WARNING: missing API keys — " + ", ".join(config_status.missing_keys))
    port = int(os.environ.get("PORT", "5000"))
    print(f"Open http://localhost:{port}")
    uvicorn.run(app, host="0.0.0.0", port=port, log_level="info")
