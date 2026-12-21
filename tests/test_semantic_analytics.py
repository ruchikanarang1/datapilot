from __future__ import annotations

import os

import pytest

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost:5432/test")
os.environ.setdefault("ANALYTICS_DATABASE_URL", "postgresql+asyncpg://test:test@localhost:5432/analytics")
os.environ.setdefault("ANALYTICS_READER_DATABASE_URL", "postgresql+asyncpg://test:test@localhost:5432/analytics")
os.environ.setdefault("GOOGLE_API_KEY", "test-key")

from app.services.ingestion.business_rule_engine import discover_business_rules_and_metrics
from app.services.ingestion.evidence_profiler import build_batch_evidence_profile
from app.services.ingestion.excel_parser import ParsedSheet
from app.services.ingestion.relationship_intelligence import build_canonical_relationship_graph
from app.services.ingestion.semantic_engine import build_batch_semantic_understanding
from app.services.semantic_analytics import (
    build_derived_business_metrics,
    plan_grain_and_fanout,
    select_join_path,
    validate_sql_against_semantics,
)
from app.services.semantic_validator import SemanticValidationError


def _sheet(sid: str, name: str, headers: list[str], rows: list[list[object]]) -> ParsedSheet:
    return ParsedSheet(
        sheet_id=sid,
        source_file="analytics.xlsx",
        sheet_name=name,
        headers=headers,
        rows=rows,
        header_row_index=0,
    )


@pytest.mark.asyncio
async def test_semantic_analytics_registry_join_fanout_grain_and_sql_validator():
    """Verify Items 1-5: Metric Registry, Join Path Selection, Fan-out Protection, Grain Plan, Semantic SQL Validation."""
    customers = _sheet(
        "customers",
        "Customers",
        ["customer_id", "customer_name"],
        [["C1", "Acme"], ["C2", "Beta"], ["C3", "Gamma"], ["C4", "Delta"]],
    )
    orders = _sheet(
        "orders",
        "Orders",
        ["order_id", "cust_ref", "order_dt", "order_amt", "order_cost"],
        [
            ["O1", "C1", "2026-01-01", "$200.00", "$120.00"],
            ["O2", "C1", "2026-01-02", "$300.00", "$180.00"],
            ["O3", "C2", "2026-01-03", "$150.00", "$90.00"],
            ["O4", "C3", "2026-01-04", "$400.00", "$240.00"],
        ],
    )
    order_lines = _sheet(
        "order_lines",
        "Order Lines",
        ["order_id", "line_no", "qty", "unit_price", "net_sales"],
        [
            ["O1", "1", "2", "$50.50", "$101.00"],
            ["O1", "2", "1", "$99.00", "$99.00"],
            ["O2", "1", "3", "$100.00", "$300.00"],
            ["O3", "1", "2", "$75.00", "$150.00"],
        ],
    )
    payments = _sheet(
        "payments",
        "Payments",
        ["pay_id", "ord_ref", "paid_amt"],
        [
            ["P1", "O1", "$100.00"],
            ["P2", "O1", "$100.00"],
            ["P3", "O2", "$150.00"],
            ["P4", "O3", "$150.00"],
        ],
    )
    returns = _sheet(
        "returns",
        "Returns",
        ["ret_id", "ord_ref", "ret_amt"],
        [
            ["R1", "O1", "$50.00"],
            ["R2", "O3", "$25.00"],
            ["R3", "O2", "$30.00"],
            ["R4", "O4", "$40.00"],
        ],
    )

    sheets = [customers, orders, order_lines, payments, returns]
    ev = build_batch_evidence_profile(sheets)
    sem = await build_batch_semantic_understanding(ev, use_llm=False)
    graph = build_canonical_relationship_graph(ev, sem, sheets)
    br = discover_business_rules_and_metrics(sheets, ev, sem)

    # 1. Business Metric Registry
    kpis = {m.metric_id: m for m in build_derived_business_metrics(sem, graph, br)}
    assert {"revenue", "order_count", "outstanding_payments", "return_rate"}.issubset(kpis.keys())
    assert kpis["outstanding_payments"].requires_pre_aggregation is True

    # 2. Join Path Selection (Customers <-> Payments goes through Orders via VALIDATED edges)
    jp = select_join_path(graph, ["customers", "payments"])
    assert jp.reachable is True
    assert len(jp.join_steps) == 2

    # 3 & 4. Grain-Aware SQL Plan & Fan-Out Protection
    gplan = plan_grain_and_fanout("Show revenue and payments per customer", sem, graph, ["customers", "orders", "payments"])
    assert gplan.target_grain == "customer"
    assert "payments" in gplan.pre_aggregate_tables

    # 5a. Reject SUM on NON_ADDITIVE unit_price
    with pytest.raises(SemanticValidationError, match="non_additive"):
        validate_sql_against_semantics("SELECT SUM(unit_price) FROM order_lines", graph, br)

    # 5b. Reject direct un-aggregated fan-out SUM(orders.order_amt) when joined to 1:N payments
    with pytest.raises(SemanticValidationError, match="Fan-out double-counting risk"):
        validate_sql_against_semantics(
            "SELECT o.cust_ref, SUM(o.order_amt), SUM(p.paid_amt) "
            "FROM orders o JOIN payments p ON p.ord_ref = o.order_id GROUP BY o.cust_ref",
            graph,
            br,
        )

    # 5c. Allow safe CTE pre-aggregated query!
    validate_sql_against_semantics(
        "WITH pay_agg AS (SELECT ord_ref, SUM(paid_amt) AS paid FROM payments GROUP BY ord_ref) "
        "SELECT o.cust_ref, SUM(o.order_amt), SUM(COALESCE(pa.paid, 0)) "
        "FROM orders o LEFT JOIN pay_agg pa ON pa.ord_ref = o.order_id GROUP BY o.cust_ref",
        graph,
        br,
    )
