from __future__ import annotations

import io
import os
from unittest.mock import AsyncMock, patch

import pytest
from openpyxl import Workbook
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

# Ensure Settings() can initialize in test environments without a .env
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost:5432/test")
os.environ.setdefault("ANALYTICS_DATABASE_URL", "postgresql+asyncpg://test:test@localhost:5432/analytics")
os.environ.setdefault("ANALYTICS_READER_DATABASE_URL", "postgresql+asyncpg://test:test@localhost:5432/analytics")
os.environ.setdefault("GOOGLE_API_KEY", "test-key")

from app.agents.ingestion_graph import (
    build_deterministic_fallback_blueprint,
    validate_blueprint_deterministically,
)
from app.schemas.connection import ConnectionCreateRequest, DatabaseDialect
from app.schemas.ingestion import (
    ETLJobStatus,
    ForeignKeySpec,
    PIICategory,
    SchemaBlueprint,
    TableRole,
    TargetColumnSpec,
    TargetTableSpec,
)
from app.services.connections.adapters import (
    build_connect_args,
    build_connection_url,
    detect_cloud_warnings,
    get_sqlglot_dialect,
)
from app.services.connections.registry import ConnectionRegistry
from app.services.ingestion.cleaner import clean_and_profile_sheet
from app.services.ingestion.excel_parser import parse_uploaded_file
from app.services.ingestion.pipeline import job_store, run_ingestion_pipeline
from app.services.schema_inspector import inspect_database


def _build_messy_xlsx() -> bytes:
    """Create a realistic messy Excel workbook with banner, merged cells, PII, and totals."""
    wb = Workbook()
    ws = wb.active
    ws.title = "Orders_Q1"

    # Title banner + merged cell
    ws["A1"] = "ACME CORP - Q1 SALES REPORT"
    ws.merge_cells("A1:E1")
    ws.append([])  # blank row

    # True header row (row 3)
    ws.append([
        "Order ID",
        "Order Date",
        "Customer ID",
        "Customer Email",
        "Region",
        "Gross Sales ($)",
        "Discount %",
    ])

    # Data rows (with messy formats, duplicates, and functional dependency customer_id -> region)
    ws.append(["ORD-001", "2026-01-15", "C100", "alice@example.com", "North", "$1,250.50", "10%"])
    ws.append(["ORD-002", "01/20/2026", "C101", "bob@example.com", "South", "(45.00)", "0%"])
    ws.append(["ORD-003", "2026-02-05", "C100", "alice@example.com", "North", "$500.00", "N/A"])
    # Exact duplicate row
    ws.append(["ORD-003", "2026-02-05", "C100", "alice@example.com", "North", "$500.00", "N/A"])
    # Trailing footer row
    ws.append(["Grand Total", None, None, None, None, "$1,705.50", None])

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_connection_url_builders():
    pg_url = build_connection_url(
        ConnectionCreateRequest(
            name="prod_pg",
            dialect=DatabaseDialect.POSTGRESQL,
            host="db.internal",
            database="sales",
            username="reader",
            password="p@ss",
        )
    )
    assert pg_url == "postgresql+asyncpg://reader:p%40ss@db.internal:5432/sales"
    assert get_sqlglot_dialect(DatabaseDialect.MSSQL) == "tsql"
    assert get_sqlglot_dialect(DatabaseDialect.MYSQL) == "mysql"

    # Supabase pasted URI normalization + SSL + read-only enforcement + IPv6 warning
    supa_url = build_connection_url(
        ConnectionCreateRequest(
            name="supa",
            dialect=DatabaseDialect.POSTGRESQL,
            database="postgres",
            url_override="postgresql://postgres.ref:secret@db.ref.supabase.co:5432/postgres?sslmode=require",
        )
    )
    assert supa_url == "postgresql+asyncpg://postgres.ref:secret@db.ref.supabase.co:5432/postgres"
    assert len(detect_cloud_warnings(supa_url)) == 1
    cargs = build_connect_args(supa_url, DatabaseDialect.POSTGRESQL, read_only=True)
    assert cargs["ssl"] == "require"
    assert cargs["server_settings"]["default_transaction_read_only"] == "on"


@pytest.mark.asyncio
async def test_connection_registry_with_sqlite(tmp_path):
    db_file = tmp_path / "external.db"
    registry = ConnectionRegistry()

    seed_engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}")
    async with seed_engine.begin() as conn:
        await conn.execute(text("CREATE TABLE items (id INTEGER PRIMARY KEY, name TEXT)"))
    await seed_engine.dispose()

    info, test_res = await registry.register(
        ConnectionCreateRequest(
            name="local_sqlite",
            dialect=DatabaseDialect.SQLITE,
            database=str(db_file),
            allowed_schemas=["main"],
        )
    )
    assert test_res is not None and test_res.ok is True
    assert "main" in test_res.schemas

    schema = await inspect_database(
        engine=registry.get_engine(info.connection_id),
        allowed_schemas=info.allowed_schemas,
    )
    assert "items" in schema
    await registry.dispose_all()


def test_stage1_and_stage2_messy_excel_cleaning_and_zero_pii():
    xlsx_bytes = _build_messy_xlsx()
    sheets = parse_uploaded_file(xlsx_bytes, "sales_q1.xlsx")
    assert len(sheets) == 1
    parsed = sheets[0]

    assert parsed.footer_rows_stripped == 1
    assert parsed.headers[0] == "Order ID"

    df, profile, col_types = clean_and_profile_sheet(parsed)

    # Duplicate row removed -> 3 unique orders remain
    assert df.height == 3
    assert profile.duplicate_rows_removed == 1
    assert col_types["gross_sales"] == "NUMERIC(18, 4)"
    assert col_types["order_date"] == "DATE"

    # Zero-PII airgap verification
    email_col = next(c for c in profile.columns if c.column_name == "customer_email")
    assert email_col.is_pii is True
    assert email_col.pii_category == PIICategory.EMAIL
    assert email_col.sample_values_redacted == ["[REDACTED:EMAIL]"]
    assert all("example.com" not in s for s in email_col.sample_values_redacted)


def test_deterministic_blueprint_validation_catches_bad_fk():
    xlsx_bytes = _build_messy_xlsx()
    parsed = parse_uploaded_file(xlsx_bytes, "sales_q1.xlsx")[0]
    _, profile, _ = clean_and_profile_sheet(parsed)

    bad_blueprint = SchemaBlueprint(
        dataset_slug="sales",
        domain_summary="Sales",
        reasoning="Test",
        tables=[
            TargetTableSpec(
                table_name="fact_orders",
                role=TableRole.FACT,
                source_sheet_ids=[profile.sheet_id],
                primary_key=["order_id"],
                use_surrogate_key=False,
                columns=[
                    TargetColumnSpec(
                        name="order_id",
                        sql_type="TEXT",
                        nullable=False,
                        is_primary_key=True,
                        source_column="order_id",
                    )
                ],
                foreign_keys=[
                    ForeignKeySpec(
                        column="customer_id",
                        references_table="dim_missing",
                        references_column="id",
                    )
                ],
            )
        ],
    )
    issues = validate_blueprint_deterministically(bad_blueprint, [profile])
    assert any("dim_missing" in issue for issue in issues)


@pytest.mark.asyncio
async def test_end_to_end_pipeline_sqlite(tmp_path):
    db_file = tmp_path / "analytics_test.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}")

    xlsx_bytes = _build_messy_xlsx()
    csv_bytes = b"customer_id,customer_name,tier\nC100,Alice Corp,Enterprise\nC101,Bob LLC,SMB\n"

    report = job_store.create("acme_sales")
    result = await run_ingestion_pipeline(
        report.job_id,
        [("sales_q1.xlsx", xlsx_bytes), ("customers.csv", csv_bytes)],
        use_llm=False,
        target_engine=engine,
    )

    assert result.status == ETLJobStatus.COMPLETED
    assert result.sheets_processed == 2
    assert result.total_rows_loaded == 5  # 3 orders + 2 customers
    assert result.profiling_summary is not None
    assert result.profiling_summary["table_count"] == 2

    await engine.dispose()
