import { ArrowRight, Database, FileSpreadsheet, Sparkles } from "lucide-react";

interface OnboardingViewProps {
  workspace: string;
  onSelectExcel: () => void;
  onSelectDatabase: () => void;
  onSkip: () => void;
}

export function OnboardingView({
  workspace,
  onSelectExcel,
  onSelectDatabase,
  onSkip,
}: OnboardingViewProps) {
  return (
    <div className="auth-page">
      <div className="onboard-wrap">
        <div className="brand-row" style={{ justifyContent: "center" }}>
          <div className="brand-mark">
            <Sparkles size={17} />
          </div>
          <span>{workspace}</span>
        </div>

        <h1 className="auth-title" style={{ fontSize: "2rem", marginTop: 18 }}>
          How would you like to start?
        </h1>
        <p className="auth-sub" style={{ marginBottom: 8 }}>
          Choose a data source to unlock automated cleaning, AI analytics, and dashboards.
        </p>

        <div className="onboard-grid">
          <button className="onboard-square" onClick={onSelectExcel}>
            <div
              className="onboard-icon"
              style={{ background: "#eef2ff", color: "#4f46e5" }}
            >
              <FileSpreadsheet size={26} />
            </div>
            <div>
              <h3 style={{ margin: "0 0 8px", fontSize: "1.22rem" }}>
                Connect Excel / CSV
              </h3>
              <p
                style={{
                  margin: 0,
                  color: "var(--text-secondary)",
                  fontSize: "0.9rem",
                  lineHeight: 1.5,
                }}
              >
                Upload messy spreadsheets. DataPilot cleans, normalizes, and models them
                into a structured database automatically.
              </p>
            </div>
            <div
              style={{
                display: "inline-flex",
                alignItems: "center",
                gap: 6,
                fontWeight: 600,
                fontSize: "0.88rem",
                color: "#4f46e5",
              }}
            >
              Upload spreadsheets <ArrowRight size={15} />
            </div>
          </button>

          <button className="onboard-square" onClick={onSelectDatabase}>
            <div
              className="onboard-icon"
              style={{ background: "#ecfdf5", color: "#059669" }}
            >
              <Database size={26} />
            </div>
            <div>
              <h3 style={{ margin: "0 0 8px", fontSize: "1.22rem" }}>
                Connect Any Database
              </h3>
              <p
                style={{
                  margin: 0,
                  color: "var(--text-secondary)",
                  fontSize: "0.9rem",
                  lineHeight: 1.5,
                }}
              >
                Link PostgreSQL, MySQL, SQL Server, SQLite, or DuckDB in read-only mode
                for live executive dashboards.
              </p>
            </div>
            <div
              style={{
                display: "inline-flex",
                alignItems: "center",
                gap: 6,
                fontWeight: 600,
                fontSize: "0.88rem",
                color: "#059669",
              }}
            >
              Link live database <ArrowRight size={15} />
            </div>
          </button>
        </div>

        <button className="skip-link" onClick={onSkip}>
          Skip for now and explore workspace
        </button>
      </div>
    </div>
  );
}
