"""Worker-owned trading decision helpers.

This package has no venue client, signer, or control-plane transport.  It
only turns the post-veto decision into a shared execution intent.
"""

from .intent_builder import build_execution_intent

__all__ = ["build_execution_intent"]
