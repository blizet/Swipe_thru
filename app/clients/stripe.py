"""Lazy Stripe client setup.

The Stripe SDK is deliberately imported only when a billing action is used so
the rest of the application can run without Stripe configured in local dev.
"""
from __future__ import annotations

import logging
import os
from types import ModuleType

logger = logging.getLogger(__name__)


def get_stripe_client() -> ModuleType | None:
    """Return the configured Stripe SDK module, or ``None`` when unavailable."""
    secret_key = (os.getenv("STRIPE_SECRET_KEY") or "").strip()
    if not secret_key:
        logger.warning("Stripe billing is unavailable: STRIPE_SECRET_KEY is not set")
        return None
    try:
        import stripe
    except ImportError:
        logger.warning("Stripe billing is unavailable: stripe package is not installed")
        return None

    # The SDK's module-level resource API is stable across the supported Stripe
    # Python releases and keeps webhook verification on the same SDK instance.
    stripe.api_key = secret_key
    return stripe
