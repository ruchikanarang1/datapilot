import { useEffect, useState } from "react";
import {
  ArrowRight,
  BarChart3,
  Bell,
  Building2,
  Clock,
  Database,
  FileSpreadsheet,
  FileText,
  Home,
  LayoutGrid,
  LogOut,
  Paperclip,
  Plus,
  Send,
  Sparkles,
  Trash2,
} from "lucide-react";
import {
  api,
  ConnectionCreatePayload,
  ConnectionInfo,
  DashboardSpec,
  ETLReport,
} from "./api";
import { ChatSidebar } from "./components/ChatSidebar";
import { DashboardView } from "./components/DashboardView";
import { DataPrepStudio } from "./components/DataPrepStudio";
import { GoogleDriveConnector } from "./components/GoogleDriveConnector";
import { LoginView, UserSession } from "./components/LoginView";
import { OnboardingView } from "./components/OnboardingView";

type NavTab =
  | "home"
  | "ask"
  | "sources"
  | "prep"
  | "dashboards"
  | "reports"
  | "history";

export function App() {
  const [user, setUser] = useState<UserSession | null>(null);
  const [authChecked, setAuthChecked] = useState(false);
  const [onboarded, setOnboarded] = useState<boolean>(
    () => localStorage.getItem("datapilot_onboarded") === "true"
  );
  const [tab, setTab] = useState<NavTab>(
    () => (localStorage.getItem("datapilot_tab") as NavTab) || "home"
  );

  useEffect(() => {
    localStorage.setItem("datapilot_onboarded", String(onboarded));
  }, [onboarded]);

  useEffect(() => {
    localStorage.setItem("datapilot_tab", tab);
  }, [tab]);

  const [connections, setConnections] = useState<ConnectionInfo[]>([]);
  const [jobs, setJobs] = useState<ETLReport[]>([]);
  const [dashboards, setDashboards] = useState<DashboardSpec[]>([]);
  const [selectedDashId, setSelectedDashId] = useState<string | null>(
    () => localStorage.getItem("datapilot_selected_dash_id")
  );

  useEffect(() => {
    if (selectedDashId) {
      localStorage.setItem("datapilot_selected_dash_id", selectedDashId);
    }
  }, [selectedDashId]);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);

  // Target selection
  const [selectedConnId, setSelectedConnId] = useState<string>("");
  const [targetSchema, setTargetSchema] = useState<string>("public");
  const [autoStyle, setAutoStyle] = useState<string>("corporate light");
  const [generatingAuto, setGeneratingAuto] = useState(false);

  // Connection form
  const [connUrlInput, setConnUrlInput] = useState("");
  const [supabaseHint, setSupabaseHint] = useState<string | null>(null);
  const [showManualFields, setShowManualFields] = useState(false);
  const [showReadOnlySql, setShowReadOnlySql] = useState(false);
  const [copiedSql, setCopiedSql] = useState(false);
  const [connForm, setConnForm] = useState<ConnectionCreatePayload>({
    name: "",
    dialect: "postgresql",
    host: "",
    port: undefined,
    database: "",
    username: "",
    password: "",
    read_only: true,
    allowed_schemas: ["public"],
  });

  const READ_ONLY_SQL = `CREATE USER datapilot_readonly WITH PASSWORD 'pick_a_strong_password';
GRANT USAGE ON SCHEMA public TO datapilot_readonly;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO datapilot_readonly;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO datapilot_readonly;`;

  const handlePasteConnectionUrl = (raw: string) => {
    setConnUrlInput(raw);
    setSupabaseHint(null);
    const trimmed = raw.trim();
    if (!trimmed) {
      setConnForm((prev) => ({ ...prev, url_override: undefined }));
      return;
    }
    try {
      const parsed = new URL(trimmed);
      const scheme = parsed.protocol.replace(":", "").toLowerCase();
      let dialect: ConnectionCreatePayload["dialect"] = "postgresql";
      if (scheme.startsWith("mysql")) dialect = "mysql";
      else if (scheme.startsWith("mssql")) dialect = "mssql";
      else if (scheme.startsWith("sqlite")) dialect = "sqlite";

      const host = parsed.hostname || "";
      if (host.startsWith("db.") && host.endsWith(".supabase.co")) {
        setSupabaseHint(
          "Heads up: db.*.supabase.co uses IPv6 by default. If it fails on IPv4 networks, use Supabase's Session Pooler URI (*.pooler.supabase.com:5432)."
        );
      }

      setConnForm((prev) => ({
        ...prev,
        dialect,
        host,
        port: parsed.port ? Number(parsed.port) : dialect === "mysql" ? 3306 : 5432,
        database: parsed.pathname.replace(/^\//, "") || "postgres",
        username: decodeURIComponent(parsed.username || ""),
        password: decodeURIComponent(parsed.password || ""),
        url_override: trimmed,
        name: prev.name || (host.includes("supabase") ? "Supabase ERP" : host),
      }));
    } catch {
      // Partial URI while typing
    }
  };

  // Excel upload
  const [uploadFiles, setUploadFiles] = useState<File[]>([]);
  const [datasetSlug, setDatasetSlug] = useState("acme_erp");
  const [uploading, setUploading] = useState(false);

  // Ask / Chat
  const [askPrompt, setAskPrompt] = useState("");
  const [chatHistory, setChatHistory] = useState<
    Array<{ role: "user" | "assistant"; text: string }>
  >([]);
  const [sendingChat, setSendingChat] = useState(false);

  const refreshAll = async () => {
    try {
      const [c, j, d] = await Promise.all([
        api.listConnections(),
        api.listJobs(),
        api.listDashboards(),
      ]);
      setConnections(c);
      setJobs(j);
      setDashboards(d);
      if (d.length > 0 && !selectedDashId) {
        setSelectedDashId(d[0].dashboard_id);
      }
    } catch {
      // Backend might still be starting during initial load
    }
  };

  useEffect(() => {
    api
      .me()
      .then((u) => {
        setUser(u);
      })
      .catch(() => {
        setUser(null);
      })
      .finally(() => {
        setAuthChecked(true);
      });
  }, []);

  useEffect(() => {
    if (user && onboarded) {
      refreshAll();
    }
  }, [user, onboarded]);

  if (!authChecked) {
    return (
      <div className="auth-page">
        <p style={{ color: "var(--text-secondary)" }}>Checking session...</p>
      </div>
    );
  }

  if (!user) {
    return <LoginView onLogin={(session) => setUser(session)} />;
  }

  if (!onboarded) {
    return (
      <OnboardingView
        workspace={user.workspace}
        onSelectExcel={() => {
          setOnboarded(true);
          setTab("prep");
        }}
        onSelectDatabase={() => {
          setOnboarded(true);
          setTab("sources");
        }}
        onSkip={() => {
          setOnboarded(true);
          setTab("home");
        }}
      />
    );
  }

  const initials = user.name
    .split(" ")
    .map((p) => p[0])
    .join("")
    .slice(0, 2)
    .toUpperCase();

  const handleAddConnection = async (e: React.FormEvent) => {
    e.preventDefault();
    setErrorMsg(null);
    try {
      const res = await api.createConnection(connForm);
      const newConnId = res.connection.connection_id;
      const defaultSchema = res.connection.allowed_schemas[0] || "public";
      setSelectedConnId(newConnId);
      setTargetSchema(defaultSchema);
      setConnForm({ ...connForm, name: "", database: "", password: "", url_override: undefined });
      setConnUrlInput("");
      await refreshAll();

      // Automatically let AI architect the initial Home dashboard for this database
      setGeneratingAuto(true);
      try {
        const dash = await api.generateAutoDashboard({
          connection_id: newConnId,
          target_schema: defaultSchema,
          style_prompt: autoStyle,
        });
        setDashboards((prev) => [dash, ...prev]);
        setSelectedDashId(dash.dashboard_id);
        setTab("home");
      } finally {
        setGeneratingAuto(false);
      }
    } catch (err) {
      setErrorMsg(String(err));
    }
  };

  const handleUploadExcel = async (e: React.FormEvent) => {
    e.preventDefault();
    if (uploadFiles.length === 0) return;
    setUploading(true);
    setErrorMsg(null);
    try {
      const report = await api.uploadExcelBatch(uploadFiles, datasetSlug);
      setJobs((prev) => [report, ...prev]);
      setTargetSchema(report.target_schema);
      setUploadFiles([]);

      const poll = setInterval(async () => {
        try {
          const latest = await api.getJob(report.job_id);
          setJobs((prev) =>
            prev.map((item) => (item.job_id === latest.job_id ? latest : item))
          );
          if (latest.status === "completed") {
            clearInterval(poll);
            // Automatically let AI decide & build the initial Home dashboard from the newly ingested schema
            setGeneratingAuto(true);
            try {
              const dash = await api.generateAutoDashboard({
                connection_id: null,
                target_schema: latest.target_schema,
                style_prompt: autoStyle,
              });
              setDashboards((prev) => [dash, ...prev]);
              setSelectedDashId(dash.dashboard_id);
              setTab("home");
            } catch (dashErr) {
              setErrorMsg(String(dashErr));
            } finally {
              setGeneratingAuto(false);
            }
          } else if (latest.status === "failed") {
            clearInterval(poll);
          }
        } catch {
          clearInterval(poll);
        }
      }, 1500);
    } catch (err) {
      setErrorMsg(String(err));
    } finally {
      setUploading(false);
    }
  };

  const handleGenerateAuto = async () => {
    setGeneratingAuto(true);
    setErrorMsg(null);
    try {
      const dash = await api.generateAutoDashboard({
        connection_id: selectedConnId || null,
        target_schema: targetSchema || "public",
        style_prompt: autoStyle,
      });
      setDashboards((prev) => [dash, ...prev]);
      setSelectedDashId(dash.dashboard_id);
      setTab("dashboards");
    } catch (err) {
      setErrorMsg(String(err));
    } finally {
      setGeneratingAuto(false);
    }
  };

  const handleAskSubmit = async (promptOverride?: string) => {
    const promptText = (promptOverride ?? askPrompt).trim();
    if (!promptText) return;
    if (!promptOverride) setAskPrompt("");

    setTab("ask");
    setChatHistory((prev) => [...prev, { role: "user", text: promptText }]);
    setSendingChat(true);
    setErrorMsg(null);

    try {
      const res = await api.copilotChat({
        message: promptText,
        dashboard_id: selectedDashId,
        connection_id: selectedConnId || null,
        target_schema: targetSchema || "public",
      });
      if (res.dashboard) {
        const dash = res.dashboard;
        setDashboards((prev) => {
          const exists = prev.some((d) => d.dashboard_id === dash.dashboard_id);
          return exists
            ? prev.map((d) => (d.dashboard_id === dash.dashboard_id ? dash : d))
            : [dash, ...prev];
        });
        setSelectedDashId(dash.dashboard_id);
      }
      setChatHistory((prev) => [
        ...prev,
        {
          role: "assistant",
          text: res.reply,
        },
      ]);
    } catch (err) {
      setChatHistory((prev) => [
        ...prev,
        { role: "assistant", text: `Could not complete request: ${String(err)}` },
      ]);
    } finally {
      setSendingChat(false);
    }
  };

  const activeDashboard = dashboards.find(
    (d) => d.dashboard_id === selectedDashId
  );

  const navItems: Array<{ id: NavTab; label: string; icon: JSX.Element }> = [
    { id: "home", label: "Home", icon: <Home size={17} /> },
    { id: "ask", label: "Ask DataPilot", icon: <Sparkles size={17} /> },
    { id: "sources", label: "Data Sources", icon: <Database size={17} /> },
    { id: "prep", label: "Data Prep", icon: <LayoutGrid size={17} /> },
    { id: "dashboards", label: "Dashboards", icon: <BarChart3 size={17} /> },
    { id: "reports", label: "Reports", icon: <FileText size={17} /> },
    { id: "history", label: "History", icon: <Clock size={17} /> },
  ];

  return (
    <div className="shell">
      <aside className="left-rail">
        <div className="brand-row" style={{ padding: "4px 8px" }}>
          <div className="brand-mark">
            <Sparkles size={16} />
          </div>
          <span>DataPilot</span>
        </div>

        <nav className="nav-menu">
          {navItems.map((item) => (
            <button
              key={item.id}
              className={`nav-item ${tab === item.id ? "active" : ""}`}
              onClick={() => setTab(item.id)}
            >
              {item.icon}
              <span>{item.label}</span>
            </button>
          ))}
        </nav>

        <div className="sidebar-promo">
          <div style={{ marginBottom: 6 }}>Turn your company data into answers.</div>
          <button
            className="btn-primary"
            style={{ width: "100%", padding: "8px 10px", fontSize: "0.8rem" }}
            onClick={handleGenerateAuto}
            disabled={generatingAuto}
          >
            {generatingAuto ? "Architecting..." : "Auto-Build Dashboard"}
          </button>
        </div>

        <div className="user-pill" style={{ justifyContent: "space-between" }}>
          <div style={{ display: "flex", alignItems: "center", gap: 10 }}>
            <div className="avatar">{initials}</div>
            <div style={{ fontSize: "0.85rem", fontWeight: 600 }}>{user.name}</div>
          </div>
          <button
            className="btn-ghost"
            style={{ padding: 6, border: "none" }}
            title="Sign out"
            onClick={() => {
              api.logout().finally(() => {
                setUser(null);
                setOnboarded(false);
              });
            }}
          >
            <LogOut size={15} color="#64748b" />
          </button>
        </div>
      </aside>

      <div className="main-area">
        <header className="topbar">
          <div className="org-pill">
            <Building2 size={15} color="#64748b" />
            <span>{user.workspace}</span>
          </div>
          <button
            className="btn-ghost"
            style={{ padding: 8, borderRadius: 999 }}
            title="Notifications"
          >
            <Bell size={16} />
          </button>
          <div className="avatar">{initials}</div>
        </header>

        {errorMsg && (
          <div className="workspace-pad" style={{ paddingBottom: 0 }}>
            <div className="error-banner">{errorMsg}</div>
          </div>
        )}

        {tab === "home" && (
          <div className="home-grid">
            <div>
              <div className="hero-block">
                <h1 className="hero-title">
                  Your data, <span>understood.</span>
                </h1>
                <p className="hero-sub">
                  Clean it. Visualize it. Ask anything about your business.
                </p>

                <form
                  className="prompt-box"
                  onSubmit={(e) => {
                    e.preventDefault();
                    handleAskSubmit();
                  }}
                >
                  <Sparkles size={19} color="#6366f1" />
                  <input
                    value={askPrompt}
                    onChange={(e) => setAskPrompt(e.target.value)}
                    placeholder="Ask DataPilot anything about your company data..."
                  />
                  <button
                    type="button"
                    className="btn-ghost"
                    style={{ border: "none", padding: 6 }}
                    onClick={() => setTab("prep")}
                    title="Upload Excel / CSV"
                  >
                    <Paperclip size={18} color="#64748b" />
                  </button>
                  <button className="send-circle" type="submit" disabled={sendingChat}>
                    <Send size={16} />
                  </button>
                </form>

                <div className="chip-row">
                  {[
                    "Show revenue trends for the last 6 months",
                    "Which products are underperforming?",
                    "Top 5 customers by order value",
                  ].map((q) => (
                    <button
                      key={q}
                      className="prompt-chip"
                      onClick={() => handleAskSubmit(q)}
                    >
                      {q}
                    </button>
                  ))}
                </div>
              </div>

              <div className="action-cards">
                <button
                  className="action-card lavender"
                  onClick={() => setTab("sources")}
                >
                  <div className="action-card-top">
                    <Database size={20} color="#4f46e5" />
                    <ArrowRight size={16} color="#64748b" />
                  </div>
                  <h4>Connect Data</h4>
                  <p>Upload files or link your database</p>
                </button>

                <button
                  className="action-card peach"
                  onClick={() => setTab("prep")}
                >
                  <div className="action-card-top">
                    <Sparkles size={20} color="#ea580c" />
                    <ArrowRight size={16} color="#64748b" />
                  </div>
                  <h4>Prepare &amp; Clean</h4>
                  <p>Automatically clean, fix and organize your data</p>
                </button>

                <button
                  className="action-card mint"
                  onClick={handleGenerateAuto}
                >
                  <div className="action-card-top">
                    <BarChart3 size={20} color="#059669" />
                    <ArrowRight size={16} color="#64748b" />
                  </div>
                  <h4>Build Dashboards</h4>
                  <p>Get instant, insightful dashboards</p>
                </button>
              </div>

              <div className="section-head">
                <h3 style={{ margin: 0 }}>Your Business at a Glance</h3>
                <span style={{ fontSize: "0.82rem", color: "var(--text-secondary)" }}>
                  {generatingAuto
                    ? "AI is architecting your dashboard..."
                    : activeDashboard
                    ? `Live: ${activeDashboard.title}`
                    : "Waiting for data source"}
                </span>
              </div>

              {generatingAuto ? (
                <div className="card-surface" style={{ textAlign: "center", padding: 48 }}>
                  <Sparkles size={32} color="#6366f1" />
                  <h4 style={{ margin: "12px 0 6px" }}>
                    AI is analyzing your schema and building KPIs &amp; charts...
                  </h4>
                  <p style={{ color: "var(--text-secondary)", margin: 0, fontSize: "0.88rem" }}>
                    Selecting the best metrics, SQL queries, and visualizations for your data.
                  </p>
                </div>
              ) : activeDashboard ? (
                <DashboardView
                  dashboard={activeDashboard}
                  onUpdated={(updated) =>
                    setDashboards((prev) =>
                      prev.map((d) =>
                        d.dashboard_id === updated.dashboard_id ? updated : d
                      )
                    )
                  }
                />
              ) : (
                <div className="card-surface" style={{ textAlign: "center", padding: 48 }}>
                  <BarChart3 size={36} color="#94a3b8" />
                  <h4 style={{ margin: "12px 0 6px" }}>No Data Connected Yet</h4>
                  <p style={{ color: "var(--text-secondary)", margin: "0 0 18px", fontSize: "0.88rem" }}>
                    Connect your PostgreSQL / Supabase database or upload Excel sheets, and
                    DataPilot will automatically design your live Home dashboard here.
                  </p>
                  <div style={{ display: "flex", gap: 10, justifyContent: "center" }}>
                    <button className="btn-primary" onClick={() => setTab("prep")}>
                      Upload Excel / CSV
                    </button>
                    <button className="btn-ghost" onClick={() => setTab("sources")}>
                      Connect Database
                    </button>
                  </div>
                </div>
              )}
            </div>

            {/* Right Rail */}
            <aside className="right-rail">
              <div className="card-surface">
                <div className="section-head" style={{ marginBottom: 8 }}>
                  <h4 style={{ margin: 0 }}>
                    Your Data Sources ({connections.length + jobs.length})
                  </h4>
                  <button
                    className="btn-ghost"
                    style={{ padding: "4px 10px", fontSize: "0.78rem" }}
                    onClick={() => setTab("sources")}
                  >
                    <Plus size={13} /> Add
                  </button>
                </div>

                {connections.length === 0 && jobs.length === 0 && (
                  <p style={{ color: "var(--text-secondary)", fontSize: "0.84rem" }}>
                    No live sources connected yet. Click + Add to link a DB or Excel sheet.
                  </p>
                )}

                {jobs.map((j) => (
                  <div key={j.job_id} className="source-item">
                    <div>
                      <div style={{ fontWeight: 600, fontSize: "0.86rem" }}>
                        {j.dataset_slug}
                      </div>
                      <div style={{ color: "var(--text-secondary)", fontSize: "0.75rem" }}>
                        {j.total_rows_loaded} rows &bull; {j.target_schema}
                      </div>
                    </div>
                    <span className="status-badge">{j.status}</span>
                  </div>
                ))}

                {connections.map((c) => (
                  <div key={c.connection_id} className="source-item">
                    <div>
                      <div style={{ fontWeight: 600, fontSize: "0.86rem" }}>
                        {c.name}
                      </div>
                      <div style={{ color: "var(--text-secondary)", fontSize: "0.75rem" }}>
                        {c.dialect} &bull; {c.database}
                      </div>
                    </div>
                    <span className="status-badge">Connected</span>
                  </div>
                ))}
              </div>

              <div className="card-surface">
                <div className="section-head" style={{ marginBottom: 8 }}>
                  <h4 style={{ margin: 0 }}>Recent Dashboards</h4>
                  <button
                    className="skip-link"
                    style={{ fontSize: "0.78rem" }}
                    onClick={() => setTab("dashboards")}
                  >
                    View all
                  </button>
                </div>
                {dashboards.length === 0 && (
                  <p style={{ color: "var(--text-secondary)", fontSize: "0.84rem" }}>
                    Auto-build or ask DataPilot to create your first dashboard.
                  </p>
                )}
                {dashboards.slice(0, 4).map((d) => (
                  <div
                    key={d.dashboard_id}
                    className="source-item"
                    style={{ cursor: "pointer" }}
                    onClick={() => {
                      setSelectedDashId(d.dashboard_id);
                      setTab("dashboards");
                    }}
                  >
                    <div>
                      <div style={{ fontWeight: 600, fontSize: "0.86rem" }}>
                        {d.title}
                      </div>
                      <div style={{ color: "var(--text-secondary)", fontSize: "0.75rem" }}>
                        {d.charts.length} charts &bull; {d.kpis.length} KPIs
                      </div>
                    </div>
                    <ArrowRight size={14} color="#64748b" />
                  </div>
                ))}
              </div>

              <div
                className="card-surface"
                style={{
                  background: "linear-gradient(145deg, #f5f3ff 0%, #ffffff 100%)",
                  borderColor: "#e0e7ff",
                }}
              >
                <h4 style={{ margin: "0 0 6px" }}>From raw data to real answers.</h4>
                <p
                  style={{
                    margin: "0 0 12px",
                    fontSize: "0.82rem",
                    color: "var(--text-secondary)",
                  }}
                >
                  Clean, normalize, visualize, and export to Excel, Power BI, or HTML.
                </p>
                <button className="btn-ghost" onClick={() => setTab("prep")}>
                  Upload messy Excel <ArrowRight size={14} />
                </button>
              </div>
            </aside>
          </div>
        )}

        {tab === "sources" && (
          <div className="workspace-pad">
            <div className="two-col">
              <div className="card-surface">
                <h3 style={{ marginTop: 0 }}>Connect External Database</h3>
                <p style={{ color: "var(--text-secondary)", fontSize: "0.84rem", marginTop: 0 }}>
                  Paste your Supabase / PostgreSQL Connection URI to auto-fill, or enter credentials manually.
                  DataPilot enforces read-only sessions automatically.
                </p>
                <form className="stack-form" onSubmit={handleAddConnection}>
                  <div>
                    <label className="field-label">Paste Connection URL (2-Minute Setup)</label>
                    <input
                      className="input-light"
                      placeholder="postgresql://postgres.[ref]:[password]@aws-0-ap-south-1.pooler.supabase.com:5432/postgres"
                      value={connUrlInput}
                      onChange={(e) => handlePasteConnectionUrl(e.target.value)}
                    />
                  </div>

                  {supabaseHint && (
                    <div
                      style={{
                        background: "#fffbeb",
                        border: "1px solid #fde68a",
                        color: "#92400e",
                        padding: "9px 12px",
                        borderRadius: 10,
                        fontSize: "0.8rem",
                      }}
                    >
                      {supabaseHint}
                    </div>
                  )}

                  <input
                    className="input-light"
                    required
                    placeholder="Connection Name (e.g. Supabase ERP)"
                    value={connForm.name}
                    onChange={(e) => setConnForm({ ...connForm, name: e.target.value })}
                  />
                  <select
                    className="input-light"
                    value={connForm.dialect}
                    onChange={(e) =>
                      setConnForm({
                        ...connForm,
                        dialect: e.target.value as ConnectionCreatePayload["dialect"],
                      })
                    }
                  >
                    <option value="postgresql">PostgreSQL / Supabase</option>
                    <option value="mysql">MySQL / MariaDB</option>
                    <option value="mssql">Microsoft SQL Server</option>
                    <option value="sqlite">SQLite</option>
                    <option value="duckdb">DuckDB</option>
                  </select>

                  <div>
                    <button
                      type="button"
                      className="skip-link"
                      style={{ fontSize: "0.8rem" }}
                      onClick={() => setShowManualFields((v) => !v)}
                    >
                      {showManualFields
                        ? "Hide manual host & credentials"
                        : "Or enter host, port & credentials manually"}
                    </button>
                  </div>

                  {showManualFields && (
                    <>
                      {connForm.dialect !== "sqlite" && connForm.dialect !== "duckdb" && (
                        <div className="row-2">
                          <input
                            className="input-light"
                            placeholder="Host (e.g. aws-0-ap-south-1.pooler.supabase.com)"
                            value={connForm.host || ""}
                            onChange={(e) => setConnForm({ ...connForm, host: e.target.value })}
                          />
                          <input
                            className="input-light"
                            type="number"
                            placeholder="Port (e.g. 5432)"
                            value={connForm.port || ""}
                            onChange={(e) =>
                              setConnForm({
                                ...connForm,
                                port: Number(e.target.value) || undefined,
                              })
                            }
                          />
                        </div>
                      )}
                      <input
                        className="input-light"
                        required={!connForm.url_override}
                        placeholder="Database name or file path (e.g. postgres)"
                        value={connForm.database}
                        onChange={(e) => setConnForm({ ...connForm, database: e.target.value })}
                      />
                      {connForm.dialect !== "sqlite" && connForm.dialect !== "duckdb" && (
                        <div className="row-2">
                          <input
                            className="input-light"
                            placeholder="Username"
                            value={connForm.username || ""}
                            onChange={(e) =>
                              setConnForm({ ...connForm, username: e.target.value })
                            }
                          />
                          <input
                            className="input-light"
                            type="password"
                            placeholder="Password"
                            value={connForm.password || ""}
                            onChange={(e) =>
                              setConnForm({ ...connForm, password: e.target.value })
                            }
                          />
                        </div>
                      )}
                    </>
                  )}
                  <button className="btn-primary" type="submit">
                    <Plus size={15} /> Connect &amp; Verify
                  </button>
                </form>

                <div style={{ marginTop: 14 }}>
                  <button
                    type="button"
                    className="skip-link"
                    onClick={() => setShowReadOnlySql((v) => !v)}
                  >
                    {showReadOnlySql
                      ? "Hide read-only SQL snippet"
                      : "Want to use a read-only user? Copy SQL"}
                  </button>
                  {showReadOnlySql && (
                    <div
                      style={{
                        marginTop: 10,
                        background: "var(--bg-subtle)",
                        border: "1px solid var(--border)",
                        borderRadius: 12,
                        padding: 12,
                      }}
                    >
                      <pre
                        style={{
                          margin: "0 0 8px",
                          fontSize: "0.75rem",
                          overflowX: "auto",
                          color: "var(--text-primary)",
                        }}
                      >
                        {READ_ONLY_SQL}
                      </pre>
                      <button
                        type="button"
                        className="btn-ghost"
                        style={{ padding: "5px 10px", fontSize: "0.78rem" }}
                        onClick={() => {
                          navigator.clipboard.writeText(READ_ONLY_SQL);
                          setCopiedSql(true);
                          setTimeout(() => setCopiedSql(false), 2000);
                        }}
                      >
                        {copiedSql ? "Copied!" : "Copy SQL for Supabase SQL Editor"}
                      </button>
                    </div>
                  )}
                </div>
              </div>

              <div className="card-surface">
                <h3 style={{ marginTop: 0 }}>Registered Connections</h3>
                {connections.length === 0 && (
                  <p style={{ color: "var(--text-secondary)" }}>
                    No external databases registered yet.
                  </p>
                )}
                {connections.map((c) => (
                  <div key={c.connection_id} className="source-item">
                    <div>
                      <strong>{c.name}</strong>{" "}
                      <span className="status-badge">{c.dialect}</span>
                      <div style={{ fontSize: "0.8rem", color: "var(--text-secondary)" }}>
                        {c.database}
                      </div>
                    </div>
                    <div style={{ display: "flex", gap: 8 }}>
                      <button
                        className="btn-ghost"
                        onClick={() => setSelectedConnId(c.connection_id)}
                      >
                        Select
                      </button>
                      <button
                        className="btn-ghost"
                        onClick={() =>
                          api.deleteConnection(c.connection_id).then(refreshAll)
                        }
                      >
                        <Trash2 size={14} />
                      </button>
                    </div>
                  </div>
                ))}
              </div>
            </div>

            <GoogleDriveConnector
              onIngestionStarted={(schema) => {
                setTargetSchema(schema);
                void refreshAll();
                setTab("prep");
              }}
              onBuildDashboard={(schema) => {
                setTargetSchema(schema);
                setTab("dashboards");
              }}
            />
          </div>
        )}

        {tab === "prep" && (
          <DataPrepStudio
            jobs={jobs}
            onJobCreated={(report) => {
              setJobs((prev) => [report, ...prev]);
              setTargetSchema(report.target_schema);
            }}
            onJobUpdated={(updated) => {
              setJobs((prev) =>
                prev.map((item) => (item.job_id === updated.job_id ? updated : item))
              );
              if (updated.status === "completed") {
                setTargetSchema(updated.target_schema);
              }
            }}
            onBuildDashboard={async (schemaName) => {
              setTargetSchema(schemaName);
              setSelectedConnId("");
              setGeneratingAuto(true);
              try {
                const dash = await api.generateAutoDashboard({
                  connection_id: null,
                  target_schema: schemaName,
                  style_prompt: autoStyle,
                });
                setDashboards((prev) => [dash, ...prev]);
                setSelectedDashId(dash.dashboard_id);
                setTab("dashboards");
              } catch (err) {
                setErrorMsg(String(err));
              } finally {
                setGeneratingAuto(false);
              }
            }}
          />
        )}

        {(tab === "dashboards" || tab === "reports" || tab === "history") && (
          <div className="workspace-pad">
            <div className="card-surface" style={{ marginBottom: 18 }}>
              <div
                style={{
                  display: "flex",
                  gap: 10,
                  flexWrap: "wrap",
                  alignItems: "center",
                }}
              >
                <select
                  className="input-light"
                  style={{ width: 220 }}
                  value={selectedConnId}
                  onChange={(e) => setSelectedConnId(e.target.value)}
                >
                  <option value="">Default Analytics DB</option>
                  {connections.map((c) => (
                    <option key={c.connection_id} value={c.connection_id}>
                      {c.name} ({c.dialect})
                    </option>
                  ))}
                </select>
                <input
                  className="input-light"
                  style={{ width: 220 }}
                  value={targetSchema}
                  onChange={(e) => setTargetSchema(e.target.value)}
                  placeholder="Schema (e.g. public)"
                />
                <input
                  className="input-light"
                  style={{ width: 220 }}
                  value={autoStyle}
                  onChange={(e) => setAutoStyle(e.target.value)}
                  placeholder="Theme (e.g. corporate light)"
                />
                <button
                  className="btn-primary"
                  onClick={handleGenerateAuto}
                  disabled={generatingAuto}
                >
                  <Sparkles size={15} />
                  {generatingAuto ? "Architecting..." : "Auto-Build Dashboard"}
                </button>
              </div>
            </div>

            {dashboards.length > 0 && (
              <div className="chip-row" style={{ marginBottom: 16 }}>
                {dashboards.map((d) => (
                  <button
                    key={d.dashboard_id}
                    className="prompt-chip"
                    style={
                      d.dashboard_id === selectedDashId
                        ? {
                          background: "var(--accent)",
                          color: "#fff",
                          borderColor: "var(--accent)",
                        }
                        : undefined
                    }
                    onClick={() => setSelectedDashId(d.dashboard_id)}
                  >
                    {d.title}
                  </button>
                ))}
              </div>
            )}

            {activeDashboard ? (
              <DashboardView
                dashboard={activeDashboard}
                onUpdated={(updated) =>
                  setDashboards((prev) =>
                    prev.map((d) =>
                      d.dashboard_id === updated.dashboard_id ? updated : d
                    )
                  )
                }
              />
            ) : (
              <div className="card-surface" style={{ textAlign: "center", padding: 48 }}>
                <BarChart3 size={38} color="#94a3b8" />
                <h3>No Dashboards Generated Yet</h3>
                <p style={{ color: "var(--text-secondary)" }}>
                  Select a schema above and click <strong>Auto-Build Dashboard</strong>.
                </p>
              </div>
            )}
          </div>
        )}

        {tab === "ask" && (
          <div className="workspace-pad">
            <div className="two-col" style={{ gridTemplateColumns: "380px 1fr" }}>
              <div
                className="card-surface"
                style={{
                  display: "flex",
                  flexDirection: "column",
                  height: "calc(100vh - 130px)",
                }}
              >
                <h3 style={{ marginTop: 0 }}>Ask DataPilot</h3>
                <p style={{ color: "var(--text-secondary)", fontSize: "0.84rem" }}>
                  Request specific charts or describe colors &amp; styles (e.g.{" "}
                  <em>"Make a donut chart of revenue by region in emerald and gold"</em>).
                </p>
                <div
                  style={{
                    flex: 1,
                    overflowY: "auto",
                    display: "flex",
                    flexDirection: "column",
                    gap: 10,
                    margin: "12px 0",
                  }}
                >
                  {chatHistory.map((m, idx) => (
                    <div
                      key={idx}
                      style={{
                        padding: "10px 12px",
                        borderRadius: 12,
                        fontSize: "0.86rem",
                        alignSelf: m.role === "user" ? "flex-end" : "flex-start",
                        background:
                          m.role === "user" ? "var(--accent)" : "var(--bg-subtle)",
                        color: m.role === "user" ? "#fff" : "var(--text-primary)",
                      }}
                    >
                      {m.text}
                    </div>
                  ))}
                </div>
                <form
                  style={{ display: "flex", gap: 8 }}
                  onSubmit={(e) => {
                    e.preventDefault();
                    handleAskSubmit();
                  }}
                >
                  <input
                    className="input-light"
                    value={askPrompt}
                    onChange={(e) => setAskPrompt(e.target.value)}
                    placeholder="Ask for a chart or style..."
                  />
                  <button className="btn-primary" type="submit" disabled={sendingChat}>
                    {sendingChat ? "..." : "Send"}
                  </button>
                </form>
              </div>

              <div>
                {activeDashboard ? (
                  <DashboardView
                    dashboard={activeDashboard}
                    onUpdated={(updated) =>
                      setDashboards((prev) =>
                        prev.map((d) =>
                          d.dashboard_id === updated.dashboard_id ? updated : d
                        )
                      )
                    }
                  />
                ) : (
                  <div className="card-surface" style={{ textAlign: "center", padding: 48 }}>
                    <p style={{ color: "var(--text-secondary)" }}>
                      Your generated chart or dashboard will render here live.
                    </p>
                  </div>
                )}
              </div>
            </div>

            <GoogleDriveConnector
              onIngestionStarted={(schema) => {
                setTargetSchema(schema);
                void refreshAll();
                setTab("prep");
              }}
              onBuildDashboard={(schema) => {
                setTargetSchema(schema);
                setTab("dashboards");
              }}
            />
          </div>
        )}
      </div>

      <ChatSidebar
        activeDashboardId={selectedDashId}
        connectionId={selectedConnId || null}
        targetSchema={targetSchema}
        onDashboardUpdated={(updated) => {
          setDashboards((prev) => {
            const exists = prev.some((d) => d.dashboard_id === updated.dashboard_id);
            return exists
              ? prev.map((d) => (d.dashboard_id === updated.dashboard_id ? updated : d))
              : [updated, ...prev];
          });
          setSelectedDashId(updated.dashboard_id);
        }}
      />
    </div>
  );
}

export default App;
