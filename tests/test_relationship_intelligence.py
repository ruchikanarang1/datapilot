from __future__ import annotations

import io
import os

import openpyxl
import pytest
from sqlalchemy.ext.asyncio import create_async_engine

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost:5432/test")
os.environ.setdefault("ANALYTICS_DATABASE_URL", "postgresql+asyncpg://test:test@localhost:5432/analytics")
os.environ.setdefault("ANALYTICS_READER_DATABASE_URL", "postgresql+asyncpg://test:test@localhost:5432/analytics")
os.environ.setdefault("GOOGLE_API_KEY", "test-key")

from app.schemas.ingestion import ETLJobStatus
from app.schemas.relationship_graph import (
    RelationshipCardinality,
    RelationshipType,
    ValidationStatusGraph,
)
from app.services.ingestion.evidence_profiler import build_batch_evidence_profile
from app.services.ingestion.excel_parser import ParsedSheet
from app.services.ingestion.pipeline import IngestionJobStore, job_store, run_ingestion_pipeline
from app.services.ingestion.relationship_intelligence import (
    build_canonical_relationship_graph,
    resolve_table_keys,
)
from app.services.ingestion.semantic_engine import build_batch_semantic_understanding


def _sheet(sid: str, name: str, headers: list[str], rows: list[list[object]]) -> ParsedSheet:
    return ParsedSheet(
        sheet_id=sid,
        source_file="phase22.xlsx",
        sheet_name=name,
        headers=headers,
        rows=rows,
        header_row_index=0,
    )


@pytest.mark.asyncio
async def test_221_primary_and_composite_key_intelligence():
    """2.2.1: Identifies (order_id, line_no) composite PK instead of repeating order_id."""
    ol = _sheet(
        "ol",
        "Order Lines",
        ["order_id", "line_no", "product_id", "qty"],
        [
            ["O101", "1", "P01", "2"],
            ["O101", "2", "P02", "1"],
            ["O102", "1", "P03", "5"],
            ["O102", "2", "P01", "3"],
        ],
    )
    ev = build_batch_evidence_profile([ol])
    sem = await build_batch_semantic_understanding(ev, use_llm=False)
    rks = resolve_table_keys(ev, sem)
    rk = rks["ol"]
    assert rk.is_composite is True
    assert set(rk.primary_key_columns) == {"order_id", "line_no"}
    assert rk.uniqueness_verified is True
    assert rk.null_free is True
    assert rk.is_surrogate_needed is False


@pytest.mark.asyncio
async def test_222_223_cross_name_fk_discovery_and_cardinality():
    """2.2.2 & 2.2.3: Finds cust_ref -> customer_id FK with MANY_TO_ONE cardinality; ignores coincidental measures."""
    customers = _sheet(
        "customers",
        "Customers",
        ["customer_id", "customer_name", "region"],
        [
            ["C01", "Acme Corp", "North"],
            ["C02", "Beta LLC", "South"],
            ["C03", "Gamma Inc", "North"],
            ["C04", "Delta Ltd", "West"],
        ],
    )
    orders = _sheet(
        "orders",
        "Orders",
        ["order_id", "cust_ref", "order_dt", "order_amt"],
        [
            ["O1", "C01", "2026-01-01", "$100.00"],
            ["O2", "C01", "2026-01-02", "$200.00"],
            ["O3", "C02", "2026-01-03", "$150.00"],
            ["O4", "C03", "2026-01-04", "$300.00"],
        ],
    )
    ev = build_batch_evidence_profile([customers, orders])
    sem = await build_batch_semantic_understanding(ev, use_llm=False)
    graph = build_canonical_relationship_graph(ev, sem, [customers, orders])

    fk_edges = [
        e for e in graph.edges
        if e.source_sheet == "orders" and e.target_sheet == "customers"
    ]
    assert len(fk_edges) == 1
    edge = fk_edges[0]
    assert edge.source_columns == ["cust_ref"]
    assert edge.target_columns == ["customer_id"]
    assert edge.cardinality == RelationshipCardinality.MANY_TO_ONE
    assert edge.validation_status == ValidationStatusGraph.VALIDATED
    assert edge.safe_for_downstream is True


@pytest.mark.asyncio
async def test_224_cross_table_entity_resolution_without_auto_merge():
    """2.2.4: Resolves 'ABC Traders' / 'ABC Trading Co.' / 'ABC Traders Hyderabad' & flags conflicts without merging."""
    cust_master = _sheet(
        "cm",
        "Customer Master",
        ["cust_id", "customer_name"],
        [
            ["C1", "ABC Trading Co."],
            ["C2", "Zenith Logistics Pvt Ltd"],
            ["C3", "Northstar Retail"],
        ],
    )
    orders = _sheet(
        "ord",
        "Orders",
        ["ord_id", "customer_name"],
        [
            ["O1", "ABC Traders"],
            ["O2", "Zenith Logistics"],
            ["O3", "Completely Different Co"],
        ],
    )
    payments = _sheet(
        "pay",
        "Payments",
        ["pay_id", "cust_id", "party_name"],
        [
            ["P1", "C1", "ABC Traders Hyderabad"],
            ["P2", "C3", "Northstar Retail"],
        ],
    )
    ev = build_batch_evidence_profile([cust_master, orders, payments])
    sem = await build_batch_semantic_understanding(ev, use_llm=False)
    graph = build_canonical_relationship_graph(ev, sem, [cust_master, orders, payments])

    assert len(graph.entity_matches) >= 2
    assert all(m.auto_merged is False for m in graph.entity_matches)
    assert all(m.requires_human_review is True for m in graph.entity_matches)
    assert any(
        "ABC" in m.source_display_label and "ABC" in m.target_display_label
        for m in graph.entity_matches
    )


@pytest.mark.asyncio
async def test_225_bridge_table_and_double_counting_detection():
    """2.2.5: Detects Student_Course bridge table connecting Students and Courses."""
    students = _sheet(
        "students",
        "Students",
        ["student_id", "student_name"],
        [["S1", "Alice"], ["S2", "Bob"], ["S3", "Carol"], ["S4", "Dave"]],
    )
    courses = _sheet(
        "courses",
        "Courses",
        ["course_id", "course_title"],
        [["CR1", "Math"], ["CR2", "Physics"], ["CR3", "CS"], ["CR4", "Bio"]],
    )
    enrollments = _sheet(
        "student_course",
        "Student_Course",
        ["student_id", "course_id"],
        [
            ["S1", "CR1"],
            ["S1", "CR2"],
            ["S2", "CR1"],
            ["S3", "CR3"],
            ["S4", "CR4"],
        ],
    )
    ev = build_batch_evidence_profile([students, courses, enrollments])
    sem = await build_batch_semantic_understanding(ev, use_llm=False)
    graph = build_canonical_relationship_graph(ev, sem, [students, courses, enrollments])

    assert len(graph.bridge_tables) == 1
    br = graph.bridge_tables[0]
    assert br.sheet_id == "student_course"
    assert set(br.connected_sheets) == {"students", "courses"}
    assert len(graph.double_counting_risks) >= 1
    bridge_node = next(n for n in graph.nodes if n.sheet_id == "student_course")
    assert bridge_node.is_bridge_table is True
    assert any(
        e.source_sheet == "student_course" and e.relationship_type == RelationshipType.BRIDGE_LINK and e.double_counting_risk
        for e in graph.edges
    )


@pytest.mark.asyncio
async def test_226_ten_sheet_unfamiliar_workbook_and_persistence(tmp_path):
    """End-to-end 10-sheet unfamiliar workbook through full pipeline + durable persistence."""
    wb = openpyxl.Workbook()
    wb.remove(wb.active)

    sheets_data = {
        "Customers": [
            ["cust_id", "customer_name", "tier"],
            ["C01", "Alpha Traders", "Gold"],
            ["C02", "Beta Supplies", "Silver"],
            ["C03", "Gamma Corp", "Gold"],
            ["C04", "Delta Retail", "Bronze"],
        ],
        "Products": [
            ["sku_id", "product_name", "weight"],
            ["P01", "Widget A", "1.5 kg"],
            ["P02", "Widget B", "500 g"],
            ["P03", "Widget C", "2.0 kg"],
            ["P04", "Widget D", "750 g"],
        ],
        "Warehouses": [
            ["wh_id", "city"],
            ["W01", "Mumbai"],
            ["W02", "Delhi"],
            ["W03", "Bengaluru"],
            ["W04", "Pune"],
        ],
        "Orders": [
            ["order_id", "cust_ref", "wh_code", "order_dt", "order_amt"],
            ["O101", "C01", "W01", "2026-01-01", "$250.00"],
            ["O102", "C01", "W02", "2026-01-02", "$150.00"],
            ["O103", "C02", "W01", "2026-01-03", "$400.00"],
            ["O104", "C03", "W03", "2026-01-04", "$300.00"],
        ],
        "Order_Lines": [
            ["order_id", "line_no", "prod_ref", "qty", "line_amt"],
            ["O101", "1", "P01", "2", "$100.00"],
            ["O101", "2", "P02", "1", "$150.00"],
            ["O102", "1", "P03", "3", "$150.00"],
            ["O103", "1", "P01", "4", "$400.00"],
        ],
        "Payments": [
            ["pay_id", "ord_ref", "paid_dt", "paid_amt"],
            ["PM1", "O101", "2026-01-02", "$150.00"],
            ["PM2", "O101", "2026-01-05", "$100.00"],
            ["PM3", "O102", "2026-01-03", "$150.00"],
            ["PM4", "O103", "2026-01-04", "$400.00"],
        ],
        "Shipments": [
            ["ship_id", "ord_ref", "wh_ref", "ship_dt"],
            ["SH1", "O101", "W01", "2026-01-02"],
            ["SH2", "O102", "W02", "2026-01-03"],
            ["SH3", "O103", "W01", "2026-01-04"],
            ["SH4", "O104", "W03", "2026-01-05"],
        ],
        "Returns": [
            ["ret_id", "ord_ref", "prod_ref", "ret_dt", "ret_amt"],
            ["R1", "O101", "P02", "2026-01-10", "$50.00"],
            ["R2", "O103", "P01", "2026-01-11", "$100.00"],
            ["R3", "O102", "P03", "2026-01-12", "$25.00"],
            ["R4", "O104", "P04", "2026-01-13", "$30.00"],
        ],
        "Tag_Master": [
            ["tag_id", "tag_label"],
            ["T1", "Fragile"],
            ["T2", "Heavy"],
            ["T3", "ColdChain"],
            ["T4", "Express"],
        ],
        "Product_Tags": [
            ["prod_ref", "tag_ref"],
            ["P01", "T1"],
            ["P01", "T2"],
            ["P02", "T3"],
            ["P03", "T4"],
        ],
    }

    for title, rows in sheets_data.items():
        ws = wb.create_sheet(title=title)
        for r in rows:
            ws.append(r)
    buf = io.BytesIO()
    wb.save(buf)

    analytics_db = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'ten_analytics.db'}")
    app_db = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'ten_app.db'}")

    report = job_store.create("ten_sheet_erp")
    result = await run_ingestion_pipeline(
        report.job_id,
        [("ten_sheet_erp.xlsx", buf.getvalue())],
        use_llm=False,
        target_engine=analytics_db,
    )

    assert result.status == ETLJobStatus.COMPLETED
    assert result.relationship_graph is not None
    graph = result.relationship_graph
    assert len(graph.nodes) == 10
    assert len(graph.edges) >= 5
    assert any(b.sheet_name == "Product_Tags" for b in graph.bridge_tables)
    ol_node = next(n for n in graph.nodes if n.sheet_name == "Order_Lines")
    assert ol_node.resolved_key.is_composite is True
    assert set(ol_node.resolved_key.primary_key_columns) == {"order_id", "line_no"}

    # Verify durable persistence across restart
    await job_store.persist(result, engine=app_db)
    fresh_store = IngestionJobStore()
    loaded = await fresh_store.load_persisted_jobs(engine=app_db)
    match = next((r for r in loaded if r.job_id == result.job_id), None)
    assert match is not None and match.relationship_graph is not None
    assert len(match.relationship_graph.nodes) == 10
    assert len(match.relationship_graph.bridge_tables) == len(graph.bridge_tables)

    await analytics_db.dispose()
    await app_db.dispose()


@pytest.mark.asyncio
async def test_227_hardening_composite_fk_domain_guard_coverage_and_downstream():
    """Verify all 5 Phase 2.2 hardening fixes: composite key null hole, domain guard, coverage, composite FK, downstream governance."""
    from app.services.ingestion.relationship_intelligence import format_relationship_graph_for_analytics

    # 1. Composite-key null check hole: missing column in evidence must fail null_free
    ol = _sheet(
        "ol",
        "Order Lines",
        ["order_id", "line_no", "qty"],
        [["O1", "1", "2"], ["O1", "2", "3"], ["O2", "1", "1"]],
    )
    ev_ol = build_batch_evidence_profile([ol])
    sem_ol = await build_batch_semantic_understanding(ev_ol, use_llm=False)
    ev_ol.sheets[0].columns = [c for c in ev_ol.sheets[0].columns if c.column_name != "line_no"]
    rks_missing = resolve_table_keys(ev_ol, sem_ol)
    assert rks_missing["ol"].null_free is False
    assert rks_missing["ol"].is_surrogate_needed is True

    # 2. Composite FK discovery: Returns(ord_ref, line_ref) -> Order_Lines(order_id, line_no)
    ol_full = _sheet(
        "ol",
        "Order Lines",
        ["order_id", "line_no", "amount"],
        [
            ["O1", "1", "$10.00"],
            ["O1", "2", "$20.00"],
            ["O2", "1", "$15.00"],
            ["O2", "2", "$25.00"],
        ],
    )
    returns = _sheet(
        "ret",
        "Returns",
        ["ret_id", "ord_ref", "line_ref", "reason"],
        [
            ["R1", "O1", "1", "Damaged"],
            ["R2", "O1", "1", "Partial"],
            ["R3", "O2", "2", "Wrong item"],
            ["R4", "O2", "1", "Late"],
        ],
    )
    # 3. Domain/family guard + 250-row truncation coverage
    cust = _sheet(
        "cust",
        "Customers",
        ["cid", "customer_name"],
        [[f"C{i:03d}", f"Alpha Traders {i}"] for i in range(260)],
    )
    prod = _sheet(
        "prod",
        "Products",
        ["pid", "product_name"],
        [["P001", "Alpha Traders Widget"], ["P002", "Beta Widget"]],
    )
    ev = build_batch_evidence_profile([ol_full, returns, cust, prod])
    sem = await build_batch_semantic_understanding(ev, use_llm=False)
    graph = build_canonical_relationship_graph(ev, sem, [ol_full, returns, cust, prod])

    # Composite FK edge must exist
    comp_fk = [
        e for e in graph.edges
        if e.source_sheet == "ret" and e.target_sheet == "ol" and len(e.target_columns) == 2
    ]
    assert len(comp_fk) == 1
    assert comp_fk[0].cardinality == RelationshipCardinality.MANY_TO_ONE
    assert comp_fk[0].validation_status == ValidationStatusGraph.VALIDATED

    # Products must NOT match Customers in entity resolution
    assert not any(
        {m.source_sheet, m.target_sheet} == {"cust", "prod"}
        for m in graph.entity_matches
    )
    # Coverage must report 'cust' (>250 rows) as truncated
    assert "cust" in graph.entity_resolution_coverage.sheets_truncated

    # Downstream analytics formatter must emit SAFE JOIN PATHS
    analytics_ctx = format_relationship_graph_for_analytics(graph)
    assert "SAFE JOIN PATHS (VALIDATED):" in analytics_ctx
    assert "Returns.['ord_ref', 'line_ref'] -> Order Lines.['order_id', 'line_no']" in analytics_ctx


@pytest.mark.asyncio
async def test_228_phase22_correctness_guarantees():
    """Phase 2.2 completeness: partial/null/duplicate/orphan composite FKs, secondary entity corroboration, bridge with measures, graph safety."""
    from app.services.semantic_analytics import validate_sql_against_semantics
    from app.services.semantic_validator import SemanticValidationError

    # 1. Composite FK with partial matches, null component, duplicate tuples, and orphan tuple
    ol = _sheet(
        "ol",
        "Order Lines",
        ["order_id", "line_no", "amt"],
        [["O1", "1", "$10"], ["O1", "2", "$20"], ["O2", "1", "$15"], ["O2", "2", "$25"]],
    )
    ret = _sheet(
        "ret",
        "Returns",
        ["ret_id", "ord_ref", "line_ref", "reason"],
        [
            ["R1", "O1", "1", "Damaged"],
            ["R2", "O1", "1", "Duplicate tuple"],
            ["R3", "O1", None, "Null component"],
            ["R4", "O9", "9", "Orphan tuple"],
        ],
    )
    ev1 = build_batch_evidence_profile([ol, ret])
    sem1 = await build_batch_semantic_understanding(ev1, use_llm=False)
    g1 = build_canonical_relationship_graph(ev1, sem1, [ol, ret])
    comp_edges = [e for e in g1.edges if e.source_sheet == "ret" and e.target_sheet == "ol" and len(e.target_columns) == 2]
    assert len(comp_edges) == 1
    # Null component + orphan tuple -> SPECULATIVE & blocked from ordinary SQL join
    assert comp_edges[0].validation_status == ValidationStatusGraph.SPECULATIVE
    assert comp_edges[0].safe_for_downstream is False
    with pytest.raises(SemanticValidationError, match="unsafe/blocked"):
        validate_sql_against_semantics(
            "SELECT * FROM ret JOIN ol ON ret.ord_ref = ol.order_id",
            g1,
        )

    # 2. Entity resolution with secondary corroborating attribute (city) & conflicting ID
    cm = _sheet(
        "cm",
        "Customers",
        ["cid", "customer_name", "city"],
        [["C1", "Apex Trading Co.", "Mumbai"], ["C2", "Beacon Logistics", "Delhi"]],
    )
    pay = _sheet(
        "pay",
        "Payments",
        ["pid", "cid", "party_name", "city"],
        [["P1", "C1", "Totally Different Name", "Mumbai"], ["P2", "C9", "Beacon Logistics Pvt Ltd", "Delhi"]],
    )
    ev2 = build_batch_evidence_profile([cm, pay])
    sem2 = await build_batch_semantic_understanding(ev2, use_llm=False)
    g2 = build_canonical_relationship_graph(ev2, sem2, [cm, pay])
    assert any(m.match_kind == "conflicting_duplicate" and m.source_record_key == "C1" for m in g2.entity_matches)
    assert any(
        m.match_kind == "fuzzy_attribute_match"
        and any("secondary_attribute_match:city=delhi" in s for s in m.matching_signals)
        for m in g2.entity_matches
    )

    # 3. Bridge table with extra measure ('hours_logged') and repeated pairs
    emp = _sheet("emp", "Employees", ["emp_id", "emp_name"], [["E1", "Ann"], ["E2", "Bob"], ["E3", "Cal"]])
    proj = _sheet("proj", "Projects", ["proj_id", "proj_name"], [["PR1", "Alpha"], ["PR2", "Beta"], ["PR3", "Gamma"]])
    alloc = _sheet(
        "alloc",
        "Allocations",
        ["emp_id", "proj_id", "hours_logged"],
        [["E1", "PR1", "10"], ["E1", "PR1", "12"], ["E2", "PR2", "8"], ["E3", "PR3", "15"]],
    )
    ev3 = build_batch_evidence_profile([emp, proj, alloc])
    sem3 = await build_batch_semantic_understanding(ev3, use_llm=False)
    g3 = build_canonical_relationship_graph(ev3, sem3, [emp, proj, alloc])
    assert any(b.sheet_id == "alloc" for b in g3.bridge_tables)
    assert len(g3.double_counting_risks) >= 1
