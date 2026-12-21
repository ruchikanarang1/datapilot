from __future__ import annotations

from fastapi import APIRouter, HTTPException

from app.schemas.connection import (
    ConnectionCreateRequest,
    ConnectionInfo,
    ConnectionTestResult,
)
from app.services.connections import connection_registry
from app.services.connections.intelligence import (
    analyze_connection_intelligence,
    connection_intelligence_store,
)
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


@router.post("/{connection_id}/analyze")
async def analyze_connection(
    connection_id: str,
    target_schema: str | None = None,
    workspace_id: str = "default",
    sample_limit: int = 250,
    use_llm: bool = False,
):
    """Run Phases 2.1-2.5 read-only semantic intelligence on an external SQL connection."""
    try:
        bundle = await analyze_connection_intelligence(
            connection_id,
            target_schema=target_schema,
            workspace_id=workspace_id,
            sample_limit=sample_limit,
            use_llm=use_llm,
        )
        return {
            "connection_id": bundle.connection_id,
            "dialect": bundle.dialect,
            "target_schema": bundle.target_schema,
            "tables_sampled": bundle.tables_sampled,
            "edges": len(bundle.relationship_graph.edges),
            "metrics": len(bundle.business_rules_and_metrics.metrics),
            "warnings": bundle.warnings,
            "bundle": bundle,
        }
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/{connection_id}/intelligence")
async def get_connection_intelligence(connection_id: str, workspace_id: str = "default"):
    """Retrieve persisted Phases 2.1-2.5 semantic intelligence for an external SQL connection."""
    bundle = await connection_intelligence_store.load(connection_id, workspace_id=workspace_id)
    if bundle is None:
        raise HTTPException(
            status_code=404,
            detail=f"No semantic intelligence analyzed yet for connection '{connection_id}'. Call POST /connections/{connection_id}/analyze first.",
        )
    return bundle


@router.delete("/{connection_id}")
async def delete_connection(connection_id: str):
    """Dispose engine and remove a registered connection."""
    await connection_registry.remove(connection_id)
    return {"deleted": connection_id}
