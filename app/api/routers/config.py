"""API configuration and voice configuration.

Extracted from the former monolith app/api/server.py (cleanup.md Phase 2).
"""
from __future__ import annotations

from fastapi import APIRouter

from api.deps import (
    JSONResponse,
    VOICE_ENABLED,
    config_status,
    infer_provider_from_model,
    os,
    public_auth_config,
    settings,
)

router = APIRouter()

@router.get("/api/config")

def config_endpoint():
    from billing.rates import (
        AGENT_FLOOR_CP,
        CP_PER_USD,
        MAX_TOPUP_AMOUNT_CENTS,
        MIN_TOPUP_AMOUNT_CENTS,
        ONBOARDING_CP,
        TOPUP_CP,
    )
    from billing.service import is_billing_enforced
    from chat.guest_access import guest_voice_enabled
    from chat.guest_budget import limit_cp

    return JSONResponse({

        "ready":        config_status.ready,

        "missing_keys": list(config_status.missing_keys),

        "provider":     settings.llm_provider,

        "model":        settings.model,

        "auth":         public_auth_config(),
        "billing":      {
            "topup_usd": MIN_TOPUP_AMOUNT_CENTS // 100,
            "topup_cp": TOPUP_CP,
            "min_topup_usd": MIN_TOPUP_AMOUNT_CENTS // 100,
            "max_topup_usd": MAX_TOPUP_AMOUNT_CENTS // 100,
            "cp_per_usd": CP_PER_USD,
            "onboarding_cp": ONBOARDING_CP,
            "access_grant_cp": 0,
            "agent_floor_cp": AGENT_FLOOR_CP,
            "enforced": is_billing_enforced(),
        },

        "guest":        {"limit_cp": limit_cp(), "voice_enabled": guest_voice_enabled()},

        "voice_enabled": VOICE_ENABLED,

    })


@router.get("/api/voice/config")

def voice_config():

    voice_provider = os.environ.get("VOICE_LLM_PROVIDER", "").strip().lower()
    if not voice_provider:
        try:
            voice_provider = infer_provider_from_model(settings.model)
        except ValueError:
            voice_provider = "openai"

    return JSONResponse({

        "enabled":   True,

        "transport": "websocket",

        "stt":       "deepgram",

        "llm":       voice_provider,

        "tts":       "deepgram",

    })


