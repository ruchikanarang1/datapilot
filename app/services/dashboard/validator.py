from __future__ import annotations

import math
import re
from typing import Any

from app.schemas.dashboard import (
    ChartPlan,
    ChartSpec,
    ChartType,
    KPICardSpec,
    MeasureAdditivity,
    SemanticModel,
)

_SUM_CALL_RE = re.compile(r"\bSUM\s*\(\s*([a-zA-Z0-9_.]+)\s*\)", re.IGNORECASE)


def apply_chart_suitability_rules(
    plan: ChartPlan,
    rows: list[dict[str, Any]],
) -> tuple[ChartPlan, list[str]]:
    """Phase 5: Deterministically adapt chart type & sizing to actual data shape."""
    warnings: list[str] = []
    adapted = plan.model_copy(deep=True)
    row_count = len(rows)

    if adapted.chart_type in (ChartType.PIE, ChartType.DONUT) and row_count > 10:
        warnings.append(
            f"Converted '{adapted.title}' from {adapted.chart_type.value} ({row_count} categories) to horizontal_bar for readability."
        )
        adapted.chart_type = ChartType.HORIZONTAL_BAR

    if adapted.chart_type in (ChartType.LINE, ChartType.AREA) and row_count <= 1:
        warnings.append(
            f"Converted '{adapted.title}' from {adapted.chart_type.value} ({row_count} point) to bar because a trend requires >= 2 periods."
        )
        adapted.chart_type = ChartType.BAR

    if adapted.chart_type == ChartType.TABLE:
        adapted.col_span = 12
    elif adapted.chart_type in (ChartType.LINE, ChartType.AREA) and row_count > 10:
        adapted.col_span = 12

    return adapted, warnings


def validate_dashboard_analytically(
    kpis: list[KPICardSpec],
    charts: list[ChartSpec],
    semantic_model: SemanticModel | None = None,
) -> list[str]:
    """Phase 6: Numerical, semantic, and rendering validation checks."""
    issues: list[str] = []

    non_additive_cols: set[str] = set()
    if semantic_model:
        for m in semantic_model.metrics:
            if m.additivity == MeasureAdditivity.NON_ADDITIVE:
                for col in m.source_columns:
                    non_additive_cols.add(col.lower())
                    non_additive_cols.add(f"{m.source_table}.{col}".lower())

    # 1. Numerical & Semantic checks on KPIs
    for k in kpis:
        if k.value is None and not k.error:
            issues.append(f"Numerical: KPI '{k.title}' returned NULL.")
        elif isinstance(k.value, float) and (math.isnan(k.value) or math.isinf(k.value)):
            issues.append(f"Numerical: KPI '{k.title}' returned NaN/Infinity.")

        for match in _SUM_CALL_RE.finditer(k.sql_query):
            col_ref = match.group(1).lower()
            bare = col_ref.split(".")[-1]
            if col_ref in non_additive_cols or bare in non_additive_cols:
                issues.append(
                    f"Semantic: KPI '{k.title}' applies SUM() to non-additive measure '{col_ref}'."
                )

    # 2. Rendering & Semantic checks on Charts
    seen_titles: set[str] = set()
    for c in charts:
        if c.title in seen_titles:
            issues.append(f"Semantic: Duplicate chart title '{c.title}'.")
        seen_titles.add(c.title)

        if len(c.title) > 75:
            issues.append(f"Rendering: Chart title '{c.title[:30]}...' exceeds 75 chars and may clip.")

        if c.row_count == 0 and not c.error:
            issues.append(f"Rendering: Chart '{c.title}' returned 0 rows (empty chart).")

        if c.chart_type != ChartType.TABLE and not c.error and not c.echarts_option:
            issues.append(f"Rendering: Chart '{c.title}' is missing ECharts configuration.")

        for match in _SUM_CALL_RE.finditer(c.sql_query):
            col_ref = match.group(1).lower()
            bare = col_ref.split(".")[-1]
            if col_ref in non_additive_cols or bare in non_additive_cols:
                issues.append(
                    f"Semantic: Chart '{c.title}' applies SUM() to non-additive measure '{col_ref}'."
                )

    return issues
