from __future__ import annotations

from fastapi import APIRouter, HTTPException

from app.schemas.connection import (
    ConnectionCreateRequest,
    ConnectionInfo,
    ConnectionTestResult,
)
from app.services.connections import connection_registry
from app.services.schema_inspector import inspect_database

router = APIRouter(prefix="/connections", tags=["Connections"])


@router.post("", response_model=dict)
async def register_connection(payload: ConnectionCreateRequest):
    """Register and verify an external SQL database connection (Path A)."""
    try:
        info, test_result = await connection_registry.register(payload, verify=True)
        return {"connection": info, "test": test_result}
    except (ValueError, ConnectionError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("", response_model=list[ConnectionInfo])
async def list_connections():
    """List all registered external database connections (persisted across restarts)."""
    return await connection_registry.load_persisted()


@router.post("/{connection_id}/test", response_model=ConnectionTestResult)
async def test_connection(connection_id: str):
    """Re-test connectivity for a registered connection."""
    try:
        return await connection_registry.test_connection(connection_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/{connection_id}/schema")
async def get_connection_schema(connection_id: str):
    """Introspect tables, columns, PKs, and FKs for a registered connection."""
    try:
        entry = connection_registry.get_entry(connection_id)
        schema = await inspect_database(
            engine=entry.engine,
            allowed_schemas=entry.info.allowed_schemas,
        )
        return {
            "connection_id": connection_id,
            "dialect": entry.info.dialect,
            "tables": schema,
        }
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.delete("/{connection_id}")
async def delete_connection(connection_id: str):
    """Dispose engine and remove a registered connection."""
    await connection_registry.remove(connection_id)
    return {"deleted": connection_id}
