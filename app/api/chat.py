from __future__ import annotations

from fastapi import APIRouter, HTTPException

from app.services.chat_copilot import ChatRequest, ChatResponse, handle_copilot_chat
from app.services.copilot import CopilotMetrics, observability_store

router = APIRouter(prefix="/chat", tags=["Copilot Chat"])


@router.post("", response_model=ChatResponse)
async def copilot_chat(payload: ChatRequest):
    """Unified Copilot endpoint with guardrails, semantic caching, model gateway, and observability."""
    try:
        return await handle_copilot_chat(payload)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/metrics", response_model=CopilotMetrics)
async def get_chat_metrics():
    """Return live observability metrics: RPS, P50/P95 latency, cache hit rate, tokens, cost, and recent traces."""
    return observability_store.get_metrics()
