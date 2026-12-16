from __future__ import annotations

import csv
import html
import io
import json
import re
import zipfile

from openpyxl import Workbook
from openpyxl.chart import AreaChart, BarChart, LineChart, PieChart, Reference
from openpyxl.styles import Alignment, Font, PatternFill

from app.schemas.dashboard import ChartType, DashboardSpec


def export_dashboard_json(dashboard: DashboardSpec) -> str:
    """Export the full DashboardSpec (theme, KPIs, charts, data, ECharts options) as JSON."""
    return dashboard.model_dump_json(indent=2)


def export_dashboard_markdown(dashboard: DashboardSpec) -> str:
    """Export an executive Markdown report containing KPIs and chart data tables."""
    lines: list[str] = [
        f"# {dashboard.title}",
        "",
        f"*{dashboard.description}*",
        "",
        "## Executive Summary",
        dashboard.executive_summary,
        "",
        "## Key Performance Indicators",
        "| Metric | Value | Notes |",
        "| :--- | ---: | :--- |",
    ]
    for kpi in dashboard.kpis:
        lines.append(f"| {kpi.title} | **{kpi.formatted_value}** | {kpi.subtitle} |")

    lines.append("")
    for chart in dashboard.charts:
        lines.append(f"## {chart.title}")
        if chart.subtitle:
            lines.append(f"*{chart.subtitle}*")
        if chart.insight_note:
            lines.append(f"> {chart.insight_note}")
        lines.append("")
        if chart.columns and chart.rows:
            lines.append("| " + " | ".join(chart.columns) + " |")
            lines.append("| " + " | ".join("---" for _ in chart.columns) + " |")
            for row in chart.rows[:25]:
                vals = [str(row.get(c, "")) for c in chart.columns]
                lines.append("| " + " | ".join(vals) + " |")
        else:
            lines.append("_No data returned._")
        lines.append("")

    return "\n".join(lines)


def export_dashboard_csv_zip(dashboard: DashboardSpec) -> bytes:
    """Export KPIs and every chart's dataset as CSV files bundled into a ZIP archive."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        # 1. KPIs summary CSV
        kpi_io = io.StringIO()
        writer = csv.writer(kpi_io)
        writer.writerow(["kpi_id", "title", "value", "formatted_value", "subtitle"])
        for kpi in dashboard.kpis:
            writer.writerow([kpi.kpi_id, kpi.title, kpi.value, kpi.formatted_value, kpi.subtitle])
        zf.writestr("kpis.csv", kpi_io.getvalue())

        # 2. One CSV per chart
        for chart in dashboard.charts:
            chart_io = io.StringIO()
            c_writer = csv.writer(chart_io)
            if chart.columns:
                c_writer.writerow(chart.columns)
                for row in chart.rows:
                    c_writer.writerow([row.get(col, "") for col in chart.columns])
            zf.writestr(f"{chart.chart_id}.csv", chart_io.getvalue())

    return buf.getvalue()


def _safe_sheet_title(raw: str, used: set[str]) -> str:
    cleaned = re.sub(r"[\\/*?:\[\]]", "_", raw).strip() or "Sheet"
    cleaned = cleaned[:28]
    candidate = cleaned
    idx = 1
    while candidate in used:
        candidate = f"{cleaned[:24]}_{idx}"
        idx += 1
    used.add(candidate)
    return candidate


def export_dashboard_excel(dashboard: DashboardSpec) -> bytes:
    """Export the dashboard as a styled .xlsx workbook with native Excel charts."""
    wb = Workbook()
    used_sheets: set[str] = set()

    # 1. Executive Summary + KPIs sheet
    ws_summary = wb.active
    ws_summary.title = _safe_sheet_title("Executive_Summary", used_sheets)

    accent_hex = dashboard.theme.accent_color.lstrip("#")
    header_fill = PatternFill(start_color=accent_hex, end_color=accent_hex, fill_type="solid")
    header_font = Font(bold=True, color="FFFFFF", size=11)

    ws_summary["A1"] = dashboard.title
    ws_summary["A1"].font = Font(bold=True, size=16)
    ws_summary["A2"] = dashboard.description
    ws_summary["A3"] = dashboard.executive_summary
    ws_summary["A3"].alignment = Alignment(wrap_text=True, vertical="top")
    ws_summary.row_dimensions[1].height = 24
    ws_summary.row_dimensions[3].height = 48

    ws_summary["A5"] = "KPI Metric"
    ws_summary["B5"] = "Value"
    ws_summary["C5"] = "Notes"
    for cell_ref in ("A5", "B5", "C5"):
        ws_summary[cell_ref].fill = header_fill
        ws_summary[cell_ref].font = header_font

    for idx, kpi in enumerate(dashboard.kpis, start=6):
        ws_summary[f"A{idx}"] = kpi.title
        ws_summary[f"B{idx}"] = kpi.formatted_value
        ws_summary[f"C{idx}"] = kpi.subtitle

    ws_summary.column_dimensions["A"].width = 32
    ws_summary.column_dimensions["B"].width = 20
    ws_summary.column_dimensions["C"].width = 48

    # 2. One sheet per chart with data table + native Excel chart
    for chart in dashboard.charts:
        ws = wb.create_sheet(title=_safe_sheet_title(chart.title, used_sheets))
        ws.freeze_panes = "A2"

        if not chart.columns:
            ws["A1"] = chart.error or "No data returned."
            continue

        ws.append(chart.columns)
        for col_idx in range(1, len(chart.columns) + 1):
            cell = ws.cell(row=1, column=col_idx)
            cell.fill = header_fill
            cell.font = header_font

        for row in chart.rows:
            ws.append([row.get(c) for c in chart.columns])

        for col_idx, col_name in enumerate(chart.columns, start=1):
            col_letter = ws.cell(row=1, column=col_idx).column_letter
            ws.column_dimensions[col_letter].width = max(14, min(36, len(str(col_name)) + 6))

        # Attach native Excel chart if there is data and >= 2 columns
        if chart.rows and len(chart.columns) >= 2 and chart.chart_type != ChartType.TABLE:
            max_row = len(chart.rows) + 1
            if chart.chart_type in (ChartType.LINE,):
                xl_chart = LineChart()
            elif chart.chart_type == ChartType.AREA:
                xl_chart = AreaChart()
            elif chart.chart_type in (ChartType.PIE, ChartType.DONUT):
                xl_chart = PieChart()
            else:
                xl_chart = BarChart()
                if chart.chart_type == ChartType.HORIZONTAL_BAR:
                    xl_chart.type = "bar"

            xl_chart.title = chart.title
            data_ref = Reference(ws, min_col=2, min_row=1, max_col=len(chart.columns), max_row=max_row)
            cats_ref = Reference(ws, min_col=1, min_row=2, max_row=max_row)
            xl_chart.add_data(data_ref, titles_from_data=True)
            xl_chart.set_categories(cats_ref)
            xl_chart.width = 18
            xl_chart.height = 11
            ws.add_chart(xl_chart, f"{ws.cell(row=1, column=len(chart.columns) + 2).column_letter}2")

    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def export_dashboard_powerbi_zip(dashboard: DashboardSpec) -> bytes:
    """Export a Power BI ready bundle: Theme JSON, Power Query M queries, .pbids, and Excel data."""
    t = dashboard.theme

    # 1. Official Power BI Custom Theme JSON
    pbi_theme = {
        "name": f"DataPilot - {t.name}",
        "dataColors": t.palette,
        "background": t.background_color,
        "foreground": t.text_primary,
        "tableAccent": t.accent_color,
        "visualStyles": {
            "*": {
                "*": {
                    "background": [{"color": {"solid": {"color": t.surface_color}}}],
                    "border": [{"show": True, "color": {"solid": {"color": t.border_color}}}],
                }
            }
        },
    }

    # 2. Power Query M script containing all KPI + Chart SQL queries
    pq_lines = [
        "// DataPilot Power Query M Script",
        f"// Dashboard: {dashboard.title}",
        f"// Target Schema: {dashboard.target_schema}",
        "",
    ]
    for kpi in dashboard.kpis:
        pq_lines.append(f"// KPI: {kpi.title}")
        pq_lines.append(f"// SQL: {kpi.sql_query}")
        pq_lines.append("")
    for chart in dashboard.charts:
        pq_lines.append(f"// Chart: {chart.title} ({chart.chart_type.value})")
        pq_lines.append(f"// SQL: {chart.sql_query}")
        pq_lines.append("")

    # 3. Official .pbids connection descriptor
    pbids = {
        "version": "0.1",
        "connections": [
            {
                "details": {
                    "protocol": "postgresql",
                    "address": {"server": "localhost:5433", "database": "company_analytics"},
                },
                "options": {},
                "mode": "Import",
            }
        ],
    }

    readme = (
        f"# Power BI Import Guide — {dashboard.title}\n\n"
        "1. Open Power BI Desktop.\n"
        "2. Load data via **Get Data -> Excel** using `dashboard_data.xlsx` (instant offline import) "
        "or open `datapilot_dashboard.pbids` to connect live to your database.\n"
        "3. Apply your exact DataPilot colors via **View -> Themes -> Browse for themes** and select `powerbi_theme.json`.\n"
        "4. Reference `datapilot_queries.pq` for the exact SQL queries behind every KPI and chart.\n"
    )

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("powerbi_theme.json", json.dumps(pbi_theme, indent=2))
        zf.writestr("datapilot_dashboard.pbids", json.dumps(pbids, indent=2))
        zf.writestr("datapilot_queries.pq", "\n".join(pq_lines))
        zf.writestr("dashboard_data.xlsx", export_dashboard_excel(dashboard))
        zf.writestr("README_POWERBI.md", readme)

    return buf.getvalue()


def _render_table_html(columns: list[str], rows: list[dict]) -> str:
    if not columns:
        return "<p class='muted'>No data available.</p>"
    ths = "".join(f"<th>{html.escape(str(c))}</th>" for c in columns)
    trs = []
    for r in rows[:50]:
        tds = "".join(f"<td>{html.escape(str(r.get(c, '')))}</td>" for c in columns)
        trs.append(f"<tr>{tds}</tr>")
    return f"<div class='table-wrap'><table><thead><tr>{ths}</tr></thead><tbody>{''.join(trs)}</tbody></table></div>"


def export_dashboard_html(dashboard: DashboardSpec) -> str:
    """Export a self-contained, interactive Apache ECharts HTML5 dashboard."""
    t = dashboard.theme

    kpi_cards_html = []
    for idx, kpi in enumerate(dashboard.kpis):
        accent = kpi.accent_color or t.palette[idx % len(t.palette)]
        kpi_cards_html.append(
            f"""
            <div class="kpi-card" style="border-top: 3px solid {html.escape(accent)};">
              <div class="kpi-title">{html.escape(kpi.title)}</div>
              <div class="kpi-value">{html.escape(kpi.formatted_value)}</div>
              <div class="kpi-sub">{html.escape(kpi.subtitle)}</div>
            </div>
            """
        )

    chart_cards_html = []
    chart_init_scripts = []

    for chart in dashboard.charts:
        dom_id = f"chart_{html.escape(chart.chart_id)}"
        span = max(3, min(12, chart.col_span))
        if chart.chart_type == ChartType.TABLE:
            body_html = _render_table_html(chart.columns, chart.rows)
        elif chart.error:
            body_html = f"<div class='error-box'>{html.escape(chart.error)}</div>"
        else:
            body_html = f'<div id="{dom_id}" class="chart-canvas"></div>'
            option_json = json.dumps(chart.echarts_option)
            chart_init_scripts.append(
                f"""
                (function() {{
                  var el = document.getElementById("{dom_id}");
                  if (!el) return;
                  var chart = echarts.init(el);
                  chart.setOption({option_json});
                  window.addEventListener("resize", function() {{ chart.resize(); }});
                }})();
                """
            )

        insight_html = (
            f'<div class="chart-insight">{html.escape(chart.insight_note)}</div>'
            if chart.insight_note
            else ""
        )
        chart_cards_html.append(
            f"""
            <div class="chart-card" style="grid-column: span {span};">
              <div class="chart-header">
                <div>
                  <h3 class="chart-title">{html.escape(chart.title)}</h3>
                  <div class="chart-sub">{html.escape(chart.subtitle)}</div>
                </div>
              </div>
              {body_html}
              {insight_html}
            </div>
            """
        )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>{html.escape(dashboard.title)} — DataPilot</title>
  <script src="https://cdn.jsdelivr.net/npm/echarts@5.5.1/dist/echarts.min.js"></script>
  <style>
    :root {{
      --bg: {t.background_color};
      --surface: {t.surface_color};
      --border: {t.border_color};
      --text: {t.text_primary};
      --muted: {t.text_secondary};
      --accent: {t.accent_color};
      --radius: {t.card_radius_px}px;
      --font: {t.font_family};
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      padding: 28px;
      background: var(--bg);
      color: var(--text);
      font-family: var(--font);
      line-height: 1.5;
    }}
    .container {{ max-width: 1440px; margin: 0 auto; }}
    .header {{
      display: flex;
      justify-content: space-between;
      align-items: flex-start;
      gap: 16px;
      margin-bottom: 24px;
      padding-bottom: 18px;
      border-bottom: 1px solid var(--border);
    }}
    .title {{ margin: 0 0 6px 0; font-size: 1.85rem; font-weight: 700; letter-spacing: -0.02em; }}
    .desc {{ margin: 0; color: var(--muted); font-size: 0.95rem; }}
    .badge {{
      background: var(--surface);
      border: 1px solid var(--border);
      padding: 6px 12px;
      border-radius: 999px;
      font-size: 0.78rem;
      color: var(--accent);
      white-space: nowrap;
    }}
    .summary {{
      background: var(--surface);
      border: 1px solid var(--border);
      border-left: 4px solid var(--accent);
      border-radius: var(--radius);
      padding: 14px 18px;
      margin-bottom: 22px;
      font-size: 0.94rem;
    }}
    .kpi-grid {{
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(210px, 1fr));
      gap: 16px;
      margin-bottom: 22px;
    }}
    .kpi-card {{
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: var(--radius);
      padding: 16px 18px;
    }}
    .kpi-title {{ color: var(--muted); font-size: 0.82rem; text-transform: uppercase; letter-spacing: 0.04em; }}
    .kpi-value {{ font-size: 1.8rem; font-weight: 700; margin: 6px 0 4px 0; }}
    .kpi-sub {{ color: var(--muted); font-size: 0.8rem; }}
    .chart-grid {{
      display: grid;
      grid-template-columns: repeat(12, 1fr);
      gap: 18px;
    }}
    .chart-card {{
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: var(--radius);
      padding: 18px;
      display: flex;
      flex-direction: column;
    }}
    .chart-title {{ margin: 0; font-size: 1.05rem; font-weight: 600; }}
    .chart-sub {{ color: var(--muted); font-size: 0.82rem; margin-top: 2px; margin-bottom: 10px; }}
    .chart-canvas {{ width: 100%; height: 340px; }}
    .chart-insight {{
      margin-top: 10px;
      padding-top: 10px;
      border-top: 1px solid var(--border);
      font-size: 0.83rem;
      color: var(--muted);
    }}
    .table-wrap {{ overflow-x: auto; max-height: 340px; }}
    table {{ width: 100%; border-collapse: collapse; font-size: 0.85rem; }}
    th, td {{ text-align: left; padding: 8px 10px; border-bottom: 1px solid var(--border); }}
    th {{ color: var(--muted); font-weight: 600; position: sticky; top: 0; background: var(--surface); }}
    .error-box {{ color: #fb7185; font-size: 0.85rem; padding: 12px; border: 1px dashed #fb7185; border-radius: 8px; }}
    @media (max-width: 900px) {{
      .chart-card {{ grid-column: span 12 !important; }}
    }}
    @media print {{
      body {{ padding: 10px; }}
      .chart-card, .kpi-card {{ break-inside: avoid; }}
    }}
  </style>
</head>
<body>
  <div class="container">
    <div class="header">
      <div>
        <h1 class="title">{html.escape(dashboard.title)}</h1>
        <p class="desc">{html.escape(dashboard.description)}</p>
      </div>
      <div class="badge">DataPilot &bull; {html.escape(dashboard.theme.name)}</div>
    </div>
    <div class="summary">{html.escape(dashboard.executive_summary)}</div>
    <div class="kpi-grid">
      {''.join(kpi_cards_html)}
    </div>
    <div class="chart-grid">
      {''.join(chart_cards_html)}
    </div>
  </div>
  <script>
    {''.join(chart_init_scripts)}
  </script>
</body>
</html>"""
