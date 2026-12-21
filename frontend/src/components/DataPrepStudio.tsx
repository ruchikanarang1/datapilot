import { useEffect, useState } from "react";
import {
  CheckCircle2,
  Cloud,
  Download,
  FileSpreadsheet,
  FolderGit2,
  Loader2,
  ShieldCheck,
  Sparkles,
  UploadCloud,
  X,
  XCircle,
} from "lucide-react";
import { api, ETLReport } from "../api";

interface DataPrepStudioProps {
  jobs: ETLReport[];
  onJobCreated: (report: ETLReport) => void;
  onJobUpdated: (report: ETLReport) => void;
  onBuildDashboard: (targetSchema: string) => void;
}

const STAGES = ["parsing", "cleaning", "modeling", "loading", "completed"] as const;

export function DataPrepStudio({
  jobs,
  onJobCreated,
  onJobUpdated,
  onBuildDashboard,
}: DataPrepStudioProps) {
  const [sourceMode, setSourceMode] = useState<"file" | "google_sheets" | "google_drive">("file");
  const [datasetSlug, setDatasetSlug] = useState("acme_erp");
  const [selectedFiles, setSelectedFiles] = useState<File[]>([]);
  const [dragActive, setDragActive] = useState(false);
  const [cloudUrl, setCloudUrl] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const [activeJobId, setActiveJobId] = useState<string | null>(
    jobs[0]?.job_id || null
  );
  const [previewTableIdx, setPreviewTableIdx] = useState(0);

  const activeJob = jobs.find((j) => j.job_id === activeJobId) || jobs[0] || null;

  // Live SSE streaming subscription for active running job
  useEffect(() => {
    if (!activeJob) return;
    if (
      activeJob.status === "completed" ||
      activeJob.status === "failed" ||
      activeJob.status === "paused"
    )
      return;

    const es = new EventSource(api.streamJobUrl(activeJob.job_id));
    es.onmessage = (evt) => {
      try {
        const updated = JSON.parse(evt.data) as ETLReport;
        onJobUpdated(updated);
        if (
          updated.status === "completed" ||
          updated.status === "failed" ||
          updated.status === "paused"
        ) {
          es.close();
        }
      } catch {
        // ignore malformed chunk
      }
    };
    es.onerror = () => {
      es.close();
    };
    return () => es.close();
  }, [activeJob?.job_id, activeJob?.status]);

  const handleDrop = (e: React.DragEvent) => {
    e.preventDefault();
    setDragActive(false);
    const dropped = Array.from(e.dataTransfer.files).filter((f) =>
      /\.(xlsx|xlsm|csv|tsv|xml)$/i.test(f.name)
    );
    if (dropped.length > 0) {
      setSelectedFiles((prev) => [...prev, ...dropped]);
    }
  };

  const handleLaunch = async (e: React.FormEvent) => {
    e.preventDefault();
    setError(null);
    setSubmitting(true);
    try {
      let report: ETLReport;
      if (sourceMode === "file") {
        if (selectedFiles.length === 0) return;
        report = await api.uploadExcelBatch(selectedFiles, datasetSlug);
        setSelectedFiles([]);
      } else {
        if (!cloudUrl.trim()) return;
        report = await api.importCloudUrl({
          url: cloudUrl.trim(),
          dataset_slug: datasetSlug,
          source_type: sourceMode,
        });
        setCloudUrl("");
      }
      onJobCreated(report);
      setActiveJobId(report.job_id);
      setPreviewTableIdx(0);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setSubmitting(false);
    }
  };

  const currentStageIndex = activeJob
    ? Math.max(0, STAGES.indexOf(activeJob.status as (typeof STAGES)[number]))
    : -1;

  const previews = activeJob?.table_previews || [];
  const activePreview = previews[previewTableIdx] || previews[0] || null;

  return (
    <div className="workspace-pad" style={{ display: "flex", flexDirection: "column", gap: 20 }}>
      {/* Top Card: Multi-Source Drag & Drop Ingestion */}
      <div className="card-surface">
        <div className="section-head">
          <div>
            <h3 style={{ margin: 0 }}>Ingest &amp; Clean Business Data</h3>
            <p style={{ margin: "4px 0 0", color: "var(--text-secondary)", fontSize: "0.86rem" }}>
              Drop Excel, CSV or Tally XML exports in one batch, or import Google Sheets &amp; Drive links. Watch every
              column, type inference, PII mask, and new table stream live.
            </p>
          </div>
          <div className="chip-row" style={{ marginTop: 0 }}>
            <button
              type="button"
              className="prompt-chip"
              style={
                sourceMode === "file"
                  ? { background: "var(--accent-soft)", color: "var(--accent-hover)", borderColor: "#c7d2fe", fontWeight: 600 }
                  : undefined
              }
              onClick={() => setSourceMode("file")}
            >
              <FileSpreadsheet size={13} style={{ marginRight: 5 }} /> Excel / CSV
            </button>
            <button
              type="button"
              className="prompt-chip"
              style={
                sourceMode === "google_sheets"
                  ? { background: "#ecfdf5", color: "#059669", borderColor: "#a7f3d0", fontWeight: 600 }
                  : undefined
              }
              onClick={() => setSourceMode("google_sheets")}
            >
              <Cloud size={13} style={{ marginRight: 5 }} /> Google Sheets
            </button>
            <button
              type="button"
              className="prompt-chip"
              style={
                sourceMode === "google_drive"
                  ? { background: "#fff7ed", color: "#ea580c", borderColor: "#fed7aa", fontWeight: 600 }
                  : undefined
              }
              onClick={() => setSourceMode("google_drive")}
            >
              <FolderGit2 size={13} style={{ marginRight: 5 }} /> Google Drive
            </button>
          </div>
        </div>

        {error && <div className="error-banner">{error}</div>}

        <form className="stack-form" onSubmit={handleLaunch}>
          <div className="row-2" style={{ gridTemplateColumns: "240px 1fr" }}>
            <div>
              <label className="field-label">Dataset Name</label>
              <input
                className="input-light"
                required
                value={datasetSlug}
                onChange={(e) => setDatasetSlug(e.target.value)}
                placeholder="e.g. acme_erp"
              />
            </div>

            {sourceMode === "file" ? (
              <div>
                <label className="field-label">Upload Files (.xlsx, .xlsm, .csv, .tsv, .xml)</label>
                <label
                  onDragOver={(e) => {
                    e.preventDefault();
                    setDragActive(true);
                  }}
                  onDragLeave={() => setDragActive(false)}
                  onDrop={handleDrop}
                  style={{
                    display: "flex",
                    alignItems: "center",
                    justifyContent: "center",
                    gap: 10,
                    padding: "14px 16px",
                    borderRadius: 14,
                    border: `2px dashed ${dragActive ? "var(--accent)" : "#cbd5e1"}`,
                    background: dragActive ? "var(--accent-soft)" : "var(--bg-page)",
                    cursor: "pointer",
                    fontSize: "0.88rem",
                    color: "var(--text-secondary)",
                  }}
                >
                  <UploadCloud size={20} color="var(--accent)" />
                  <span>
                    Drag &amp; drop Excel, CSV or Tally XML files here, or{" "}
                    <strong style={{ color: "var(--accent)" }}>browse</strong>
                  </span>
                  <input
                    type="file"
                    multiple
                    accept=".xlsx,.xlsm,.csv,.tsv,.xml"
                    style={{ display: "none" }}
                    onChange={(e) =>
                      setSelectedFiles((prev) => [
                        ...prev,
                        ...Array.from(e.target.files || []),
                      ])
                    }
                  />
                </label>
              </div>
            ) : (
              <div>
                <label className="field-label">
                  {sourceMode === "google_sheets"
                    ? "Paste Google Sheets URL (Anyone with link can view)"
                    : "Paste Google Drive File URL (Anyone with link can view)"}
                </label>
                <input
                  className="input-light"
                  required
                  value={cloudUrl}
                  onChange={(e) => setCloudUrl(e.target.value)}
                  placeholder={
                    sourceMode === "google_sheets"
                      ? "https://docs.google.com/spreadsheets/d/.../edit"
                      : "https://drive.google.com/file/d/.../view"
                  }
                />
              </div>
            )}
          </div>

          {selectedFiles.length > 0 && (
            <div className="chip-row" style={{ marginTop: 4 }}>
              {selectedFiles.map((f, idx) => (
                <span
                  key={`${f.name}-${idx}`}
                  className="prompt-chip"
                  style={{ display: "inline-flex", alignItems: "center", gap: 6 }}
                >
                  <FileSpreadsheet size={13} color="#4f46e5" />
                  {f.name} ({Math.max(1, Math.round(f.size / 1024))} KB)
                  <X
                    size={13}
                    style={{ cursor: "pointer" }}
                    onClick={() =>
                      setSelectedFiles((prev) => prev.filter((_, i) => i !== idx))
                    }
                  />
                </span>
              ))}
            </div>
          )}

          <div style={{ display: "flex", justifyContent: "flex-end" }}>
            <button
              className="btn-primary"
              type="submit"
              disabled={
                submitting ||
                (sourceMode === "file" ? selectedFiles.length === 0 : !cloudUrl.trim())
              }
            >
              <Sparkles size={15} />
              {submitting ? "Uploading..." : "Run Autonomous ETL Pipeline"}
            </button>
          </div>
        </form>
      </div>

      {/* Bottom Split: Job List + Live Streaming Observability & Final Datasheet */}
      {jobs.length > 0 && (
        <div className="two-col" style={{ gridTemplateColumns: "280px 1fr", alignItems: "start" }}>
          <div className="card-surface">
            <h4 style={{ margin: "0 0 10px" }}>Ingestion Runs ({jobs.length})</h4>
            {jobs.map((j) => (
              <div
                key={j.job_id}
                className="source-item"
                style={{
                  cursor: "pointer",
                  padding: "10px 8px",
                  borderRadius: 10,
                  background: j.job_id === activeJob?.job_id ? "var(--accent-soft)" : "transparent",
                }}
                onClick={() => {
                  setActiveJobId(j.job_id);
                  setPreviewTableIdx(0);
                }}
              >
                <div>
                  <div style={{ fontWeight: 600, fontSize: "0.86rem" }}>{j.dataset_slug}</div>
                  <div style={{ fontSize: "0.75rem", color: "var(--text-secondary)" }}>
                    {j.total_rows_loaded} rows &bull; {j.tables_created.length} tables
                  </div>
                </div>
                <span className="status-badge">{j.status}</span>
              </div>
            ))}
          </div>

          {activeJob && (
            <div style={{ display: "flex", flexDirection: "column", gap: 18 }}>
              {/* Live Stage Progress + Event Stream */}
              <div className="card-surface">
                <div className="section-head">
                  <div>
                    <h4 style={{ margin: 0 }}>
                      Live Pipeline Observability — <code>{activeJob.target_schema}</code>
                    </h4>
                  </div>
                  <span className="status-badge">{activeJob.status.toUpperCase()}</span>
                </div>

                {/* 5-Stage Progress Bar */}
                <div style={{ display: "flex", gap: 8, marginBottom: 16, flexWrap: "wrap" }}>
                  {STAGES.map((st, idx) => {
                    const lastEventStage =
                      activeJob.events && activeJob.events.length >= 2
                        ? activeJob.events[activeJob.events.length - 2].stage
                        : "parsing";
                    const failedIdx = STAGES.indexOf(lastEventStage as (typeof STAGES)[number]);
                    const isFailedHere =
                      activeJob.status === "failed" && idx === Math.max(0, failedIdx);
                    const done =
                      activeJob.status === "completed" ||
                      (activeJob.status !== "failed" && idx < currentStageIndex) ||
                      (activeJob.status === "failed" && idx < Math.max(0, failedIdx));
                    const running =
                      activeJob.status !== "completed" &&
                      activeJob.status !== "failed" &&
                      activeJob.status !== "paused" &&
                      idx === currentStageIndex;
                    return (
                      <div
                        key={st}
                        style={{
                          flex: 1,
                          minWidth: 100,
                          padding: "8px 10px",
                          borderRadius: 10,
                          border: "1px solid var(--border)",
                          background: isFailedHere
                            ? "#fef2f2"
                            : done
                            ? "var(--green-bg)"
                            : running
                            ? "var(--accent-soft)"
                            : "var(--bg-page)",
                          display: "flex",
                          alignItems: "center",
                          gap: 6,
                          fontSize: "0.8rem",
                          fontWeight: 600,
                          color: isFailedHere
                            ? "#b91c1c"
                            : done
                            ? "var(--green-text)"
                            : running
                            ? "var(--accent-hover)"
                            : "var(--text-secondary)",
                        }}
                      >
                        {isFailedHere ? (
                          <XCircle size={14} />
                        ) : done ? (
                          <CheckCircle2 size={14} />
                        ) : running ? (
                          <Loader2 size={14} />
                        ) : null}
                        {st.toUpperCase()}
                      </div>
                    );
                  })}
                </div>

                {/* Live Event Timeline */}
                <div
                  style={{
                    background: "var(--bg-page)",
                    border: "1px solid var(--border-soft)",
                    borderRadius: 12,
                    padding: 12,
                    maxHeight: 220,
                    overflowY: "auto",
                    display: "flex",
                    flexDirection: "column",
                    gap: 8,
                  }}
                >
                  {(activeJob.events || []).length === 0 && (
                    <div style={{ color: "var(--text-secondary)", fontSize: "0.84rem" }}>
                      Waiting for pipeline events...
                    </div>
                  )}
                  {(activeJob.events || []).map((ev, i) => (
                    <div
                      key={i}
                      style={{
                        display: "flex",
                        gap: 10,
                        fontSize: "0.83rem",
                        alignItems: "flex-start",
                      }}
                    >
                      <span
                        className="status-badge"
                        style={{ background: "var(--accent-soft)", color: "var(--accent-hover)" }}
                      >
                        {ev.stage}
                      </span>
                      <span>{ev.message}</span>
                    </div>
                  ))}
                </div>

                {(activeJob.status === "paused" || activeJob.status === "failed") && (
                  <div
                    style={{
                      marginTop: 14,
                      background: activeJob.status === "failed" ? "#fef2f2" : "#fffbeb",
                      border: `1px solid ${activeJob.status === "failed" ? "#fecaca" : "#fde68a"}`,
                      borderRadius: 12,
                      padding: 14,
                      display: "flex",
                      justifyContent: "space-between",
                      alignItems: "center",
                      gap: 12,
                      flexWrap: "wrap",
                    }}
                  >
                    <div
                      style={{
                        fontSize: "0.85rem",
                        color: activeJob.status === "failed" ? "#991b1b" : "#92400e",
                        flex: 1,
                        minWidth: 220,
                      }}
                    >
                      <strong>
                        {activeJob.status === "failed" ? "Pipeline Failed:" : "Job Paused at AI Modeling:"}
                      </strong>{" "}
                      {activeJob.error || activeJob.pause_reason || "Unexpected error."}
                    </div>
                    <div style={{ display: "flex", gap: 8 }}>
                      <button
                        className="btn-primary"
                        onClick={async () => {
                          try {
                            const resumed = await api.resumeJob(activeJob.job_id, true);
                            onJobUpdated(resumed);
                          } catch (err) {
                            setError(err instanceof Error ? err.message : String(err));
                          }
                        }}
                      >
                        Resume Pipeline
                      </button>
                    </div>
                  </div>
                )}
              </div>

              {/* Detected Columns, Types & PII Redaction */}
              {(activeJob.sheet_profiles || []).length > 0 && (
                <div className="card-surface">
                  <h4 style={{ margin: "0 0 12px" }}>
                    Detected Columns, Inferred Types &amp; Zero-PII Protection
                  </h4>
                  {(activeJob.sheet_profiles || []).map((sp) => (
                    <div key={sp.sheet_id} style={{ marginBottom: 14 }}>
                      <div style={{ fontWeight: 600, fontSize: "0.88rem", marginBottom: 6 }}>
                        Sheet: {sp.sheet_name} ({sp.row_count} clean rows, {sp.duplicate_rows_removed} duplicates removed)
                      </div>
                      <div style={{ display: "flex", flexWrap: "wrap", gap: 8 }}>
                        {sp.columns.map((col) => (
                          <div
                            key={col.column_name}
                            style={{
                              border: "1px solid var(--border)",
                              borderRadius: 10,
                              padding: "6px 10px",
                              fontSize: "0.78rem",
                              background: col.is_pii ? "#fef2f2" : "var(--bg-page)",
                            }}
                          >
                            <strong>{col.column_name}</strong>{" "}
                            <span style={{ color: "var(--accent-hover)" }}>
                              {col.inferred_sql_type}
                            </span>
                            {col.is_candidate_key && (
                              <span style={{ marginLeft: 5, color: "#059669", fontWeight: 600 }}>
                                PK
                              </span>
                            )}
                            {col.is_pii && (
                              <span
                                style={{
                                  marginLeft: 5,
                                  color: "#b91c1c",
                                  display: "inline-flex",
                                  alignItems: "center",
                                  gap: 3,
                                }}
                              >
                                <ShieldCheck size={12} /> PII Masked
                              </span>
                            )}
                          </div>
                        ))}
                      </div>
                    </div>
                  ))}
                </div>
              )}

              {/* Plain-English Summary Report */}
              {(activeJob.human_report || []).length > 0 && (
                <div
                  className="card-surface"
                  style={{ background: "var(--green-bg)", borderColor: "#a7f3d0" }}
                >
                  <h4 style={{ margin: "0 0 8px", color: "#065f46" }}>
                    What DataPilot Did (Plain-English Report)
                  </h4>
                  <ul style={{ margin: 0, paddingLeft: 18, fontSize: "0.86rem", color: "#064e3b" }}>
                    {(activeJob.human_report || []).map((line, idx) => (
                      <li key={idx} style={{ marginBottom: 4 }}>
                        {line}
                      </li>
                    ))}
                  </ul>
                </div>
              )}

              {/* Before vs. After Cleaning Diff */}
              {(activeJob.sheet_diffs || []).length > 0 && (
                <div className="card-surface">
                  <div className="section-head" style={{ marginBottom: 10 }}>
                    <h4 style={{ margin: 0 }}>Before vs. After Cleaning Diff</h4>
                    <div style={{ display: "flex", gap: 10, fontSize: "0.75rem" }}>
                      <span style={{ background: "#fee2e2", color: "#991b1b", padding: "2px 8px", borderRadius: 6 }}>
                        Removed / Raw
                      </span>
                      <span style={{ background: "#dcfce7", color: "#166534", padding: "2px 8px", borderRadius: 6 }}>
                        Cleaned / Typed
                      </span>
                      <span style={{ background: "#f3e8ff", color: "#6b21a8", padding: "2px 8px", borderRadius: 6 }}>
                        PII Masked
                      </span>
                    </div>
                  </div>
                  {(activeJob.sheet_diffs || []).map((diff) => (
                    <div key={diff.sheet_name} style={{ marginBottom: 16 }}>
                      <div style={{ fontWeight: 600, fontSize: "0.88rem", marginBottom: 8 }}>
                        {diff.sheet_name} &bull; {diff.duplicate_rows_removed} duplicates removed &bull;{" "}
                        {diff.footer_rows_stripped} footer rows stripped
                      </div>
                      <div className="two-col">
                        <div>
                          <div style={{ fontSize: "0.78rem", fontWeight: 600, color: "#b91c1c", marginBottom: 4 }}>
                            BEFORE (Raw Messy Sample)
                          </div>
                          <div className="table-scroll" style={{ maxHeight: 220 }}>
                            <table>
                              <thead>
                                <tr>
                                  {diff.raw_headers.map((h, i) => (
                                    <th key={i}>{h}</th>
                                  ))}
                                </tr>
                              </thead>
                              <tbody>
                                {diff.raw_sample_rows.slice(0, 5).map((r, rIdx) => {
                                  const cleanRow = diff.cleaned_sample_rows[rIdx] || {};
                                  return (
                                    <tr key={rIdx}>
                                      {diff.raw_headers.map((_, cIdx) => {
                                        const rawText = String(r[cIdx] ?? "");
                                        const cleanCol = diff.clean_columns[cIdx];
                                        const cleanText = cleanCol ? String(cleanRow[cleanCol] ?? "") : "";
                                        const changed = rawText !== cleanText;
                                        return (
                                          <td
                                            key={cIdx}
                                            style={
                                              changed
                                                ? {
                                                    background: "#fee2e2",
                                                    color: "#991b1b",
                                                    textDecoration: "line-through",
                                                  }
                                                : undefined
                                            }
                                          >
                                            {rawText}
                                          </td>
                                        );
                                      })}
                                    </tr>
                                  );
                                })}
                              </tbody>
                            </table>
                          </div>
                        </div>

                        <div>
                          <div style={{ fontSize: "0.78rem", fontWeight: 600, color: "#059669", marginBottom: 4 }}>
                            AFTER (Cleaned &amp; Typed Sample)
                          </div>
                          <div className="table-scroll" style={{ maxHeight: 220 }}>
                            <table>
                              <thead>
                                <tr>
                                  {diff.clean_columns.map((c) => (
                                    <th key={c}>{c}</th>
                                  ))}
                                </tr>
                              </thead>
                              <tbody>
                                {diff.cleaned_sample_rows.slice(0, 5).map((r, rIdx) => {
                                  const rawRow = diff.raw_sample_rows[rIdx] || [];
                                  return (
                                    <tr key={rIdx}>
                                      {diff.clean_columns.map((c, cIdx) => {
                                        const cleanText = String(r[c] ?? "");
                                        const rawText = String(rawRow[cIdx] ?? "");
                                        const isPii = cleanText.startsWith("[REDACTED:");
                                        const changed = rawText !== cleanText;
                                        return (
                                          <td
                                            key={c}
                                            style={
                                              isPii
                                                ? {
                                                    background: "#f3e8ff",
                                                    color: "#6b21a8",
                                                    fontWeight: 600,
                                                  }
                                                : changed
                                                ? {
                                                    background: "#dcfce7",
                                                    color: "#166534",
                                                    fontWeight: 600,
                                                  }
                                                : undefined
                                            }
                                          >
                                            {cleanText}
                                          </td>
                                        );
                                      })}
                                    </tr>
                                  );
                                })}
                              </tbody>
                            </table>
                          </div>
                        </div>
                      </div>
                    </div>
                  ))}
                </div>
              )}

              {/* Final Cleaned Datasheet Preview + Download */}
              {activeJob.status === "completed" && previews.length > 0 && (
                <div className="card-surface">
                  <div className="section-head" style={{ flexWrap: "wrap", gap: 10 }}>
                    <div>
                      <h4 style={{ margin: 0 }}>Final Cleaned &amp; Structured Datasheet</h4>
                      <span style={{ fontSize: "0.8rem", color: "var(--text-secondary)" }}>
                        Previewing up to 50 rows per normalized table
                      </span>
                    </div>
                    <div style={{ display: "flex", gap: 8, flexWrap: "wrap" }}>
                      <a
                        className="btn-ghost"
                        href={api.downloadCleanedUrl(activeJob.job_id, "excel")}
                        target="_blank"
                        rel="noreferrer"
                      >
                        <Download size={14} /> Download Excel (.xlsx)
                      </a>
                      <a
                        className="btn-ghost"
                        href={api.downloadCleanedUrl(activeJob.job_id, "csv")}
                        target="_blank"
                        rel="noreferrer"
                      >
                        <Download size={14} /> Download CSV
                      </a>
                      <button
                        className="btn-primary"
                        onClick={() => onBuildDashboard(activeJob.target_schema)}
                      >
                        <Sparkles size={14} /> Build Dashboard
                      </button>
                    </div>
                  </div>

                  <div className="chip-row" style={{ marginBottom: 12 }}>
                    {previews.map((tp, idx) => (
                      <button
                        key={tp.table_name}
                        className="prompt-chip"
                        style={
                          idx === previewTableIdx
                            ? { background: "var(--accent)", color: "#fff", borderColor: "var(--accent)" }
                            : undefined
                        }
                        onClick={() => setPreviewTableIdx(idx)}
                      >
                        {tp.table_name} ({tp.role} &bull; {tp.total_rows} rows)
                      </button>
                    ))}
                  </div>

                  {activePreview && (
                    <div className="table-scroll">
                      <table>
                        <thead>
                          <tr>
                            {activePreview.columns.map((c) => (
                              <th key={c}>{c}</th>
                            ))}
                          </tr>
                        </thead>
                        <tbody>
                          {activePreview.rows.map((r, rIdx) => (
                            <tr key={rIdx}>
                              {activePreview.columns.map((c) => (
                                <td key={c}>{String(r[c] ?? "")}</td>
                              ))}
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  )}
                </div>
              )}
            </div>
          )}
        </div>
      )}
    </div>
  );
}
