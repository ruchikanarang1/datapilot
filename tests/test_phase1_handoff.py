from __future__ import annotations

import os

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost:5432/test")
os.environ.setdefault("ANALYTICS_DATABASE_URL", "postgresql+asyncpg://test:test@localhost:5432/analytics")
os.environ.setdefault("ANALYTICS_READER_DATABASE_URL", "postgresql+asyncpg://test:test@localhost:5432/analytics")
os.environ.setdefault("GOOGLE_API_KEY", "test-key")

from app.services.dashboard.service import _load_schema_context


@pytest.mark.asyncio
async def test_phase1_rich_intelligence_handoff_multi_table(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'phase1.db'}")
    async with engine.begin() as conn:
        await conn.execute(
            text(
                """
                CREATE TABLE dim_customers (
                    customer_id TEXT PRIMARY KEY,
                    customer_name TEXT NOT NULL,
                    email TEXT,
                    region TEXT
                )
                """
            )
        )
        await conn.execute(
            text(
                """
                CREATE TABLE fact_orders (
                    order_id TEXT PRIMARY KEY,
                    customer_id TEXT NOT NULL,
                    order_date TEXT NOT NULL,
                    revenue REAL NOT NULL,
                    FOREIGN KEY (customer_id) REFERENCES dim_customers(customer_id)
                )
                """
            )
        )
        await conn.execute(
            text(
                """
                INSERT INTO dim_customers VALUES
                ('C1', 'Acme Corp', 'secret@acme.com', 'North'),
                ('C2', 'Globex', 'ops@globex.io', 'South')
                """
            )
        )
        await conn.execute(
            text(
                """
                INSERT INTO fact_orders VALUES
                ('O1', 'C1', '2026-01-10', 1500.0),
                ('O2', 'C2', '2026-02-15', 2200.0)
                """
            )
        )

    context = await _load_schema_context(engine, "main")

    # Verify profiling stats, relationships, and Zero-PII redaction are all present
    assert "=== DATA INTELLIGENCE & PROFILING (ZERO-PII) ===" in context
    assert "=== DISCOVERED RELATIONSHIPS & JOIN PATHS ===" in context
    assert "fact_orders" in context
    assert "dim_customers" in context
    assert "[PII REDACTED]" in context
    assert "secret@acme.com" not in context
    assert "many_to_one" in context

    await engine.dispose()
