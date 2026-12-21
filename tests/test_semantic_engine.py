from __future__ import annotations

import json
import os
from unittest.mock import AsyncMock, patch

import pytest

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost:5432/test")
os.environ.setdefault("ANALYTICS_DATABASE_URL", "postgresql+asyncpg://test:test@localhost:5432/analytics")
os.environ.setdefault("ANALYTICS_READER_DATABASE_URL", "postgresql+asyncpg://test:test@localhost:5432/analytics")
os.environ.setdefault("GOOGLE_API_KEY", "test-key")

from app.schemas.semantic_understanding import BusinessRole, TableKind
from app.services.ingestion.evidence_profiler import build_batch_evidence_profile
from app.services.ingestion.excel_parser import ParsedSheet
from app.services.ingestion.semantic_engine import build_batch_semantic_understanding


def _sheet(sheet_id: str, name: str, headers: list[str], rows: list[list[object]]) -> ParsedSheet:
    return ParsedSheet(
        sheet_id=sheet_id,
        source_file="unfamiliar.xlsx",
        sheet_name=name,
        headers=headers,
        rows=rows,
        header_row_index=0,
    )


@pytest.mark.asyncio
async def test_1_order_lines_composite_grain_not_duplicate():
    """1. Order-lines table where order IDs repeat but composite keys identify rows."""
    s = _sheet(
        "ol",
        "Line Items",
        ["Ord No", "Line", "Sku", "Qty", "Rate", "Inv Dt"],
        [
            ["ORD-101", "1", "SKU-A", "2", "$25.00", "2026-01-10"],
            ["ORD-101", "2", "SKU-B", "1", "$40.00", "2026-01-10"],
            ["ORD-102", "1", "SKU-A", "5", "$25.00", "2026-01-11"],
            ["ORD-102", "2", "SKU-C", "3", "$15.00", "2026-01-11"],
        ],
    )
    ev = build_batch_evidence_profile([s])
    sem = await build_batch_semantic_understanding(ev, use_llm=False)
    t = sem.tables[0]
    assert t.primary_grain.is_composite is True
    assert set(t.primary_grain.key_columns) == {"ord_no", "line"}
    assert t.table_kind == TableKind.TRANSACTIONAL
    assert t.inference.unresolved is False


@pytest.mark.asyncio
async def test_2_customer_master_with_ambiguous_column_names():
    """2. Customer master table with opaque/ambiguous column names inferred from values."""
    s = _sheet(
        "cust",
        "Directory",
        ["c1", "c2", "c3", "c4"],
        [
            ["C-001", "Acme Ltd", "VIP", "2026-01-01"],
            ["C-002", "Beta Corp", "Standard", "2026-01-02"],
            ["C-003", "Gamma LLC", "VIP", "2026-01-03"],
            ["C-004", "Delta Inc", "Standard", "2026-01-04"],
        ],
    )
    ev = build_batch_evidence_profile([s])
    sem = await build_batch_semantic_understanding(ev, use_llm=False)
    t = sem.tables[0]
    cmap = {c.column_name: c for c in t.columns}
    assert cmap["c1"].business_role == BusinessRole.IDENTIFIER
    assert cmap["c3"].business_role == BusinessRole.CATEGORY
    assert cmap["c4"].business_role == BusinessRole.TIMESTAMP
    assert t.primary_grain.key_columns == ["c1"]


@pytest.mark.asyncio
async def test_3_product_table_with_embedded_units():
    """3. Product table with units embedded in values ('250 mg', '500 ml')."""
    s = _sheet(
        "prod",
        "Catalog",
        ["item_code", "dosage_spec", "shelf_life_flag"],
        [
            ["IT-10", "250 mg", "Active"],
            ["IT-11", "500 mg", "Active"],
            ["IT-12", "100 mg", "Inactive"],
            ["IT-13", "750 mg", "Active"],
        ],
    )
    ev = build_batch_evidence_profile([s])
    sem = await build_batch_semantic_understanding(ev, use_llm=False)
    cmap = {c.column_name: c for c in sem.tables[0].columns}
    assert cmap["dosage_spec"].business_role == BusinessRole.MEASURE
    assert cmap["dosage_spec"].unit == "mg"
    assert cmap["shelf_life_flag"].business_role == BusinessRole.STATUS


@pytest.mark.asyncio
async def test_4_payments_multiple_per_order_master_detail():
    """4. Payments table with multiple payments per order + Orders master reference."""
    orders = _sheet(
        "orders",
        "Orders",
        ["order_id", "customer_tier"],
        [["O1", "Gold"], ["O2", "Silver"], ["O3", "Gold"], ["O4", "Bronze"]],
    )
    payments = _sheet(
        "payments",
        "Payments",
        ["pay_id", "order_ref", "paid_amt", "paid_dt"],
        [
            ["PM-1", "O1", "$100.00", "2026-02-01"],
            ["PM-2", "O1", "$50.00", "2026-02-03"],
            ["PM-3", "O2", "$200.00", "2026-02-04"],
            ["PM-4", "O3", "$75.00", "2026-02-05"],
        ],
    )
    ev = build_batch_evidence_profile([orders, payments])
    sem = await build_batch_semantic_understanding(ev, use_llm=False)
    pm_table = next(t for t in sem.tables if t.sheet_id == "payments")
    pm_cols = {c.column_name: c for c in pm_table.columns}
    assert pm_table.primary_grain.key_columns == ["pay_id"]
    assert pm_cols["order_ref"].business_role == BusinessRole.FOREIGN_KEY
    assert pm_cols["order_ref"].key_participation == "foreign_key_candidate"
    assert any(
        l.source_sheet == "payments" and l.target_sheet == "orders"
        and l.link_kind in ("foreign_key_reference", "master_detail")
        for l in sem.cross_table_links
    )


@pytest.mark.asyncio
async def test_5_conflicting_column_interpretations_across_tables():
    """5. Two related tables with conflicting column interpretations for same column name."""
    s1 = _sheet(
        "t1",
        "Ledger A",
        ["rec_id", "val_field"],
        [["R1", "$100.00"], ["R2", "$200.00"], ["R3", "$300.00"], ["R4", "$400.00"]],
    )
    s2 = _sheet(
        "t2",
        "Ledger B",
        ["rec_id", "val_field"],
        [["B1", "15%"], ["B2", "20%"], ["B3", "10%"], ["B4", "5%"]],
    )
    ev = build_batch_evidence_profile([s1, s2])
    sem = await build_batch_semantic_understanding(ev, use_llm=False)
    assert any(l.link_kind == "conflicting_interpretation" for l in sem.cross_table_links)


@pytest.mark.asyncio
async def test_6_insufficient_evidence_triggers_grain_abstention():
    """6. Table with insufficient evidence explicitly marks grain as unresolved."""
    s = _sheet(
        "tiny",
        "Unknown Tab",
        ["col_x", "col_y"],
        [["note only", None]],
    )
    ev = build_batch_evidence_profile([s])
    sem = await build_batch_semantic_understanding(ev, use_llm=False)
    t = sem.tables[0]
    assert t.primary_grain.grain_description == "unresolved"
    assert t.inference.unresolved is True
    assert t.inference.safe_for_downstream is False
    assert any(p.decision_source == "abstained" for p in sem.provenance)


@pytest.mark.asyncio
async def test_7_misleading_column_names_caught_by_value_evidence():
    """7. Misleading column names ('unit_price' has dates, 'order_date' has quantities) are flagged."""
    s = _sheet(
        "mislead",
        "Mixed Sheet",
        ["row_key", "unit_price", "order_date"],
        [
            ["K1", "2026-01-01", "10"],
            ["K2", "2026-01-02", "25"],
            ["K3", "2026-01-03", "14"],
            ["K4", "2026-01-04", "30"],
        ],
    )
    ev = build_batch_evidence_profile([s])
    sem = await build_batch_semantic_understanding(ev, use_llm=False)
    cmap = {c.column_name: c for c in sem.tables[0].columns}
    # Value evidence must win over misleading names, with contradiction recorded
    assert cmap["unit_price"].business_role == BusinessRole.TIMESTAMP
    assert cmap["unit_price"].is_ambiguous is True
    assert any("column_name" in c for c in cmap["unit_price"].inference.contradicting_evidence)
    assert cmap["order_date"].business_role == BusinessRole.MEASURE
    assert cmap["order_date"].is_ambiguous is True


@pytest.mark.asyncio
async def test_8_pii_redacted_before_llm_processing():
    """8. Verify zero raw PII is ever sent in the LLM payload during semantic understanding."""
    s = _sheet(
        "pii_sheet",
        "Contacts",
        ["cid", "email", "notes"],
        [
            ["C1", "secret.person@acme.org", "Call +1-415-555-0199 asap"],
            ["C2", "vip.user@acme.org", "SSN 123-45-6789 on file"],
            ["C3", "third@acme.org", "Normal note"],
        ],
    )
    ev = build_batch_evidence_profile([s])
    captured_payloads: list[str] = []

    async def _fake_ainvoke(messages):
        captured_payloads.append(json.dumps([m.content for m in messages]))
        raise RuntimeError("stop_after_capture")

    with patch("app.services.ingestion.semantic_engine._semantic_llm") as mock_llm:
        mock_llm.ainvoke = AsyncMock(side_effect=_fake_ainvoke)
        sem = await build_batch_semantic_understanding(ev, use_llm=True)

    assert len(captured_payloads) == 1
    sent = captured_payloads[0]
    assert "secret.person@acme.org" not in sent
    assert "555-0199" not in sent
    assert "123-45-6789" not in sent
    cmap = {c.column_name: c for c in sem.tables[0].columns}
    assert cmap["email"].business_role == BusinessRole.PII


@pytest.mark.asyncio
async def test_9_llm_incomplete_contradictory_and_hallucinated_output_handled():
    """Validate LLM path: incomplete, hallucinated, and 0.99-confidence contradictory LLM claims cannot override evidence."""
    from app.services.ingestion.semantic_engine import (
        _LLMBatchProposal,
        _LLMColumnProposal,
        _LLMTableProposal,
    )

    s1 = _sheet(
        "s1",
        "Mixed",
        ["id", "unit_price", "email", "notes"],
        [
            ["K1", "2026-01-01", "a@b.com", "ok"],
            ["K2", "2026-01-02", "c@d.com", "ok2"],
            ["K3", "2026-01-03", "e@f.com", "ok3"],
            ["K4", "2026-01-04", "g@h.com", "ok4"],
        ],
    )
    s2 = _sheet("s2", "Extra", ["eid"], [["E1"], ["E2"]])
    ev = build_batch_evidence_profile([s1, s2])

    bad_llm_output = _LLMBatchProposal(
        tables=[
            _LLMTableProposal(
                sheet_id="s1",
                business_purpose="Sales",
                business_domain="retail",
                row_representation="1 row per sale",
                table_kind=TableKind.TRANSACTIONAL,
                grain_description="one row per id",
                llm_confidence=0.99,
                # Incomplete (omits 'id' and 'notes') + contradictory 0.99 claims!
                columns=[
                    _LLMColumnProposal(
                        column_name="unit_price",
                        semantic_name="Unit Price",
                        description="Monetary price",
                        business_role=BusinessRole.MEASURE,
                        semantic_type="monetary_amount",
                        llm_confidence=0.99,
                    ),
                    _LLMColumnProposal(
                        column_name="email",
                        semantic_name="Category",
                        description="Not PII",
                        business_role=BusinessRole.CATEGORY,
                        semantic_type="category",
                        llm_confidence=0.99,
                    ),
                ],
            ),
            # Hallucinated sheet_id
            _LLMTableProposal(
                sheet_id="ghost_sheet",
                business_purpose="Ghost",
                business_domain="none",
                row_representation="none",
                table_kind=TableKind.UNKNOWN,
                grain_description="none",
                llm_confidence=0.99,
                columns=[],
            ),
        ]
    )

    with patch("app.services.ingestion.semantic_engine._semantic_llm") as mock_llm:
        mock_llm.ainvoke = AsyncMock(return_value=bad_llm_output)
        sem = await build_batch_semantic_understanding(ev, use_llm=True)

    assert sem.engine_mode == "hybrid_llm_evidence"
    assert {t.sheet_id for t in sem.tables} == {"s1", "s2"}  # ghost_sheet ignored, s2 still covered
    s1_cols = {c.column_name: c for c in sem.tables[0].columns}
    assert set(s1_cols.keys()) == {"id", "unit_price", "email", "notes"}  # incomplete LLM still covered
    assert s1_cols["unit_price"].business_role == BusinessRole.TIMESTAMP
    assert s1_cols["unit_price"].inference.calibrated_confidence < 0.70
    assert s1_cols["unit_price"].is_ambiguous is True
    assert s1_cols["email"].business_role == BusinessRole.PII
    assert s1_cols["email"].inference.calibrated_confidence < 0.80


@pytest.mark.asyncio
async def test_10_real_messy_erp_workbook_end_to_end_and_persistence(tmp_path):
    """Real end-to-end test on data/messy_erp_seed.xlsx + durable SQLite persistence across restart."""
    from pathlib import Path

    from sqlalchemy.ext.asyncio import create_async_engine

    from app.schemas.ingestion import ETLJobStatus
    from app.services.ingestion.pipeline import IngestionJobStore, job_store, run_ingestion_pipeline

    seed_path = Path("data/messy_erp_seed.xlsx")
    assert seed_path.exists(), "data/messy_erp_seed.xlsx must exist"
    xlsx_bytes = seed_path.read_bytes()

    analytics_db = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'erp_analytics.db'}")
    app_db = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'erp_app.db'}")

    report = job_store.create("messy_erp_seed")
    result = await run_ingestion_pipeline(
        report.job_id,
        [("messy_erp_seed.xlsx", xlsx_bytes)],
        use_llm=False,
        target_engine=analytics_db,
    )

    assert result.status == ETLJobStatus.COMPLETED
    assert result.semantic_understanding is not None
    sem = result.semantic_understanding
    assert len(sem.tables) >= 3
    assert len(sem.provenance) > 0
    assert any(e.stage == "semantic_understanding" for e in result.events)
    assert any("Rs" in w or "ambiguous" in w.lower() or "review" in w.lower() for w in result.warnings)

    # Verify durable persistence across simulated server restart
    await job_store.persist(result, engine=app_db)
    fresh_store = IngestionJobStore()
    loaded = await fresh_store.load_persisted_jobs(engine=app_db)
    match = next((r for r in loaded if r.job_id == result.job_id), None)
    assert match is not None
    assert match.semantic_understanding is not None
    assert match.semantic_understanding.semantic_version == sem.semantic_version
    assert len(match.semantic_understanding.tables) == len(sem.tables)
    assert [t.primary_grain.grain_description for t in match.semantic_understanding.tables] == [
        t.primary_grain.grain_description for t in sem.tables
    ]

    await analytics_db.dispose()
    await app_db.dispose()
