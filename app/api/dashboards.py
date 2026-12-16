from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel

from app.schemas.dashboard import (
    AutoDashboardRequest,
    ChartPlan,
    CustomChartRequest,
    DashboardSpec,
)
from app.services.dashboard import (
    build_echarts_option,
    create_auto_dashboard,
    create_or_update_custom_dashboard,
    dashboard_store,
    export_dashboard_csv_zip,
    export_dashboard_excel,
    export_dashboard_html,
    export_dashboard_json,
    export_dashboard_markdown,
    export_dashboard_powerbi_zip,
    resolve_theme_from_text,
)

router = APIRouter(prefix="/dashboards", tags=["Dashboards"])


class ThemeUpdateRequest(BaseModel):
    style_prompt: str


@router.post("/auto", response_model=DashboardSpec)
async def generate_auto_dashboard(payload: AutoDashboardRequest):
    """Mode 1: Autonomously design and build a full KPI + Chart dashboard."""
    try:
        return await create_auto_dashboard(payload)
    except (ValueError, KeyError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/custom", response_model=DashboardSpec)
async def generate_custom_chart(payload: CustomChartRequest):
    """Mode 2: Build a specific chart or update/style an existing dashboard via chat."""
    try:
        return await create_or_update_custom_dashboard(payload)
    except (ValueError, KeyError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.patch("/{dashboard_id}/theme", response_model=DashboardSpec)
async def restyle_dashboard(dashboard_id: str, payload: ThemeUpdateRequest):
    """Instantly restyle an existing dashboard's colors/theme without re-running SQL."""
    dash = dashboard_store.get(dashboard_id)
    if dash is None:
        await dashboard_store.load_persisted()
        dash = dashboard_store.get(dashboard_id)
    if dash is None:
        raise HTTPException(status_code=404, detail=f"Unknown dashboard_id: {dashboard_id}")

    theme = resolve_theme_from_text(payload.style_prompt, base=dash.theme)
    for idx, kpi in enumerate(dash.kpis):
        kpi.accent_color = theme.palette[idx % len(theme.palette)]
    for chart in dash.charts:
        c_plan = ChartPlan(
            **chart.model_dump(exclude={"columns", "rows", "row_count", "echarts_option", "error"})
        )
        chart.echarts_option = build_echarts_option(c_plan, chart.rows, theme)

    dash.theme = theme
    dash.updated_at = datetime.now(timezone.utc)
    dashboard_store.save(dash)
    await dashboard_store.persist(dash)
    return dash


@router.get("", response_model=list[DashboardSpec])
async def list_dashboards():
    """List all generated dashboards (persisted across restarts)."""
    return await dashboard_store.load_persisted()


@router.get("/{dashboard_id}", response_model=DashboardSpec)
async def get_dashboard(dashboard_id: str):
    """Retrieve a dashboard specification and its live data."""
    dash = dashboard_store.get(dashboard_id)
    if dash is None:
        await dashboard_store.load_persisted()
        dash = dashboard_store.get(dashboard_id)
    if dash is None:
        raise HTTPException(status_code=404, detail=f"Unknown dashboard_id: {dashboard_id}")
    return dash


@router.get("/{dashboard_id}/export/{fmt}")
async def export_dashboard(dashboard_id: str, fmt: str):
    """Export any dashboard as interactive HTML, JSON, CSV ZIP, or Markdown."""
    dash = dashboard_store.get(dashboard_id)
    if dash is None:
        await dashboard_store.load_persisted()
        dash = dashboard_store.get(dashboard_id)
    if dash is None:
        raise HTTPException(status_code=404, detail=f"Unknown dashboard_id: {dashboard_id}")

    fmt_lower = fmt.lower()
    if fmt_lower == "html":
        content = export_dashboard_html(dash)
        return Response(
            content=content,
            media_type="text/html; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{dashboard_id}.html"'},
        )
    if fmt_lower == "json":
        return Response(
            content=export_dashboard_json(dash),
            media_type="application/json",
            headers={"Content-Disposition": f'attachment; filename="{dashboard_id}.json"'},
        )
    if fmt_lower == "csv":
        return Response(
            content=export_dashboard_csv_zip(dash),
            media_type="application/zip",
            headers={"Content-Disposition": f'attachment; filename="{dashboard_id}_data.zip"'},
        )
    if fmt_lower in ("md", "markdown"):
        return Response(
            content=export_dashboard_markdown(dash),
            media_type="text/markdown; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{dashboard_id}.md"'},
        )
    if fmt_lower in ("excel", "xlsx"):
        return Response(
            content=export_dashboard_excel(dash),
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f'attachment; filename="{dashboard_id}.xlsx"'},
        )
    if fmt_lower in ("powerbi", "pbi"):
        return Response(
            content=export_dashboard_powerbi_zip(dash),
            media_type="application/zip",
            headers={"Content-Disposition": f'attachment; filename="{dashboard_id}_powerbi.zip"'},
        )

    raise HTTPException(
        status_code=400,
        detail=f"Unsupported export format '{fmt}'. Use: html, json, csv, markdown, excel, powerbi.",
    )
