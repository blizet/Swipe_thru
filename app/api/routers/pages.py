"""HTML page routes: redirect to the Next.js origin.

Extracted from the former monolith app/api/server.py (cleanup.md Phase 2).
"""
from __future__ import annotations

from fastapi import APIRouter

from api.deps import (
    BRAND_LOGO,
    FileResponse,
    Request,
    _ui_response,
)

router = APIRouter()

@router.get("/favicon.ico")
async def favicon() -> FileResponse:
    return FileResponse(BRAND_LOGO, media_type="image/png")


@router.get("/")
def index(request: Request):
    return _ui_response("/desk", request)


@router.get("/chat")
def chat_page(request: Request):
    return _ui_response("/desk", request)


@router.get("/agents")
def agents_page(request: Request):
    return _ui_response("/agents", request)


@router.get("/markets")
def markets_page(request: Request):
    return _ui_response("/desk", request)


@router.get("/explore")
def explore_page(request: Request):
    return _ui_response("/desk", request)


@router.get("/graph")
def graph_page(request: Request):
    return _ui_response("/desk", request)


@router.get("/embed/graph")
def graph_embed_page(request: Request):
    return _ui_response("/desk", request)


