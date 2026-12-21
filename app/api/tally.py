from __future__ import annotations

import os
from fastapi import APIRouter, Header, HTTPException, Request
from pydantic import BaseModel, Field

from app.services.tally_sync import TallySyncError, accept_tally_batch, get_tally_sync_status, verify_signature

router = APIRouter(prefix="/integrations/tally", tags=["Tally Integration"])


class TallyChange(BaseModel):
    event_id: str = Field(min_length=1, max_length=200)
    object_type: str = Field(min_length=1, max_length=80)
    action: str = Field(min_length=1, max_length=40)
    source_id: str = Field(min_length=1, max_length=200)
    alteration_id: int | None = Field(default=None, ge=0)
    occurred_at: str | None = None
    payload: dict = Field(default_factory=dict)


class TallyChangeBatch(BaseModel):
    company_guid: str = Field(min_length=1, max_length=200)
    cursor: int = Field(ge=0)
    changes: list[TallyChange] = Field(max_length=500)


@router.post("/{connection_id}/changes")
async def receive_tally_changes(connection_id: str, request: Request,
    x_datapilot_timestamp: str = Header(default=""),
    x_datapilot_signature: str = Header(default="")):
    secret = os.getenv("TALLY_CONNECTOR_SECRET", "")
    if not secret:
        raise HTTPException(status_code=503, detail="Tally connector ingestion is not configured.")
    body = await request.body()
    try:
        verify_signature(x_datapilot_timestamp, body, x_datapilot_signature, secret)
        payload = TallyChangeBatch.model_validate_json(body)
        return await accept_tally_batch(connection_id=connection_id,
            company_guid=payload.company_guid, cursor=payload.cursor,
            changes=[item.model_dump() for item in payload.changes])
    except TallySyncError as exc:
        code = 401 if ("signature" in str(exc).lower() or "expired" in str(exc).lower()) else 422
        raise HTTPException(status_code=code, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/{connection_id}/status")
async def tally_sync_status(connection_id: str):
    status = await get_tally_sync_status(connection_id)
    if status is None:
        raise HTTPException(status_code=404, detail="No Tally sync has been received for this connection.")
    return status
