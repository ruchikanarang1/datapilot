from __future__ import annotations

import os
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import create_async_engine

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost:5432/test")
os.environ.setdefault("ANALYTICS_DATABASE_URL", "postgresql+asyncpg://test:test@localhost:5432/analytics")
os.environ.setdefault("ANALYTICS_READER_DATABASE_URL", "postgresql+asyncpg://test:test@localhost:5432/analytics")
os.environ.setdefault("GOOGLE_API_KEY", "test-key")

from app.schemas.business_rules import AdditivityKind, RuleCategory
from app.schemas.dashboard import MeasureAdditivity
from app.schemas.ingestion import ETLJobStatus
from app.services.dashboard.semantic_model import build_semantic_model
from app.services.ingestion.business_rule_engine import discover_business_rules_and_metrics
from app.services.ingestion.evidence_profiler import build_batch_evidence_profile
from app.services.ingestion.excel_parser import ParsedSheet
from app.services.ingestion.pipeline import IngestionJobStore, job_store, run_ingestion_pipeline
from app.services.ingestion.semantic_engine import build_batch_semantic_understanding


def _sheet(sid: str, name: str, headers: list[str], rows: list[list[object]]) -> ParsedSheet:
    return ParsedSheet(
        sheet_id=sid,
        source_file="phase23.xlsx",
        sheet_name=name,
        headers=headers,
        rows=rows,
        header_row_index=0,
    )


@pytest.mark.asyncio
async def test_231_arithmetic_invariants_and_opaque_rate_non_additive():
    """Discovers gross ≈ qty * opaque_rate, net ≈ gross * (1 - disc), flags mismatch, marks opaque_rate NON_ADDITIVE."""
    s = _sheet(
        "ol",
        "Line Items",
        ["line_id", "ord_dt", "qty", "col_x", "gross", "disc", "net"],
        [
            ["L1", "2026-01-01", "2", "$10.50", "$21.00", "10%", "$18.90"],
            ["L2", "2026-01-02", "4", "$15.25", "$61.00", "20%", "$48.80"],
            ["L3", "2026-01-03", "3", "$20.50", "$61.50", "0%", "$61.50"],
            ["L4", "2026-01-04", "5", "$12.10", "$60.50", "10%", "$54.45"],
            # Row 4 (index 4): net mismatch ($80.00 instead of $81.00)
            ["L5", "2026-01-05", "6", "$15.00", "$90.00", "10%", "$80.00"],
        ],
    )
    ev = build_batch_evidence_profile([s])
    sem = await build_batch_semantic_understanding(ev, use_llm=False)
    res = discover_business_rules_and_metrics([s], ev, sem)

    exprs = {r.expression: r for r in res.discovered_rules}
    assert "gross ≈ qty * col_x" in exprs
    assert exprs["gross ≈ qty * col_x"].validation_status == "verified"

    assert "net ≈ gross * (1 - disc)" in exprs
    net_rule = exprs["net ≈ gross * (1 - disc)"]
    assert net_rule.validation_status == "partial_mismatch"
    assert 4 in net_rule.violation_row_indices

    # Even though 'col_x' has an opaque name, Phase 2.3 detects it as a unit rate factor -> NON_ADDITIVE
    metric_map = {m.column_name: m for m in res.metrics}
    assert metric_map["col_x"].additivity == AdditivityKind.NON_ADDITIVE
    assert metric_map["col_x"].valid_aggregations == ["AVG", "MIN", "MAX"]
    assert metric_map["gross"].additivity == AdditivityKind.ADDITIVE
    assert metric_map["disc"].additivity == AdditivityKind.NON_ADDITIVE

    # Unification with dashboard build_semantic_model()
    mock_sql_schema = {
        "line_items": {
            "primary_keys": ["line_id"],
            "columns": [
                {"name": "line_id", "type": "TEXT"},
                {"name": "col_x", "type": "NUMERIC"},
                {"name": "gross", "type": "NUMERIC"},
            ],
        }
    }
    dash_sem = build_semantic_model(mock_sql_schema, precomputed_metrics=res.metrics)
    dash_map = {m.source_columns[0]: m for m in dash_sem.metrics}
    assert dash_map["col_x"].additivity == MeasureAdditivity.NON_ADDITIVE
    assert dash_map["col_x"].is_uncertain is False
    assert dash_map["gross"].additivity == MeasureAdditivity.ADDITIVE


@pytest.mark.asyncio
async def test_232_temporal_ordering_and_sign_constraints():
    """Discovers ship_dt >= order_dt and flags inverted date + rare negative price without overwriting."""
    s = _sheet(
        "ship",
        "Shipments",
        ["sid", "order_dt", "ship_dt", "freight_cost"],
        [
            ["S1", "2026-01-01", "2026-01-03", "$25.00"],
            ["S2", "2026-01-02", "2026-01-04", "$30.00"],
            ["S3", "2026-01-05", "2026-01-06", "$40.00"],
            ["S4", "2026-01-10", "2026-01-08", "-15.00"],  # Inverted date AND negative cost
            ["S5", "2026-01-11", "2026-01-13", "$50.00"],
        ],
    )
    ev = build_batch_evidence_profile([s])
    sem = await build_batch_semantic_understanding(ev, use_llm=False)
    res = discover_business_rules_and_metrics([s], ev, sem)

    temp = [r for r in res.discovered_rules if r.rule_category == RuleCategory.TEMPORAL_ORDERING]
    assert len(temp) == 1
    assert temp[0].expression == "ship_dt >= order_dt"
    assert temp[0].violation_row_indices == [3]

    sign = [r for r in res.discovered_rules if r.rule_category == RuleCategory.SIGN_CONSTRAINT]
    assert len(sign) == 1
    assert sign[0].expression == "freight_cost >= 0"
    assert sign[0].violation_row_indices == [3]


@pytest.mark.asyncio
async def test_233_snapshot_table_semi_additive_and_real_workbook_persistence(tmp_path):
    """Snapshot table gets SEMI_ADDITIVE; messy_erp_seed.xlsx populates & persists business_rules_and_metrics."""
    snap = _sheet(
        "snap",
        "Daily Stock",
        ["snap_dt", "sku_id", "bal_units"],
        [
            ["2026-01-01", "SKU-1", "100"],
            ["2026-01-01", "SKU-2", "50"],
            ["2026-01-02", "SKU-1", "90"],
            ["2026-01-02", "SKU-2", "45"],
        ],
    )
    ev = build_batch_evidence_profile([snap])
    sem = await build_batch_semantic_understanding(ev, use_llm=False)
    res = discover_business_rules_and_metrics([snap], ev, sem)
    assert res.metrics[0].additivity == AdditivityKind.SEMI_ADDITIVE

    # End-to-end messy_erp_seed.xlsx + persistence
    seed_bytes = Path("data/messy_erp_seed.xlsx").read_bytes()
    analytics_db = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'br_analytics.db'}")
    app_db = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'br_app.db'}")

    report = job_store.create("messy_br")
    result = await run_ingestion_pipeline(
        report.job_id,
        [("messy_erp_seed.xlsx", seed_bytes)],
        use_llm=False,
        target_engine=analytics_db,
    )
    assert result.status == ETLJobStatus.COMPLETED
    assert result.business_rules_and_metrics is not None
    assert len(result.business_rules_and_metrics.metrics) > 0
    assert any(e.stage == "business_rules" for e in result.events)

    await job_store.persist(result, engine=app_db)
    fresh = IngestionJobStore()
    loaded = await fresh.load_persisted_jobs(engine=app_db)
    match = next(r for r in loaded if r.job_id == result.job_id)
    assert match.business_rules_and_metrics is not None
    assert len(match.business_rules_and_metrics.metrics) == len(result.business_rules_and_metrics.metrics)

    await analytics_db.dispose()
    await app_db.dispose()
