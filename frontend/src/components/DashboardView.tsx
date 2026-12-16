import { useState } from "react";
import { Download, Palette } from "lucide-react";
import { api, DashboardSpec } from "../api";
import { EChartBox } from "./EChartBox";

interface DashboardViewProps {
  dashboard: DashboardSpec;
  onUpdated: (dash: DashboardSpec) => void;
}

export function DashboardView({ dashboard, onUpdated }: DashboardViewProps) {
  const [stylePrompt, setStylePrompt] = useState("");
  const [restyling, setRestyling] = useState(false);

  const t = dashboard.theme;

  const handleRestyle = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!stylePrompt.trim()) return;
    setRestyling(true);
    try {
      const updated = await api.restyleDashboard(dashboard.dashboard_id, stylePrompt);
      onUpdated(updated);
      setStylePrompt("");
    } finally {
      setRestyling(false);
    }
  };

  return (
    <div
      className="dash-canvas"
      style={{
        background: t.background_color,
        color: t.text_primary,
        borderColor: t.border_color,
        borderRadius: t.card_radius_px,
      }}
    >
      <div className="dash-header" style={{ borderColor: t.border_color }}>
        <div>
          <h2 style={{ margin: 0 }}>{dashboard.title}</h2>
          <p style={{ margin: "4px 0 0", color: t.text_secondary, fontSize: 13 }}>
            {dashboard.description} &bull; Schema: <code>{dashboard.target_schema}</code>
          </p>
        </div>
        <div className="export-bar">
          {(["html", "excel", "powerbi", "csv", "json", "markdown"] as const).map((fmt) => (
            <a
              key={fmt}
              className="export-btn"
              href={api.exportUrl(dashboard.dashboard_id, fmt)}
              target="_blank"
              rel="noreferrer"
              style={{
                background: t.surface_color,
                color: t.text_primary,
                borderColor: t.border_color,
              }}
            >
              <Download size={14} /> {fmt === "powerbi" ? "POWER BI" : fmt.toUpperCase()}
            </a>
          ))}
        </div>
      </div>

      <form className="restyle-bar" onSubmit={handleRestyle}>
        <Palette size={16} color={t.accent_color} />
        <input
          value={stylePrompt}
          onChange={(e) => setStylePrompt(e.target.value)}
          placeholder='Restyle dashboard (e.g. "dark emerald and gold", "corporate light blue, no grid")'
          style={{
            background: t.surface_color,
            color: t.text_primary,
            borderColor: t.border_color,
          }}
        />
        <button
          type="submit"
          disabled={restyling}
          style={{ background: t.accent_color, color: "#0b1120" }}
        >
          {restyling ? "Applying..." : "Apply Style"}
        </button>
      </form>

      <div
        className="exec-summary"
        style={{
          background: t.surface_color,
          borderColor: t.border_color,
          borderLeft: `4px solid ${t.accent_color}`,
          borderRadius: t.card_radius_px,
        }}
      >
        {dashboard.executive_summary}
      </div>

      {dashboard.kpis.length > 0 && (
        <div className="kpi-grid">
          {dashboard.kpis.map((kpi, idx) => (
            <div
              key={kpi.kpi_id}
              className="kpi-card"
              style={{
                background: t.surface_color,
                borderColor: t.border_color,
                borderTop: `3px solid ${kpi.accent_color || t.palette[idx % t.palette.length]}`,
                borderRadius: t.card_radius_px,
              }}
            >
              <div className="kpi-title" style={{ color: t.text_secondary }}>
                {kpi.title}
              </div>
              <div className="kpi-val">{kpi.formatted_value}</div>
              <div className="kpi-sub" style={{ color: t.text_secondary }}>
                {kpi.subtitle}
              </div>
            </div>
          ))}
        </div>
      )}

      <div className="chart-grid">
        {dashboard.charts.map((chart) => (
          <div
            key={chart.chart_id}
            className="chart-card"
            style={{
              gridColumn: `span ${Math.min(12, Math.max(3, chart.col_span))}`,
              background: t.surface_color,
              borderColor: t.border_color,
              borderRadius: t.card_radius_px,
            }}
          >
            <div className="chart-head">
              <h4 style={{ margin: 0 }}>{chart.title}</h4>
              {chart.subtitle && (
                <span style={{ color: t.text_secondary, fontSize: 12 }}>
                  {chart.subtitle}
                </span>
              )}
            </div>

            {chart.error ? (
              <div className="error-msg">{chart.error}</div>
            ) : chart.chart_type === "table" ? (
              <div className="table-scroll">
                <table>
                  <thead>
                    <tr>
                      {chart.columns.map((c) => (
                        <th key={c} style={{ color: t.text_secondary }}>
                          {c}
                        </th>
                      ))}
                    </tr>
                  </thead>
                  <tbody>
                    {chart.rows.slice(0, 30).map((row, rIdx) => (
                      <tr key={rIdx}>
                        {chart.columns.map((c) => (
                          <td key={c}>{String(row[c] ?? "")}</td>
                        ))}
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            ) : (
              <EChartBox option={chart.echarts_option} />
            )}

            {chart.insight_note && (
              <div
                className="chart-insight"
                style={{ color: t.text_secondary, borderColor: t.border_color }}
              >
                {chart.insight_note}
              </div>
            )}
          </div>
        ))}
      </div>
    </div>
  );
}
