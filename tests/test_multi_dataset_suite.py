from __future__ import annotations

import os

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost:5432/test")
os.environ.setdefault("ANALYTICS_DATABASE_URL", "postgresql+asyncpg://test:test@localhost:5432/analytics")
os.environ.setdefault("ANALYTICS_READER_DATABASE_URL", "postgresql+asyncpg://test:test@localhost:5432/analytics")
os.environ.setdefault("GOOGLE_API_KEY", "test-key")

from app.schemas.dashboard import (
    AutoDashboardRequest,
    ChartPlan,
    ChartSpec,
    ChartType,
    KPICardSpec,
    MeasureAdditivity,
    NumberFormat,
)
from app.services.dashboard.analytical_discovery import run_analytical_discovery
from app.services.dashboard.semantic_model import build_semantic_model
from app.services.dashboard.service import create_auto_dashboard
from app.services.dashboard.validator import (
    apply_chart_suitability_rules,
    validate_dashboard_analytically,
)
from app.services.schema_inspector import inspect_database


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "domain,ddl,inserts,expected_non_additive,expected_single_period",
    [
        (
            "sales",
            "CREATE TABLE sales (id TEXT PRIMARY KEY, order_date TEXT, region TEXT, revenue REAL, unit_price REAL)",
            "INSERT INTO sales VALUES ('1','2026-01-01','North',1000,50),('2','2026-02-01','South',1500,75)",
            "unit_price",
            False,
        ),
        (
            "finance",
            "CREATE TABLE gl_entries (entry_id TEXT PRIMARY KEY, period TEXT, currency TEXT, amount REAL, margin_pct REAL)",
            "INSERT INTO gl_entries VALUES ('E1','2026-Q1','USD',50000,0.42),('E2','2026-Q1','EUR',32000,0.38)",
            "margin_pct",
            False,
        ),
        (
            "hr",
            "CREATE TABLE employees (emp_id TEXT PRIMARY KEY, dept TEXT, salary REAL, attrition_rate REAL)",
            "INSERT INTO employees VALUES ('H1','Eng',120000,0.08),('H2','Sales',95000,0.14)",
            "attrition_rate",
            False,
        ),
        (
            "marketing",
            "CREATE TABLE campaigns (cid TEXT PRIMARY KEY, channel TEXT, spend REAL, ctr_pct REAL)",
            "INSERT INTO campaigns VALUES ('M1','Search',4000,3.2),('M2','Social',2500,1.9)",
            "ctr_pct",
            False,
        ),
        (
            "inventory",
            "CREATE TABLE stock (sku TEXT PRIMARY KEY, warehouse TEXT, stock_on_hand INTEGER, reorder_rate REAL)",
            "INSERT INTO stock VALUES ('S1','W1',420,0.15),('S2','W2',180,0.22)",
            "reorder_rate",
            False,
        ),
        (
            "single_period_unfamiliar",
            "CREATE TABLE tbl_x (k_id TEXT PRIMARY KEY, report_date TEXT, val_z9 REAL, cat_a TEXT)",
            "INSERT INTO tbl_x VALUES ('X1','2026-03-01',100.0,'A'),('X2','2026-03-01',NULL,'B')",
            "val_z9",
            True,
        ),
    ],
)
async def test_multi_dataset_semantic_and_discovery(
    tmp_path,
    domain,
    ddl,
    inserts,
    expected_non_additive,
    expected_single_period,
):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / f'{domain}.db'}")
    async with engine.begin() as conn:
        await conn.execute(text(ddl))
        await conn.execute(text(inserts))

    schema = await inspect_database(engine=engine, allowed_schemas=["main"])
    sem = build_semantic_model(schema)
    metric_map = {m.source_columns[0]: m for m in sem.metrics}
    assert metric_map[expected_non_additive].additivity == MeasureAdditivity.NON_ADDITIVE

    discovery = await run_analytical_discovery(engine, "main", schema, sem)
    if expected_single_period:
        assert "Only 1 reporting period" in discovery

    # Verify fallback auto-dashboard executes cleanly on every domain
    dash = await create_auto_dashboard(
        AutoDashboardRequest(target_schema="main", style_prompt="corporate light"),
        engine_override=engine,
    )
    assert len(dash.kpis) >= 1
    assert len(dash.charts) >= 1
    await engine.dispose()


def test_phase5_and_phase6_suitability_and_semantic_validation():
    # High-cardinality pie -> horizontal_bar
    pie_plan = ChartPlan(
        chart_id="c1",
        title="Sales by City",
        chart_type=ChartType.PIE,
        sql_query="SELECT city, SUM(rev) AS r FROM t GROUP BY city",
        x_column="city",
        y_columns=["r"],
    )
    many_rows = [{"city": f"City_{i}", "r": i} for i in range(15)]
    adapted, warns = apply_chart_suitability_rules(pie_plan, many_rows)
    assert adapted.chart_type == ChartType.HORIZONTAL_BAR
    assert len(warns) == 1

    # Single-point line -> bar
    line_plan = ChartPlan(
        chart_id="c2",
        title="Monthly Trend",
        chart_type=ChartType.LINE,
        sql_query="SELECT m, SUM(rev) AS r FROM t GROUP BY m",
        x_column="m",
        y_columns=["r"],
    )
    adapted_line, _ = apply_chart_suitability_rules(line_plan, [{"m": "2026-01", "r": 100}])
    assert adapted_line.chart_type == ChartType.BAR

    # Phase 6 catches SUM on non-additive unit_price
    sem = build_semantic_model(
        {"orders": {"columns": [{"name": "unit_price", "type": "REAL"}], "primary_keys": []}}
    )
    bad_kpi = KPICardSpec(
        kpi_id="k1",
        title="Bad Sum Price",
        sql_query="SELECT SUM(unit_price) AS p FROM orders",
        value_column="p",
        value=500.0,
        formatted_value="$500.00",
    )
    issues = validate_dashboard_analytically([bad_kpi], [], sem)
    assert any("non-additive measure" in i for i in issues)
