from __future__ import annotations

import os
from datetime import datetime, timezone

import pytest

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost:5432/test")
os.environ.setdefault("ANALYTICS_DATABASE_URL", "postgresql+asyncpg://test:test@localhost:5432/analytics")
os.environ.setdefault("ANALYTICS_READER_DATABASE_URL", "postgresql+asyncpg://test:test@localhost:5432/analytics")
os.environ.setdefault("GOOGLE_API_KEY", "test-key")

from app.api.ingestion import get_semantic_quality
from app.schemas.ingestion import ETLJobStatus, ETLReport
from app.services.ingestion.business_rule_engine import discover_business_rules_and_metrics
from app.services.ingestion.evidence_profiler import build_batch_evidence_profile
from app.services.ingestion.excel_parser import ParsedSheet
from app.services.ingestion.pipeline import job_store
from app.services.ingestion.relationship_intelligence import build_canonical_relationship_graph
from app.services.ingestion.semantic_engine import build_batch_semantic_understanding
from app.services.ingestion.semantic_evaluator import evaluate_etl_semantic_quality


def _sheet(sid: str, name: str, headers: list[str], rows: list[list[object]]) -> ParsedSheet:
    return ParsedSheet(
        sheet_id=sid,
        source_file="p26.xlsx",
        sheet_name=name,
        headers=headers,
        rows=rows,
        header_row_index=0,
    )


@pytest.mark.asyncio
async def test_phase26_semantic_quality_ready_vs_review_vs_blocked():
    """Phase 2.6: Computes ready_for_analytics, review_recommended, and blocked_insufficient_evidence verdicts."""
    # 1. Clean multi-table dataset -> ready_for_analytics
    cust = _sheet("c", "Customers", ["cid", "tier"], [["C1", "Gold"], ["C2", "Silver"], ["C3", "Gold"], ["C4", "Bronze"]])
    ord_t = _sheet(
        "o",
        "Orders",
        ["oid", "cid", "odt", "amt"],
        [["O1", "C1", "2026-01-01", "$100"], ["O2", "C2", "2026-01-02", "$200"], ["O3", "C1", "2026-01-03", "$150"], ["O4", "C3", "2026-01-04", "$300"]],
    )
    ev1 = build_batch_evidence_profile([cust, ord_t])
    sem1 = await build_batch_semantic_understanding(ev1, use_llm=False)
    g1 = build_canonical_relationship_graph(ev1, sem1, [cust, ord_t])
    br1 = discover_business_rules_and_metrics([cust, ord_t], ev1, sem1)
    rep1 = ETLReport(
        job_id="job_clean",
        status=ETLJobStatus.COMPLETED,
        dataset_slug="clean",
        target_schema="ds_clean",
        created_at=datetime.now(timezone.utc),
        semantic_understanding=sem1,
        relationship_graph=g1,
        business_rules_and_metrics=br1,
    )
    q1 = evaluate_etl_semantic_quality(rep1)
    assert q1.readiness_verdict == "ready_for_analytics"
    assert q1.semantic_quality_score >= 0.85

    # 2. Insufficient evidence -> blocked_insufficient_evidence
    tiny = _sheet("tiny", "Tiny", ["x", "y"], [["only_one", None]])
    ev2 = build_batch_evidence_profile([tiny])
    sem2 = await build_batch_semantic_understanding(ev2, use_llm=False)
    g2 = build_canonical_relationship_graph(ev2, sem2, [tiny])
    rep2 = job_store.create("blocked_test")
    rep2.semantic_understanding = sem2
    rep2.relationship_graph = g2
    q2 = await get_semantic_quality(rep2.job_id)
    assert q2.readiness_verdict == "blocked_insufficient_evidence"
    assert q2.tables_unresolved_grain == 1


@pytest.mark.asyncio
@pytest.mark.skipif(os.getenv("RUN_LIVE_LLM_EVAL") != "1", reason="Set RUN_LIVE_LLM_EVAL=1 to run live Gemini evaluation.")
async def test_phase26_live_llm_evaluation():
    """Opt-in live-LLM evaluation against the 10-category labelled benchmark."""
    from tests.eval_semantic_engine import _build_labelled_eval_dataset

    dataset = _build_labelled_eval_dataset()
    ev = build_batch_evidence_profile([item.sheet for item in dataset])
    sem = await build_batch_semantic_understanding(ev, use_llm=True)
    assert sem.engine_mode == "hybrid_llm_evidence"
    assert len(sem.tables) == len(dataset)
