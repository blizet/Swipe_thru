"""Deploy entrypoint shim.

Local runs and the Elastic Beanstalk Procfile use ``uvicorn server:app``
with ``--app-dir app``. The FastAPI app
lives in ``api.server``; this module re-exports it and the module-level
symbols tests/callers patch on ``server``.
"""
from __future__ import annotations

import sys
from pathlib import Path

# ``cd app && python server.py`` only puts ``app/`` on sys.path. The control
# plane also imports ``unified_mcp`` and the shared ``contracts`` /
# ``formatting`` / ``vendors`` packages, which live next to ``app/`` — same
# roots Procfile puts on PYTHONPATH when uvicorn is started from the repo root.
_ROOT = Path(__file__).resolve().parent.parent
for _extra in (
    _ROOT / "packages" / "contracts" / "src",
    _ROOT / "packages" / "formatting" / "src",
    _ROOT / "packages" / "vendors" / "src",
    _ROOT / "services" / "unified-mcp" / "src",
):
    _path = str(_extra)
    if _extra.is_dir() and _path not in sys.path:
        sys.path.insert(0, _path)

from api.server import app, config_status, settings, zep

__all__ = ["app", "config_status", "settings", "zep"]


if __name__ == "__main__":
    import logging
    import os

    import uvicorn

    logging.basicConfig(
        level=logging.INFO,
        format="%(levelname)s:     %(name)s - %(message)s",
    )
    print(f"Using LLM provider: {settings.llm_provider} ({settings.model})")
    if not config_status.ready:
        print("WARNING: missing API keys — " + ", ".join(config_status.missing_keys))
    port = int(os.environ.get("PORT", "5000"))
    # Nodemon-style reload for local `python server.py`. Off in production
    # (Procfile starts uvicorn without --reload).
    # Override: UVICORN_RELOAD=0|1
    _reload_override = (os.environ.get("UVICORN_RELOAD") or "").strip().lower()
    if _reload_override in ("0", "false", "no"):
        reload = False
    elif _reload_override in ("1", "true", "yes"):
        reload = True
    else:
        reload = (os.environ.get("CONDUENCE_ENV") or "").strip().lower() != "production"
    print(f"Open http://localhost:{port}" + (" (reload on)" if reload else ""))
    # Import string required when reload=True so the reloader can re-import.
    uvicorn.run(
        "server:app",
        host="0.0.0.0",
        port=port,
        log_level="info",
        reload=reload,
    )
