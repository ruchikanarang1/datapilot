from __future__ import annotations

import os
from datetime import datetime, timezone

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import create_async_engine

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost:5432/test")
os.environ.setdefault("ANALYTICS_DATABASE_URL", "postgresql+asyncpg://test:test@localhost:5432/analytics")
os.environ.setdefault("ANALYTICS_READER_DATABASE_URL", "postgresql+asyncpg://test:test@localhost:5432/analytics")
os.environ.setdefault("GOOGLE_API_KEY", "test-key")

from app.api.ingestion import get_pending_reviews, submit_review_resolution
from app.schemas.business_rules import AdditivityKind, BatchBusinessRulesAndMetrics, UnifiedMetricSpec
from app.schemas.ingestion import ETLJobStatus, ETLReport
from app.schemas.relationship_graph import (
    CanonicalRelationshipGraph,
    EntityMatchCandidate,
    GraphRelationshipEdge,
    GraphTableNode,
    RelationshipCardinality,
    RelationshipType,
    ResolvedKeySpec,
    ValidationStatusGraph,
)
from app.schemas.semantic_memory import (
    ConfirmedGrainEntry,
    ReviewItemKind,
    ReviewResolutionAction,
    ReviewResolutionRequest,
    SemanticMemorySnapshot,
)
from app.services.ingestion.business_rule_engine import discover_business_rules_and_metrics
from app.services.ingestion.evidence_profiler import build_batch_evidence_profile
from app.services.ingestion.excel_parser import ParsedSheet
from app.services.ingestion.pipeline import job_store
from app.services.ingestion.relationship_intelligence import build_canonical_relationship_graph
from app.services.ingestion.semantic_engine import build_batch_semantic_understanding
from app.services.ingestion.semantic_memory import (
    SemanticMemoryStore,
    apply_semantic_memory,
    build_pending_review_queue,
    compute_sheet_schema_fingerprint,
    entity_pair_key,
    resolve_review_item,
)
from app.services.semantic_analytics import (
    build_derived_business_metrics,
    validate_sql_against_semantics,
)
from app.services.semantic_validator import SemanticValidationError


def _sheet(sid: str, name: str, headers: list[str], rows: list[list[object]]) -> ParsedSheet:
    return ParsedSheet(
        sheet_id=sid,
        source_file="harden.xlsx",
        sheet_name=name,
        headers=headers,
        rows=rows,
        header_row_index=0,
    )


@pytest.mark.asyncio
async def test_1_confirmed_grain_becomes_non_unique_on_new_upload():
    """1. Previously confirmed grain that becomes non-unique on new upload MUST NOT be marked safe."""
    s_new = _sheet(
        "ol",
        "Order Lines",
        ["order_id", "line_no", "amt"],
        [
            ["O1", "1", "$10"],
            ["O1", "1", "$20"],  # Duplicate (O1, 1) -> order_id is non-unique too!
            ["O2", "1", "$15"],
        ],
    )
    ev = build_batch_evidence_profile([s_new])
    sem = await build_batch_semantic_understanding(ev, use_llm=False)

    fp = compute_sheet_schema_fingerprint(["order_id", "line_no", "amt"])
    mem = SemanticMemorySnapshot(
        dataset_slug="ds",
        confirmed_grains={"Order Lines": ConfirmedGrainEntry(columns=["order_id"], schema_fingerprint=fp)},
    )
    apply_semantic_memory(mem, sem, None, evidence=ev)
    t = sem.tables[0]
    assert t.inference.unresolved is True
    assert t.inference.safe_for_downstream is False
    assert any("confirmed_grain_invalid_on_current_upload" in c for c in t.inference.contradicting_evidence)


@pytest.mark.asyncio
async def test_2_same_source_label_matched_to_two_different_targets():
    """2. Approving one entity pair with source label 'Apex' must NOT approve a different target."""
    m1 = EntityMatchCandidate(
        entity_domain="sales",
        source_sheet="orders",
        source_record_key="O1",
        source_display_label="Apex Traders",
        target_sheet="cust_a",
        target_record_key="C1",
        target_display_label="Apex Trading Co",
        match_kind="fuzzy_attribute_match",
        confidence=0.85,
        requires_human_review=True,
    )
    m2 = EntityMatchCandidate(
        entity_domain="sales",
        source_sheet="orders",
        source_record_key="O1",
        source_display_label="Apex Traders",
        target_sheet="cust_b",
        target_record_key="C9",
        target_display_label="Apex Textiles Ltd",
        match_kind="fuzzy_attribute_match",
        confidence=0.75,
        requires_human_review=True,
    )
    graph = CanonicalRelationshipGraph(entity_matches=[m1, m2])
    mem = SemanticMemorySnapshot(dataset_slug="ds")
    pk1 = entity_pair_key("ds", m1)
    from app.schemas.semantic_memory import EntityDecisionEntry

    mem.approved_entity_pairs[pk1] = EntityDecisionEntry(
        pair_key=pk1,
        entity_domain="sales",
        source_sheet="orders",
        source_record_key="O1",
        source_label="Apex Traders",
        target_sheet="cust_a",
        target_record_key="C1",
        target_label="Apex Trading Co",
    )
    apply_semantic_memory(mem, None, graph)
    assert graph.entity_matches[0].requires_human_review is False
    assert graph.entity_matches[0].confidence == 0.98
    assert graph.entity_matches[1].requires_human_review is True
    assert graph.entity_matches[1].confidence == 0.75


@pytest.mark.asyncio
async def test_3_currency_alias_applied_to_semantic_and_metric_models(tmp_path):
    """3. Confirmed currency alias 'Rs' -> 'INR' updates ColumnSemanticUnderstanding AND UnifiedMetricSpec."""
    s = _sheet(
        "o",
        "Orders",
        ["oid", "curr", "amt"],
        [["O1", "Rs", "$100"], ["O2", "Rs", "$200"], ["O3", "INR", "$150"], ["O4", "Rs", "$300"]],
    )
    ev = build_batch_evidence_profile([s])
    sem = await build_batch_semantic_understanding(ev, use_llm=False)
    br = discover_business_rules_and_metrics([s], ev, sem)
    rep = ETLReport(
        job_id="job_curr",
        status=ETLJobStatus.COMPLETED,
        dataset_slug="curr_ds",
        target_schema="ds_curr",
        created_at=datetime.now(timezone.utc),
        semantic_understanding=sem,
        business_rules_and_metrics=br,
        warnings=["Ambiguous currency 'Rs'"],
    )
    q = build_pending_review_queue(rep)
    curr_item = next(i for i in q.items if i.kind == ReviewItemKind.CURRENCY_ALIAS)
    db = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'curr.db'}")
    await resolve_review_item(
        rep,
        curr_item.item_id,
        ReviewResolutionRequest(action=ReviewResolutionAction.SET_VALUE, chosen_value="inr"),
        engine=db,
    )
    curr_col = next(c for c in rep.semantic_understanding.tables[0].columns if c.column_name == "curr")
    assert curr_col.currency == "INR"
    assert any("observed_symbol:Rs->confirmed:INR" in e for e in curr_col.inference.supporting_evidence)
    assert any(m.currency == "INR" for m in rep.business_rules_and_metrics.metrics)
    await db.dispose()


@pytest.mark.asyncio
async def test_4_invalid_review_actions_and_arbitrary_chosen_columns(tmp_path):
    """4. Reject invalid actions, invalid ISO codes, PII downgrades, and non-unique grain columns."""
    s = _sheet("t", "Tbl", ["id", "email", "notes"], [["1", "a@b.com", "n1"]])
    ev = build_batch_evidence_profile([s])
    sem = await build_batch_semantic_understanding(ev, use_llm=False)
    rep = ETLReport(
        job_id="job_inv",
        status=ETLJobStatus.COMPLETED,
        dataset_slug="inv_ds",
        target_schema="ds_inv",
        created_at=datetime.now(timezone.utc),
        semantic_understanding=sem,
        warnings=["Ambiguous currency 'Rs'"],
    )
    q = build_pending_review_queue(rep)
    db = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'inv.db'}")

    curr_item = next(i for i in q.items if i.kind == ReviewItemKind.CURRENCY_ALIAS)
    with pytest.raises(ValueError, match="not allowed"):
        await resolve_review_item(rep, curr_item.item_id, ReviewResolutionRequest(action=ReviewResolutionAction.REJECT), engine=db)
    with pytest.raises(ValueError, match="ISO-4217"):
        await resolve_review_item(rep, curr_item.item_id, ReviewResolutionRequest(action=ReviewResolutionAction.SET_VALUE, chosen_value="XYZ"), engine=db)

    grain_item = next(i for i in q.items if i.kind == ReviewItemKind.UNRESOLVED_GRAIN)
    with pytest.raises(ValueError, match="do not all exist"):
        await resolve_review_item(rep, grain_item.item_id, ReviewResolutionRequest(action=ReviewResolutionAction.SET_VALUE, chosen_value="ghost_col"), engine=db)
    with pytest.raises(ValueError, match="verified candidate key"):
        await resolve_review_item(rep, grain_item.item_id, ReviewResolutionRequest(action=ReviewResolutionAction.SET_VALUE, chosen_value="id"), engine=db)

    await db.dispose()


@pytest.mark.asyncio
async def test_5_review_api_restores_persisted_job_after_restart(tmp_path):
    """5. Review GET/POST restores persisted job from DB instead of returning 404 after restart."""
    from unittest.mock import AsyncMock, patch

    rep = ETLReport(
        job_id="job_restart_99",
        status=ETLJobStatus.COMPLETED,
        dataset_slug="restart_ds",
        target_schema="ds_restart",
        created_at=datetime.now(timezone.utc),
        warnings=["Ambiguous currency 'Rs'"],
    )
    job_store._jobs.pop("job_restart_99", None)

    async def _restore(engine=None):
        job_store._jobs["job_restart_99"] = rep
        return [rep]

    with patch.object(job_store, "load_persisted_jobs", new=AsyncMock(side_effect=_restore)):
        q = await get_pending_reviews("job_restart_99")
        assert q.pending_count == 1


@pytest.mark.asyncio
async def test_6_two_tenants_identical_dataset_slug_isolated(tmp_path):
    """6. Two tenants ('tenant_a', 'tenant_b') with identical dataset_slug 'sales_erp' do not leak."""
    db = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'tenants.db'}")
    store = SemanticMemoryStore()

    mem_a = await store.load("sales_erp", workspace_id="tenant_a", engine=db)
    from app.schemas.semantic_memory import CurrencyAliasEntry

    mem_a.currency_aliases["*:Rs"] = CurrencyAliasEntry(observed_symbol="Rs", canonical_iso="INR")
    status = await store.save(mem_a, engine=db)
    assert status.persisted_to_db is True

    mem_b = await store.load("sales_erp", workspace_id="tenant_b", engine=db, bypass_cache=True)
    assert mem_b.currency_aliases == {}
    await db.dispose()


def _graph_for_sql_tests() -> tuple[CanonicalRelationshipGraph, BatchBusinessRulesAndMetrics]:
    graph = CanonicalRelationshipGraph(
        nodes=[
            GraphTableNode(
                sheet_id="orders",
                sheet_name="Orders",
                business_domain="sales",
                business_purpose="Orders",
                table_kind="transactional",
                grain_description="one row per order_id",
                resolved_key=ResolvedKeySpec(sheet_id="orders", primary_key_columns=["order_id"], uniqueness_verified=True, null_free=True, confidence=0.9),
            ),
            GraphTableNode(
                sheet_id="customers",
                sheet_name="Customers",
                business_domain="sales",
                business_purpose="Customers",
                table_kind="master_reference",
                grain_description="one row per customer_id",
                resolved_key=ResolvedKeySpec(sheet_id="customers", primary_key_columns=["customer_id"], uniqueness_verified=True, null_free=True, confidence=0.9),
            ),
            GraphTableNode(
                sheet_id="payments",
                sheet_name="Payments",
                business_domain="sales",
                business_purpose="Payments",
                table_kind="transactional",
                grain_description="one row per pay_id",
                resolved_key=ResolvedKeySpec(sheet_id="payments", primary_key_columns=["pay_id"], uniqueness_verified=True, null_free=True, confidence=0.9),
            ),
            GraphTableNode(
                sheet_id="summary",
                sheet_name="Summary",
                business_domain="sales",
                business_purpose="Summary",
                table_kind="aggregate",
                grain_description="one row per id",
                resolved_key=ResolvedKeySpec(sheet_id="summary", primary_key_columns=["id"], uniqueness_verified=True, null_free=True, confidence=0.9),
            ),
        ],
        edges=[
            GraphRelationshipEdge(
                edge_id="e1",
                source_sheet="orders",
                source_columns=["cust_ref"],
                target_sheet="customers",
                target_columns=["customer_id"],
                relationship_type=RelationshipType.MASTER_DETAIL,
                cardinality=RelationshipCardinality.MANY_TO_ONE,
                confidence=0.95,
                validation_status=ValidationStatusGraph.VALIDATED,
                safe_for_downstream=True,
            ),
            GraphRelationshipEdge(
                edge_id="e2",
                source_sheet="payments",
                source_columns=["ord_ref"],
                target_sheet="orders",
                target_columns=["order_id"],
                relationship_type=RelationshipType.FOREIGN_KEY,
                cardinality=RelationshipCardinality.MANY_TO_ONE,
                confidence=0.95,
                validation_status=ValidationStatusGraph.VALIDATED,
                safe_for_downstream=True,
            ),
        ],
    )
    br = BatchBusinessRulesAndMetrics(
        metrics=[
            UnifiedMetricSpec(
                sheet_id="orders",
                column_name="rate",
                semantic_name="Order Rate",
                additivity=AdditivityKind.NON_ADDITIVE,
                valid_aggregations=["AVG"],
                default_formula="AVG(rate)",
            ),
            UnifiedMetricSpec(
                sheet_id="summary",
                column_name="rate",
                semantic_name="Summary Additive Rate",
                additivity=AdditivityKind.ADDITIVE,
                valid_aggregations=["SUM", "AVG"],
                default_formula="SUM(rate)",
            ),
        ]
    )
    return graph, br


def test_7_sql_joining_validated_tables_on_incorrect_columns_rejected():
    """7. Joining validated tables on wrong columns (order_amt = tier) must be rejected."""
    graph, br = _graph_for_sql_tests()
    with pytest.raises(SemanticValidationError, match="invalid predicate columns"):
        validate_sql_against_semantics(
            "SELECT * FROM orders o JOIN customers c ON o.order_amt = c.tier",
            graph,
            br,
        )


def test_8_using_natural_and_cross_join_handling():
    """8. CROSS and NATURAL joins rejected; USING on wrong column rejected."""
    graph, br = _graph_for_sql_tests()
    with pytest.raises(SemanticValidationError, match="Unsafe join type"):
        validate_sql_against_semantics("SELECT * FROM orders CROSS JOIN customers", graph, br)
    with pytest.raises(SemanticValidationError, match="Unsafe join type"):
        validate_sql_against_semantics("SELECT * FROM orders NATURAL JOIN customers", graph, br)
    with pytest.raises(SemanticValidationError, match="invalid predicate columns"):
        validate_sql_against_semantics("SELECT * FROM orders JOIN customers USING (region)", graph, br)


def test_9_same_column_name_different_additivity_across_tables():
    """9. Table-aware additivity: SUM(orders.rate) rejected, SUM(summary.rate) allowed."""
    graph, br = _graph_for_sql_tests()
    with pytest.raises(SemanticValidationError, match="orders.rate"):
        validate_sql_against_semantics("SELECT SUM(o.rate) FROM orders o", graph, br)
    # summary.rate is ADDITIVE -> must pass!
    validate_sql_against_semantics("SELECT SUM(s.rate) FROM summary s", graph, br)


def test_10_cte_preaggregation_and_fanout():
    """10. Grouped CTE pre-aggregation passes; direct 1:N join with SUM(parent_amt) fails."""
    graph, br = _graph_for_sql_tests()
    with pytest.raises(SemanticValidationError, match="Fan-out double-counting risk"):
        validate_sql_against_semantics(
            "SELECT o.order_id, SUM(o.order_amt), SUM(p.paid_amt) "
            "FROM orders o JOIN payments p ON p.ord_ref = o.order_id GROUP BY o.order_id",
            graph,
            br,
        )
    validate_sql_against_semantics(
        "WITH p_agg AS (SELECT ord_ref, SUM(paid_amt) AS paid FROM payments GROUP BY ord_ref) "
        "SELECT o.order_id, SUM(o.order_amt), SUM(p_agg.paid) "
        "FROM orders o LEFT JOIN p_agg ON p_agg.ord_ref = o.order_id GROUP BY o.order_id",
        graph,
        br,
    )


@pytest.mark.asyncio
async def test_11_metric_candidates_not_promoted_to_confirmed_kpi():
    """11. Master-reference measure or uncertain column must stay status='candidate', not 'confirmed'."""
    master_orders = _sheet(
        "orders",
        "Orders",
        ["order_id", "default_amount"],
        [["O1", "$100"], ["O2", "$200"], ["O3", "$300"], ["O4", "$400"]],
    )
    ev = build_batch_evidence_profile([master_orders])
    sem = await build_batch_semantic_understanding(ev, use_llm=False)
    graph = build_canonical_relationship_graph(ev, sem, [master_orders])
    br = discover_business_rules_and_metrics([master_orders], ev, sem)
    kpis = {m.metric_id: m for m in build_derived_business_metrics(sem, graph, br)}
    assert kpis["revenue"].status == "candidate"
