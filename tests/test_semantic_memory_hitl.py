from __future__ import annotations

import os
from datetime import datetime, timezone

import pytest
from sqlalchemy.ext.asyncio import create_async_engine

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost:5432/test")
os.environ.setdefault("ANALYTICS_DATABASE_URL", "postgresql+asyncpg://test:test@localhost:5432/analytics")
os.environ.setdefault("ANALYTICS_READER_DATABASE_URL", "postgresql+asyncpg://test:test@localhost:5432/analytics")
os.environ.setdefault("GOOGLE_API_KEY", "test-key")

from app.api.ingestion import get_pending_reviews, submit_review_resolution
from app.schemas.ingestion import ETLJobStatus, ETLReport
from app.schemas.relationship_graph import ValidationStatusGraph
from app.schemas.semantic_memory import (
    ReviewItemKind,
    ReviewResolutionAction,
    ReviewResolutionRequest,
)
from app.services.ingestion.evidence_profiler import build_batch_evidence_profile
from app.services.ingestion.excel_parser import ParsedSheet
from app.services.ingestion.pipeline import job_store
from app.services.ingestion.relationship_intelligence import build_canonical_relationship_graph
from app.services.ingestion.semantic_engine import build_batch_semantic_understanding
from app.services.ingestion.semantic_memory import (
    SemanticMemoryStore,
    apply_semantic_memory,
    build_pending_review_queue,
    resolve_review_item,
)


def _sheet(sid: str, name: str, headers: list[str], rows: list[list[object]]) -> ParsedSheet:
    return ParsedSheet(
        sheet_id=sid,
        source_file="hitl.xlsx",
        sheet_name=name,
        headers=headers,
        rows=rows,
        header_row_index=0,
    )


@pytest.mark.asyncio
async def test_hitl_review_queue_resolution_and_semantic_memory_persistence(tmp_path):
    """Phase 2.4: Extracts pending reviews, resolves FK/entity/currency, persists to SQLite, and reapplies."""
    cm = _sheet(
        "cm",
        "Customers",
        ["cid", "customer_name"],
        [["C1", "Apex Trading Co."], ["C2", "Beacon Logistics"]],
    )
    pay = _sheet(
        "pay",
        "Payments",
        ["pid", "cust_ref", "party_name"],
        [
            ["P1", "C1", "Apex Traders"],
            ["P2", "C9", "Beacon Logistics Pvt Ltd"],  # C9 orphan -> SPECULATIVE FK!
        ],
    )
    ev = build_batch_evidence_profile([cm, pay])
    sem = await build_batch_semantic_understanding(ev, use_llm=False)
    graph = build_canonical_relationship_graph(ev, sem, [cm, pay])

    report = ETLReport(
        job_id="job_hitl_test",
        status=ETLJobStatus.COMPLETED,
        dataset_slug="hitl_workspace",
        target_schema="ds_hitl",
        created_at=datetime.now(timezone.utc),
        semantic_understanding=sem,
        relationship_graph=graph,
        warnings=["Column 'curr' has 2 ambiguous currency value(s) (e.g. 'Rs') requiring review."],
    )

    queue = build_pending_review_queue(report)
    kinds = {i.kind for i in queue.items}
    assert ReviewItemKind.SPECULATIVE_FK in kinds
    assert ReviewItemKind.ENTITY_MATCH in kinds
    assert ReviewItemKind.CURRENCY_ALIAS in kinds

    db_engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'mem.db'}")

    # 1. Approve speculative FK
    fk_item = next(i for i in queue.items if i.kind == ReviewItemKind.SPECULATIVE_FK)
    await resolve_review_item(
        report,
        fk_item.item_id,
        ReviewResolutionRequest(action=ReviewResolutionAction.APPROVE),
        engine=db_engine,
    )
    approved_edge = next(e for e in report.relationship_graph.edges if e.edge_id == fk_item.metadata["edge_id"])
    assert approved_edge.validation_status == ValidationStatusGraph.VALIDATED
    assert approved_edge.safe_for_downstream is True

    # 2. Set currency alias Rs -> INR
    curr_item = next(i for i in queue.items if i.kind == ReviewItemKind.CURRENCY_ALIAS)
    await resolve_review_item(
        report,
        curr_item.item_id,
        ReviewResolutionRequest(action=ReviewResolutionAction.SET_VALUE, chosen_value="INR"),
        engine=db_engine,
    )

    # 3. Simulate server restart: fresh SemanticMemoryStore loads from SQLite and reapplies to fresh graph
    fresh_store = SemanticMemoryStore()
    loaded_mem = await fresh_store.load("hitl_workspace", engine=db_engine)
    assert any(v.observed_symbol == "Rs" and v.canonical_iso == "INR" for v in loaded_mem.currency_aliases.values())
    assert len(loaded_mem.approved_fks) == 1

    fresh_graph = build_canonical_relationship_graph(ev, sem, [cm, pay])
    apply_semantic_memory(loaded_mem, sem, fresh_graph)
    reapplied = next(e for e in fresh_graph.edges if e.edge_id == fk_item.metadata["edge_id"])
    assert reapplied.validation_status == ValidationStatusGraph.VALIDATED
    assert reapplied.safe_for_downstream is True

    await db_engine.dispose()


@pytest.mark.asyncio
async def test_hitl_api_routes(tmp_path):
    """Verify GET /ingestion/jobs/{id}/reviews and POST /ingestion/jobs/{id}/reviews/{item_id}."""
    report = job_store.create("api_hitl_test")
    report.warnings.append("Ambiguous currency 'Rs'")
    q = await get_pending_reviews(report.job_id)
    assert q.pending_count == 1
    item_id = q.items[0].item_id

    res = await submit_review_resolution(
        report.job_id,
        item_id,
        ReviewResolutionRequest(action=ReviewResolutionAction.SET_VALUE, chosen_value="INR"),
    )
    assert any(v["observed_symbol"] == "Rs" and v["canonical_iso"] == "INR" for v in res["memory"]["currency_aliases"].values())
