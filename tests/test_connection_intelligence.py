from __future__ import annotations

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from app.agents.nodes import verify_sql_node
from app.schemas.canonical_table import CanonicalTable, TabularSource
from app.schemas.relationship_graph import ValidationStatusGraph
from app.services.connections.intelligence import (
    ConnectionIntelligenceStore,
    analyze_connection_intelligence,
    connection_intelligence_store,
    sample_sql_connection_tables,
)
from app.services.dashboard.service import _load_schema_context
from app.services.ingestion.excel_parser import ParsedSheet


def test_canonical_table_and_parsed_sheet_satisfy_tabular_source():
    ps = ParsedSheet(
        sheet_id="s1",
        source_file="test.xlsx",
        sheet_name="orders",
        headers=["order_id", "amount"],
        rows=[["O1", 100]],
        header_row_index=0,
    )
    ct = CanonicalTable(
        sheet_id="s2",
        source_file="sql:public",
        sheet_name="orders",
        headers=["order_id", "amount"],
        rows=[["O1", 100]],
        source_type="sql",
    )
    assert isinstance(ps, TabularSource)
    assert isinstance(ct, TabularSource)


@pytest.mark.asyncio
async def test_sql_connection_intelligence_end_to_end_and_sql_safety(tmp_path):
    db_path = tmp_path / "external_erp.db"
    persist_path = tmp_path / "app_persist.db"
    ext_engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
    persist_engine = create_async_engine(f"sqlite+aiosqlite:///{persist_path}")

    async with ext_engine.begin() as conn:
        await conn.execute(
            text(
                """
                CREATE TABLE customers (
                    customer_id TEXT PRIMARY KEY,
                    customer_name TEXT NOT NULL,
                    email TEXT
                )
                """
            )
        )
        await conn.execute(
            text(
                """
                CREATE TABLE orders (
                    order_id TEXT PRIMARY KEY,
                    customer_id TEXT NOT NULL REFERENCES customers(customer_id),
                    order_date TEXT NOT NULL,
                    order_total REAL NOT NULL
                )
                """
            )
        )
        await conn.execute(
            text(
                """
                CREATE TABLE order_lines (
                    order_id TEXT NOT NULL REFERENCES orders(order_id),
                    line_no INTEGER NOT NULL,
                    qty INTEGER NOT NULL,
                    unit_price REAL NOT NULL,
                    gross_sales REAL NOT NULL,
                    PRIMARY KEY (order_id, line_no)
                )
                """
            )
        )
        await conn.execute(
            text(
                "INSERT INTO customers VALUES "
                "('C1', 'Apex Traders', 'apex@example.com'), "
                "('C2', 'Beacon Logistics', 'beacon@example.com')"
            )
        )
        await conn.execute(
            text(
                "INSERT INTO orders VALUES "
                "('ORD-1', 'C1', '2026-01-10', 300.0), "
                "('ORD-2', 'C2', '2026-01-11', 200.0)"
            )
        )
        await conn.execute(
            text(
                "INSERT INTO order_lines VALUES "
                "('ORD-1', 1, 2, 100.0, 200.0), "
                "('ORD-1', 2, 1, 100.0, 100.0), "
                "('ORD-2', 1, 4, 50.0, 200.0)"
            )
        )

    # 1. Sample SQL connection into CanonicalTables
    sampled = await sample_sql_connection_tables(ext_engine, dialect="sqlite", allowed_schemas=("main",))
    assert {t.sheet_name for t in sampled} == {"customers", "orders", "order_lines"}
    ol_tbl = next(t for t in sampled if t.sheet_name == "order_lines")
    assert set(ol_tbl.declared_primary_key) == {"order_id", "line_no"}
    assert len(ol_tbl.declared_foreign_keys) == 1

    # 2. Run Phases 2.1-2.5 intelligence on the external SQL engine
    conn_id = "conn_test_erp"
    bundle = await analyze_connection_intelligence(
        conn_id,
        engine_override=ext_engine,
        dialect_override="sqlite",
        target_schema="main",
        workspace_id="ws_test",
        use_llm=False,
        persist_engine=persist_engine,
    )
    assert bundle.tables_sampled == 3
    assert any(
        e.validation_status == ValidationStatusGraph.VALIDATED
        and e.safe_for_downstream
        and "declared_sql_foreign_key" in e.evidence
        for e in bundle.relationship_graph.edges
    )

    # Zero-PII check: email column must be redacted in evidence profile
    cust_ev = next(s for s in bundle.evidence.sheets if s.sheet_name == "customers")
    email_ev = next(c for c in cust_ev.columns if c.column_name == "email")
    assert email_ev.is_pii is True
    assert all("example.com" not in val and "[REDACTED" in val for val, _ in email_ev.top_values_redacted)

    # 3. Persistence across store restart
    fresh_store = ConnectionIntelligenceStore()
    reloaded = await fresh_store.load(conn_id, workspace_id="ws_test", engine=persist_engine)
    assert reloaded is not None
    assert reloaded.connection_id == conn_id
    assert len(reloaded.relationship_graph.edges) == len(bundle.relationship_graph.edges)

    # 4. Dashboard schema context consumes ConnectionIntelligenceBundle
    ctx = await _load_schema_context(ext_engine, "main", connection_id=conn_id)
    assert "CANONICAL RELATIONSHIP GRAPH" in ctx

    # 5. Phase 2.4 verify_sql_node enforces semantic SQL safety on the connection_id
    bad_join = await verify_sql_node(
        {
            "connection_id": conn_id,
            "target_schema": "main",
            "sql_query": "SELECT o.order_id FROM orders o JOIN customers c ON o.order_id = c.customer_name",
        }
    )
    assert bad_join["error"] is not None

    good_join = await verify_sql_node(
        {
            "connection_id": conn_id,
            "target_schema": "main",
            "sql_query": "SELECT c.customer_name, COUNT(*) AS orders_cnt FROM orders o JOIN customers c ON o.customer_id = c.customer_id GROUP BY c.customer_name",
        }
    )
    assert good_join["error"] is None

    connection_intelligence_store._bundles.pop(conn_id, None)
    await ext_engine.dispose()
    await persist_engine.dispose()
