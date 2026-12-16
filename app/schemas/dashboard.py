from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Any

from pydantic import BaseModel, Field


class ChartType(str, Enum):
    LINE = "line"
    AREA = "area"
    BAR = "bar"
    HORIZONTAL_BAR = "horizontal_bar"
    GROUPED_BAR = "grouped_bar"
    STACKED_BAR = "stacked_bar"
    PIE = "pie"
    DONUT = "donut"
    SCATTER = "scatter"
    HEATMAP = "heatmap"
    FUNNEL = "funnel"
    TABLE = "table"


class NumberFormat(str, Enum):
    NUMBER = "number"
    CURRENCY = "currency"
    PERCENT = "percent"
    INTEGER = "integer"


class ThemeMode(str, Enum):
    DARK = "dark"
    LIGHT = "light"
    EXECUTIVE = "executive"
    EDITORIAL = "editorial"


class MeasureAdditivity(str, Enum):
    ADDITIVE = "additive"
    SEMI_ADDITIVE = "semi_additive"
    NON_ADDITIVE = "non_additive"


class MetricDefinition(BaseModel):
    """Explicit semantic specification for a measure or derived KPI."""

    metric_id: str
    name: str
    formula: str
    source_table: str
    source_columns: list[str] = Field(default_factory=list)
    additivity: MeasureAdditivity = MeasureAdditivity.ADDITIVE
    valid_aggregations: list[str] = Field(default_factory=lambda: ["SUM", "AVG", "MIN", "MAX"])
    unit: str = ""
    currency_symbol: str = ""
    is_uncertain: bool = False
    uncertainty_reason: str | None = None


class SemanticModel(BaseModel):
    """Structured semantic representation of entities, dimensions, measures, and grain."""

    entities: list[str] = Field(default_factory=list)
    dimensions: list[str] = Field(default_factory=list)
    measures: list[str] = Field(default_factory=list)
    identifiers: list[str] = Field(default_factory=list)
    table_grains: dict[str, str] = Field(default_factory=dict)
    metrics: list[MetricDefinition] = Field(default_factory=list)


class ThemeConfig(BaseModel):
    """Visual styling and color palette configuration for a dashboard."""

    name: str = "executive_dark"
    mode: ThemeMode = ThemeMode.DARK
    palette: list[str] = Field(
        default_factory=lambda: [
            "#38bdf8",
            "#818cf8",
            "#34d399",
            "#fbbf24",
            "#fb7185",
            "#a78bfa",
        ]
    )
    background_color: str = "#0b1120"
    surface_color: str = "#111827"
    border_color: str = "#1f2937"
    text_primary: str = "#f8fafc"
    text_secondary: str = "#94a3b8"
    accent_color: str = "#38bdf8"
    font_family: str = "Inter, system-ui, -apple-system, sans-serif"
    card_radius_px: int = 14
    legend_position: str = "bottom"
    show_gridlines: bool = True


class KPICardPlan(BaseModel):
    """LLM-planned KPI card specification before SQL execution."""

    kpi_id: str
    title: str
    subtitle: str = ""
    sql_query: str
    value_column: str
    number_format: NumberFormat = NumberFormat.NUMBER
    currency_symbol: str = "$"
    accent_color: str | None = None
    business_question: str = ""
    analytical_purpose: str = ""
    source_tables: list[str] = Field(default_factory=list)
    source_fields: list[str] = Field(default_factory=list)
    aggregation: str = ""
    unit: str = ""
    is_uncertain: bool = False


class KPICardSpec(KPICardPlan):
    """Executed KPI card with live value."""

    value: float | int | str | None = None
    formatted_value: str = "—"
    error: str | None = None


class ChartPlan(BaseModel):
    """LLM-planned chart specification before SQL execution."""

    chart_id: str
    title: str
    subtitle: str = ""
    chart_type: ChartType
    sql_query: str
    x_column: str
    y_columns: list[str]
    series_column: str | None = None
    number_format: NumberFormat = NumberFormat.NUMBER
    col_span: int = Field(default=6, ge=3, le=12, description="12-column grid span (6=half, 12=full)")
    color_overrides: list[str] | None = None
    insight_note: str = ""
    business_question: str = ""
    analytical_purpose: str = ""
    source_tables: list[str] = Field(default_factory=list)
    source_fields: list[str] = Field(default_factory=list)
    aggregation: str = ""
    unit: str = ""
    sorting: str = ""


class ChartSpec(ChartPlan):
    """Executed chart with query result rows and ECharts-ready option config."""

    columns: list[str] = Field(default_factory=list)
    rows: list[dict[str, Any]] = Field(default_factory=list)
    row_count: int = 0
    echarts_option: dict[str, Any] = Field(default_factory=dict)
    error: str | None = None


class DashboardPlan(BaseModel):
    """Structured output produced by the Dashboard Architect Agent."""

    title: str
    description: str
    executive_summary: str
    kpis: list[KPICardPlan] = Field(default_factory=list)
    charts: list[ChartPlan] = Field(default_factory=list)


class DashboardSpec(BaseModel):
    """Complete, rendered, and exportable dashboard object."""

    dashboard_id: str
    title: str
    description: str
    executive_summary: str
    mode: str = "auto"  # 'auto' | 'custom'
    connection_id: str | None = None
    target_schema: str = "public"
    theme: ThemeConfig = Field(default_factory=ThemeConfig)
    kpis: list[KPICardSpec] = Field(default_factory=list)
    charts: list[ChartSpec] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime
    warnings: list[str] = Field(default_factory=list)


class AutoDashboardRequest(BaseModel):
    """Request to autonomously design and build a full dashboard from a schema."""

    connection_id: str | None = None
    target_schema: str = "public"
    style_prompt: str | None = Field(
        default=None,
        description="Optional natural-language style/color preference (e.g. 'dark emerald and gold').",
    )
    focus_topic: str | None = Field(
        default=None,
        description="Optional business focus (e.g. 'Revenue & Customer Retention').",
    )


class CustomChartRequest(BaseModel):
    """Request to create a specific chart or modify/style an existing dashboard via chat."""

    prompt: str = Field(..., min_length=3)
    dashboard_id: str | None = Field(
        default=None,
        description="If provided, adds/updates chart or theme on this existing dashboard.",
    )
    connection_id: str | None = None
    target_schema: str = "public"
    style_prompt: str | None = None
