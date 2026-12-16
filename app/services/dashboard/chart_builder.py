from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any

from app.schemas.dashboard import ChartPlan, ChartType, NumberFormat, ThemeConfig


def _json_safe(val: Any) -> Any:
    if isinstance(val, Decimal):
        return float(val)
    if isinstance(val, (datetime, date)):
        return val.isoformat()
    return val


def sanitize_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Convert Decimal/date values into JSON-serializable primitives."""
    return [{k: _json_safe(v) for k, v in row.items()} for row in rows]


def format_kpi_value(
    value: Any,
    number_format: NumberFormat,
    currency_symbol: str = "$",
) -> str:
    """Format a scalar KPI metric for executive display."""
    if value is None:
        return "—"
    if isinstance(value, (Decimal, int, float)):
        num = float(value)
        if number_format == NumberFormat.CURRENCY:
            if abs(num) >= 1_000_000:
                return f"{currency_symbol}{num / 1_000_000:,.2f}M"
            return f"{currency_symbol}{num:,.2f}"
        if number_format == NumberFormat.PERCENT:
            pct = num * 100 if -1.0 <= num <= 1.0 and num != 0 else num
            return f"{pct:,.1f}%"
        if number_format == NumberFormat.INTEGER:
            return f"{int(round(num)):,}"
        return f"{num:,.2f}" if not num.is_integer() else f"{int(num):,}"
    return str(value)


def build_echarts_option(
    plan: ChartPlan,
    rows: list[dict[str, Any]],
    theme: ThemeConfig,
) -> dict[str, Any]:
    """Deterministically build an Apache ECharts option dict from ChartPlan + rows + Theme."""
    if plan.chart_type == ChartType.TABLE:
        return {}

    palette = plan.color_overrides or theme.palette
    x_col = plan.x_column
    y_cols = plan.y_columns

    legend_cfg: dict[str, Any] = {
        "show": theme.legend_position != "none",
        "textStyle": {"color": theme.text_secondary},
    }
    if theme.legend_position == "top":
        legend_cfg["top"] = 0
    else:
        legend_cfg["bottom"] = 0

    base_option: dict[str, Any] = {
        "color": palette,
        "backgroundColor": "transparent",
        "tooltip": {
            "trigger": "item" if plan.chart_type in (ChartType.PIE, ChartType.DONUT, ChartType.FUNNEL, ChartType.SCATTER) else "axis",
            "backgroundColor": theme.surface_color,
            "borderColor": theme.border_color,
            "textStyle": {"color": theme.text_primary},
        },
        "legend": legend_cfg,
        "toolbox": {
            "feature": {
                "saveAsImage": {"title": "PNG"},
                "dataView": {"title": "Data", "readOnly": True},
            },
            "iconStyle": {"borderColor": theme.text_secondary},
            "right": 8,
            "top": 0,
        },
    }

    if plan.chart_type in (ChartType.PIE, ChartType.DONUT):
        y_col = y_cols[0] if y_cols else x_col
        data = [
            {"name": str(r.get(x_col, "")), "value": r.get(y_col, 0)}
            for r in rows
        ]
        radius = ["48%", "74%"] if plan.chart_type == ChartType.DONUT else "72%"
        base_option["series"] = [
            {
                "name": plan.title,
                "type": "pie",
                "radius": radius,
                "center": ["50%", "48%"],
                "itemStyle": {"borderRadius": 6, "borderColor": theme.surface_color, "borderWidth": 2},
                "label": {"color": theme.text_secondary, "formatter": "{b}: {d}%"},
                "data": data,
            }
        ]
        return base_option

    if plan.chart_type == ChartType.FUNNEL:
        y_col = y_cols[0] if y_cols else x_col
        base_option["series"] = [
            {
                "name": plan.title,
                "type": "funnel",
                "left": "10%",
                "width": "80%",
                "label": {"color": theme.text_primary},
                "data": [{"name": str(r.get(x_col, "")), "value": r.get(y_col, 0)} for r in rows],
            }
        ]
        return base_option

    if plan.chart_type == ChartType.SCATTER and len(y_cols) >= 1:
        y_col = y_cols[0]
        base_option["grid"] = {"left": 56, "right": 24, "top": 40, "bottom": 48}
        base_option["xAxis"] = {
            "type": "value",
            "axisLabel": {"color": theme.text_secondary},
            "splitLine": {"show": theme.show_gridlines, "lineStyle": {"color": theme.border_color}},
        }
        base_option["yAxis"] = {
            "type": "value",
            "axisLabel": {"color": theme.text_secondary},
            "splitLine": {"show": theme.show_gridlines, "lineStyle": {"color": theme.border_color}},
        }
        base_option["series"] = [
            {
                "type": "scatter",
                "symbolSize": 10,
                "data": [[r.get(x_col), r.get(y_col)] for r in rows],
            }
        ]
        return base_option

    # Cartesian charts: LINE, AREA, BAR, HORIZONTAL_BAR, GROUPED_BAR, STACKED_BAR
    categories = [str(r.get(x_col, "")) for r in rows]
    is_horizontal = plan.chart_type == ChartType.HORIZONTAL_BAR

    cat_axis = {
        "type": "category",
        "data": categories,
        "axisLine": {"lineStyle": {"color": theme.border_color}},
        "axisLabel": {
            "color": theme.text_secondary,
            "width": 110,
            "overflow": "truncate",
            "rotate": 25 if (not is_horizontal and len(categories) > 8) else 0,
        },
    }
    val_axis = {
        "type": "value",
        "axisLabel": {"color": theme.text_secondary},
        "splitLine": {
            "show": theme.show_gridlines,
            "lineStyle": {"color": theme.border_color, "type": "dashed"},
        },
    }

    base_option["grid"] = {"left": 64, "right": 24, "top": 42, "bottom": 56, "containLabel": True}
    base_option["xAxis"] = val_axis if is_horizontal else cat_axis
    base_option["yAxis"] = cat_axis if is_horizontal else val_axis

    series_list: list[dict[str, Any]] = []

    if plan.series_column and plan.series_column in (rows[0] if rows else {}):
        # Pivot series_column into separate series
        distinct_x = list(dict.fromkeys(categories))
        cat_axis["data"] = distinct_x
        y_col = y_cols[0]
        series_names = list(dict.fromkeys(str(r.get(plan.series_column, "")) for r in rows))
        lookup = {
            (str(r.get(x_col, "")), str(r.get(plan.series_column, ""))): r.get(y_col, 0)
            for r in rows
        }
        echart_type = "line" if plan.chart_type in (ChartType.LINE, ChartType.AREA) else "bar"
        for s_name in series_names:
            s_cfg: dict[str, Any] = {
                "name": s_name,
                "type": echart_type,
                "data": [lookup.get((xv, s_name), 0) for xv in distinct_x],
            }
            if plan.chart_type == ChartType.STACKED_BAR:
                s_cfg["stack"] = "total"
            if echart_type == "line":
                s_cfg["smooth"] = True
            else:
                s_cfg["itemStyle"] = {"borderRadius": [4, 4, 0, 0]}
            series_list.append(s_cfg)
    else:
        echart_type = "line" if plan.chart_type in (ChartType.LINE, ChartType.AREA) else "bar"
        for y_col in y_cols:
            s_cfg = {
                "name": y_col.replace("_", " ").title(),
                "type": echart_type,
                "data": [r.get(y_col, 0) for r in rows],
            }
            if echart_type == "line":
                s_cfg["smooth"] = True
                s_cfg["symbolSize"] = 6
                if plan.chart_type == ChartType.AREA:
                    s_cfg["areaStyle"] = {"opacity": 0.22}
            else:
                if plan.chart_type == ChartType.STACKED_BAR:
                    s_cfg["stack"] = "total"
                s_cfg["itemStyle"] = {
                    "borderRadius": [0, 6, 6, 0] if is_horizontal else [6, 6, 0, 0]
                }
            series_list.append(s_cfg)

    base_option["series"] = series_list
    return base_option
