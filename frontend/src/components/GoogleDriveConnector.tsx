import { useEffect, useState } from "react";
import {
  CheckSquare,
  Cloud,
  FileSpreadsheet,
  Loader2,
  RefreshCw,
  Search,
  Sparkles,
  Square,
  Trash2,
  Unlink,
} from "lucide-react";
import {
  api,
  DriveFileSummary,
  DriveTabInfo,
  GoogleAccountConnection,
  GoogleSheetConnection,
} from "../api";

interface GoogleDriveConnectorProps {
  onIngestionStarted: (targetSchema: string, jobId?: string | null) => void;
  onBuildDashboard: (targetSchema: string) => void;
}

export function GoogleDriveConnector({
  onIngestionStarted,
  onBuildDashboard,
}: GoogleDriveConnectorProps) {
  const [accounts, setAccounts] = useState<GoogleAccountConnection[]>([]);
  const [selectedAccountId, setSelectedAccountId] = useState<string>("");
  const [sheetConns, setSheetConns] = useState<GoogleSheetConnection[]>([]);
  const [files, setFiles] = useState<DriveFileSummary[]>([]);
  const [nextPageToken, setNextPageToken] = useState<string | null>(null);
  const [searchQuery, setSearchQuery] = useState("");
  const [loadingFiles, setLoadingFiles] = useState(false);

  const [selectedIds, setSelectedIds] = useState<Set<string>>(new Set());
  const [tabsByFile, setTabsByFile] = useState<Record<string, DriveTabInfo[]>>({});
  const [selectedTabsByFile, setSelectedTabsByFile] = useState<Record<string, Set<number>>>({});
  const [slugByFile, setSlugByFile] = useState<Record<string, string>>({});
  const [connecting, setConnecting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const loadState = async () => {
    try {
      const [accs, conns] = await Promise.all([
        api.listGoogleAccounts(),
        api.listGoogleSheetConnections(),
      ]);
      setAccounts(accs);
      setSheetConns(conns);
      if (accs.length > 0 && !selectedAccountId) {
        setSelectedAccountId(accs[0].account_id);
      }
    } catch {
      // Ignore if unauthenticated or Drive not yet configured
    }
  };

  useEffect(() => {
    void loadState();
  }, []);

  // Poll sync status while any connected spreadsheet is pending_initial, dirty, or syncing
  useEffect(() => {
    const hasActive = sheetConns.some(
      (s) => s.sync_status === "pending_initial" || s.sync_status === "dirty" || s.sync_status === "syncing"
    );
    if (!hasActive) return;
    const timer = setInterval(() => {
      void loadState();
    }, 2500);
    return () => clearInterval(timer);
  }, [sheetConns]);

  const browseFiles = async (accountId: string, q?: string, pageToken?: string, append = false) => {
    if (!accountId) return;
    setLoadingFiles(true);
    setError(null);
    try {
      const res = await api.browseGoogleDriveFiles(accountId, q, pageToken);
      setFiles((prev) => (append ? [...prev, ...res.files] : res.files));
      setNextPageToken(res.next_page_token || null);
    } catch (err) {
      setError(String(err));
    } finally {
      setLoadingFiles(false);
    }
  };

  useEffect(() => {
    if (selectedAccountId) {
      void browseFiles(selectedAccountId, searchQuery);
    }
  }, [selectedAccountId]);

  const handleAuthorize = async () => {
    setError(null);
    try {
      const { authorize_url } = await api.getGoogleDriveAuthorizeUrl();
      window.location.href = authorize_url;
    } catch (err) {
      setError(String(err));
    }
  };

  const toggleSelectFile = async (file: DriveFileSummary) => {
    const next = new Set(selectedIds);
    if (next.has(file.file_id)) {
      next.delete(file.file_id);
      setSelectedIds(next);
      return;
    }
    next.add(file.file_id);
    setSelectedIds(next);

    if (!tabsByFile[file.file_id] && selectedAccountId) {
      try {
        const detail = await api.getGoogleDriveFileDetail(selectedAccountId, file.file_id);
        setTabsByFile((prev) => ({ ...prev, [file.file_id]: detail.tabs }));
        setSelectedTabsByFile((prev) => ({
          ...prev,
          [file.file_id]: new Set(detail.tabs.map((t) => t.sheet_id)),
        }));
      } catch (err) {
        setError(String(err));
      }
    }
  };

  const toggleTab = (fileId: string, tabId: number) => {
    setSelectedTabsByFile((prev) => {
      const cur = new Set(prev[fileId] || []);
      if (cur.has(tabId)) cur.delete(tabId);
      else cur.add(tabId);
      return { ...prev, [fileId]: cur };
    });
  };

  const handleConnectSelected = async () => {
    if (!selectedAccountId || selectedIds.size === 0) return;
    setConnecting(true);
    setError(null);
    try {
      const spreadsheets = Array.from(selectedIds).map((sid) => ({
        spreadsheet_id: sid,
        tab_ids: selectedTabsByFile[sid] ? Array.from(selectedTabsByFile[sid]) : undefined,
        dataset_slug: slugByFile[sid] || undefined,
      }));
      const created = await api.connectGoogleSheets({
        account_id: selectedAccountId,
        spreadsheets,
        use_llm: true,
      });
      setSelectedIds(new Set());
      await loadState();
      if (created.length > 0) {
        onIngestionStarted(created[0].target_schema, created[0].initial_job_id);
      }
    } catch (err) {
      setError(String(err));
    } finally {
      setConnecting(false);
    }
  };

  return (
    <div className="card-surface" style={{ marginTop: 20 }}>
      <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", marginBottom: 14 }}>
        <div style={{ display: "flex", alignItems: "center", gap: 10 }}>
          <Cloud size={20} color="#6366f1" />
          <div>
            <h3 style={{ margin: 0, fontSize: 16 }}>Google Drive & Live Google Sheets</h3>
            <p style={{ margin: 0, fontSize: 12, color: "#64748b" }}>
              Connect Google Drive, browse spreadsheets & tabs, run full DataPilot cleaning, and keep datasets synced automatically.
            </p>
          </div>
        </div>
        <button className="btn-primary" onClick={handleAuthorize} type="button">
          + Connect Google Drive
        </button>
      </div>

      {error && (
        <div style={{ padding: "8px 12px", borderRadius: 8, background: "#fef2f2", color: "#b91c1c", fontSize: 13, marginBottom: 12 }}>
          {error}
        </div>
      )}

      {accounts.length > 0 && (
        <div style={{ marginBottom: 16 }}>
          <div style={{ display: "flex", gap: 8, flexWrap: "wrap", alignItems: "center", marginBottom: 10 }}>
            <span style={{ fontSize: 12, fontWeight: 600, color: "#475569" }}>Connected Account:</span>
            {accounts.map((acc) => (
              <div
                key={acc.account_id}
                style={{
                  display: "inline-flex",
                  alignItems: "center",
                  gap: 6,
                  padding: "4px 10px",
                  borderRadius: 999,
                  border: selectedAccountId === acc.account_id ? "1px solid #6366f1" : "1px solid #e2e8f0",
                  background: selectedAccountId === acc.account_id ? "#eef2ff" : "#fff",
                  fontSize: 12,
                  cursor: "pointer",
                }}
                onClick={() => setSelectedAccountId(acc.account_id)}
              >
                <span>{acc.google_email}</span>
                <button
                  type="button"
                  title="Disconnect Google Account"
                  onClick={async (e) => {
                    e.stopPropagation();
                    await api.disconnectGoogleAccount(acc.account_id);
                    await loadState();
                  }}
                  style={{ border: "none", background: "transparent", cursor: "pointer", color: "#64748b", padding: 0 }}
                >
                  <Unlink size={12} />
                </button>
              </div>
            ))}
          </div>

          <div style={{ display: "flex", gap: 8, marginBottom: 10 }}>
            <div style={{ position: "relative", flex: 1 }}>
              <input
                className="input-light"
                placeholder="Search spreadsheets in Google Drive..."
                value={searchQuery}
                onChange={(e) => setSearchQuery(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === "Enter") void browseFiles(selectedAccountId, searchQuery);
                }}
              />
            </div>
            <button
              className="btn-ghost"
              type="button"
              onClick={() => browseFiles(selectedAccountId, searchQuery)}
              disabled={loadingFiles}
            >
              <Search size={14} /> Search
            </button>
          </div>

          {loadingFiles && files.length === 0 ? (
            <div style={{ padding: 16, fontSize: 13, color: "#64748b", display: "flex", alignItems: "center", gap: 8 }}>
              <Loader2 size={15} className="spin" /> Loading Google Drive spreadsheets...
            </div>
          ) : (
            <div style={{ border: "1px solid #e2e8f0", borderRadius: 10, maxHeight: 280, overflowY: "auto" }}>
              {files.length === 0 ? (
                <div style={{ padding: 14, fontSize: 13, color: "#64748b" }}>No Google Sheets found.</div>
              ) : (
                files.map((f) => {
                  const checked = selectedIds.has(f.file_id);
                  const tabs = tabsByFile[f.file_id] || [];
                  const tabSel = selectedTabsByFile[f.file_id];
                  return (
                    <div key={f.file_id} style={{ padding: "10px 12px", borderBottom: "1px solid #f1f5f9" }}>
                      <div
                        style={{ display: "flex", alignItems: "center", justifyContent: "space-between", cursor: "pointer" }}
                        onClick={() => toggleSelectFile(f)}
                      >
                        <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
                          {checked ? <CheckSquare size={16} color="#6366f1" /> : <Square size={16} color="#94a3b8" />}
                          <FileSpreadsheet size={16} color="#16a34a" />
                          <div>
                            <div style={{ fontSize: 13, fontWeight: 600 }}>{f.name}</div>
                            <div style={{ fontSize: 11, color: "#64748b" }}>
                              ID: {f.file_id} {f.modified_time ? `• Modified ${new Date(f.modified_time).toLocaleString()}` : ""}
                            </div>
                          </div>
                        </div>
                        {f.owners[0] && <span style={{ fontSize: 11, color: "#64748b" }}>{f.owners[0]}</span>}
                      </div>

                      {checked && (
                        <div style={{ marginTop: 8, paddingLeft: 24, display: "flex", flexDirection: "column", gap: 6 }}>
                          <input
                            className="input-light"
                            style={{ maxWidth: 280, fontSize: 12, padding: "4px 8px" }}
                            placeholder="Optional dataset slug (e.g. sales_sheet)"
                            value={slugByFile[f.file_id] || ""}
                            onChange={(e) => setSlugByFile((p) => ({ ...p, [f.file_id]: e.target.value }))}
                          />
                          {tabs.length > 0 && (
                            <div style={{ display: "flex", gap: 6, flexWrap: "wrap" }}>
                              {tabs.map((t) => {
                                const tChecked = tabSel?.has(t.sheet_id) ?? true;
                                return (
                                  <button
                                    key={t.sheet_id}
                                    type="button"
                                    onClick={() => toggleTab(f.file_id, t.sheet_id)}
                                    style={{
                                      fontSize: 11,
                                      padding: "3px 8px",
                                      borderRadius: 6,
                                      border: tChecked ? "1px solid #6366f1" : "1px solid #cbd5e1",
                                      background: tChecked ? "#eef2ff" : "#f8fafc",
                                      color: tChecked ? "#4338ca" : "#64748b",
                                      cursor: "pointer",
                                    }}
                                  >
                                    {t.title} ({t.row_count}×{t.column_count})
                                  </button>
                                );
                              })}
                            </div>
                          )}
                        </div>
                      )}
                    </div>
                  );
                })
              )}
            </div>
          )}

          <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", marginTop: 10 }}>
            <div>
              {nextPageToken && (
                <button
                  className="btn-ghost"
                  type="button"
                  onClick={() => browseFiles(selectedAccountId, searchQuery, nextPageToken, true)}
                >
                  Load More
                </button>
              )}
            </div>
            <button
              className="btn-primary"
              type="button"
              disabled={selectedIds.size === 0 || connecting}
              onClick={handleConnectSelected}
            >
              {connecting ? "Connecting & Starting Pipeline..." : `Import ${selectedIds.size} Selected Spreadsheet(s)`}
            </button>
          </div>
        </div>
      )}

      {sheetConns.length > 0 && (
        <div style={{ marginTop: 14 }}>
          <h4 style={{ margin: "0 0 8px", fontSize: 14 }}>Connected Live Spreadsheets</h4>
          <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
            {sheetConns.map((sc) => (
              <div
                key={sc.connection_id}
                style={{
                  border: "1px solid #e2e8f0",
                  borderRadius: 10,
                  padding: "10px 12px",
                  display: "flex",
                  justifyContent: "space-between",
                  alignItems: "center",
                  gap: 12,
                }}
              >
                <div>
                  <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
                    <strong style={{ fontSize: 13 }}>{sc.spreadsheet_name}</strong>
                    <span
                      style={{
                        fontSize: 11,
                        padding: "2px 8px",
                        borderRadius: 999,
                        background: sc.sync_status === "synced" ? "#dcfce7" : sc.sync_status === "dirty" ? "#fef3c7" : "#f1f5f9",
                        color: sc.sync_status === "synced" ? "#166534" : sc.sync_status === "dirty" ? "#92400e" : "#475569",
                      }}
                    >
                      {sc.sync_status}
                    </span>
                    {sc.pending_changes_count > 0 && (
                      <span style={{ fontSize: 11, color: "#b45309" }}>{sc.pending_changes_count} pending</span>
                    )}
                  </div>
                  <div style={{ fontSize: 11, color: "#64748b", marginTop: 2 }}>
                    Tabs: {sc.selected_tab_names.join(", ") || "All"} • Schema: <code>{sc.target_schema}</code>
                    {sc.last_successful_sync_at ? ` • Last sync: ${new Date(sc.last_successful_sync_at).toLocaleString()}` : ""}
                  </div>
                  {sc.last_error && (
                    <div style={{ fontSize: 11, color: "#b91c1c", marginTop: 2 }}>{sc.last_error}</div>
                  )}
                </div>
                <div style={{ display: "flex", gap: 6 }}>
                  <button
                    className="btn-ghost"
                    type="button"
                    onClick={async () => {
                      await api.syncGoogleSheetConnection(sc.connection_id);
                      await loadState();
                    }}
                  >
                    <RefreshCw size={13} /> Sync Now
                  </button>
                  {sc.sync_status === "synced" && (
                    <button
                      className="btn-primary"
                      type="button"
                      onClick={() => onBuildDashboard(sc.target_schema)}
                    >
                      <Sparkles size={13} /> Dashboard
                    </button>
                  )}
                  <button
                    className="btn-ghost"
                    type="button"
                    title="Disconnect"
                    onClick={async () => {
                      await api.disconnectGoogleSheetConnection(sc.connection_id);
                      await loadState();
                    }}
                  >
                    <Trash2 size={13} />
                  </button>
                </div>
              </div>
            ))}
          </div>
        </div>
      )}
    </div>
  );
}
