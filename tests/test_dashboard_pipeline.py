from __future__ import annotations

import io
import json
import os
import zipfile
from unittest.mock import AsyncMock, patch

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
    ChartType,
    CustomChartRequest,
    DashboardPlan,
    KPICardPlan,
    NumberFormat,
    ThemeMode,
)
from app.services.dashboard import (
    create_auto_dashboard,
    create_or_update_custom_dashboard,
    export_dashboard_csv_zip,
    export_dashboard_excel,
    export_dashboard_html,
    export_dashboard_json,
    export_dashboard_markdown,
    export_dashboard_powerbi_zip,
    resolve_theme_from_text,
)


def test_theme_engine_parses_colors_and_styles():
    emerald_gold = resolve_theme_from_text("dark emerald and gold theme")
    assert emerald_gold.mode == ThemeMode.DARK
    assert emerald_gold.palette[0] == "#10b981"
    assert "#f59e0b" in emerald_gold.palette

    custom_hex = resolve_theme_from_text("corporate light with #ff5500 and #00aa88, no grid, sharp")
    assert custom_hex.mode == ThemeMode.LIGHT
    assert custom_hex.palette[0] == "#ff5500"
    assert custom_hex.palette[1] == "#00aa88"
    assert custom_hex.show_gridlines is False
    assert custom_hex.card_radius_px == 4


async def _seed_sales_db(db_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "CREATE TABLE orders (order_id TEXT PRIMARY KEY, order_date TEXT, region TEXT, revenue REAL)"
            )
        )
        await conn.execute(
            text(
                """
                INSERT INTO orders (order_id, order_date, region, revenue) VALUES
                ('O1', '2026-01-10', 'North', 1500.0),
                ('O2', '2026-01-15', 'South', 1200.0),
                ('O3', '2026-02-02', 'North', 800.0)
                """
            )
        )
    return engine


@pytest.mark.asyncio
async def test_auto_dashboard_with_sql_repair_and_exports(tmp_path):
    engine = await _seed_sales_db(tmp_path / "sales.db")

    broken_plan = DashboardPlan(
        title="Sales Executive Dashboard",
        description="Automated BI overview",
        executive_summary="North leads revenue at $2,300 across 2 orders.",
        kpis=[
            KPICardPlan(
                kpi_id="total_rev",
                title="Total Revenue",
                sql_query="SELECT SUM(revenue) AS total_rev FROM orders",
                value_column="total_rev",
                number_format=NumberFormat.CURRENCY,
            )
        ],
        charts=[
            ChartPlan(
                chart_id="rev_by_region",
                title="Revenue by Region",
                chart_type=ChartType.BAR,
                sql_query="SELECT region, SUM(nonexistent_col) AS rev FROM orders GROUP BY region",
                x_column="region",
                y_columns=["rev"],
            )
        ],
    )

    repaired_plan = broken_plan.model_copy(deep=True)
    repaired_plan.charts[0].sql_query = (
        "SELECT region, SUM(revenue) AS rev FROM orders GROUP BY region ORDER BY rev DESC"
    )

    mock_ainvoke = AsyncMock(
        side_effect=[
            {"plan": broken_plan.model_dump()},
            {"plan": repaired_plan.model_dump()},
        ]
    )

    with patch("app.services.dashboard.service.dashboard_graph.ainvoke", mock_ainvoke):
        dash = await create_auto_dashboard(
            AutoDashboardRequest(style_prompt="dark emerald and gold"),
            engine_override=engine,
        )

    assert dash.kpis[0].formatted_value == "$3,500.00"
    assert dash.charts[0].row_count == 2
    assert dash.charts[0].error is None
    assert dash.charts[0].echarts_option["series"][0]["type"] == "bar"

    # Verify all 4 export formats
    html_out = export_dashboard_html(dash)
    assert "echarts.init" in html_out
    assert "$3,500.00" in html_out

    json_out = json.loads(export_dashboard_json(dash))
    assert json_out["dashboard_id"] == dash.dashboard_id

    md_out = export_dashboard_markdown(dash)
    assert "## Executive Summary" in md_out
    assert "Total Revenue" in md_out

    zip_bytes = export_dashboard_csv_zip(dash)
    with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
        names = set(zf.namelist())
        assert "kpis.csv" in names
        assert "rev_by_region.csv" in names

    # Verify Excel (.xlsx) export with native chart
    from openpyxl import load_workbook

    xlsx_bytes = export_dashboard_excel(dash)
    wb = load_workbook(io.BytesIO(xlsx_bytes))
    assert "Executive_Summary" in wb.sheetnames
    assert "Revenue by Region" in wb.sheetnames
    assert len(wb["Revenue by Region"]._charts) == 1
    wb.close()

    # Verify Power BI bundle (.zip) export
    pbi_bytes = export_dashboard_powerbi_zip(dash)
    with zipfile.ZipFile(io.BytesIO(pbi_bytes), "r") as zf:
        pbi_names = set(zf.namelist())
        assert "powerbi_theme.json" in pbi_names
        assert "datapilot_dashboard.pbids" in pbi_names
        assert "datapilot_queries.pq" in pbi_names
        assert "dashboard_data.xlsx" in pbi_names

    await engine.dispose()


@pytest.mark.asyncio
async def test_custom_chart_and_dashboard_update(tmp_path):
    engine = await _seed_sales_db(tmp_path / "custom.db")

    custom_plan = DashboardPlan(
        title="Regional Share",
        description="Custom chart",
        executive_summary="Regional breakdown.",
        kpis=[],
        charts=[
            ChartPlan(
                chart_id="region_donut",
                title="Revenue Share by Region",
                chart_type=ChartType.DONUT,
                sql_query="SELECT region, SUM(revenue) AS rev FROM orders GROUP BY region",
                x_column="region",
                y_columns=["rev"],
            )
        ],
    )

    with patch(
        "app.services.dashboard.service.dashboard_graph.ainvoke",
        AsyncMock(return_value={"plan": custom_plan.model_dump()}),
    ):
        dash = await create_or_update_custom_dashboard(
            CustomChartRequest(prompt="Make a donut chart of revenue by region in corporate light blue"),
            engine_override=engine,
        )

    assert dash.theme.mode == ThemeMode.LIGHT
    assert dash.charts[0].echarts_option["series"][0]["type"] == "pie"
    assert dash.charts[0].row_count == 2

    await engine.dispose()
