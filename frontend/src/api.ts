export const API_BASE = import.meta.env.VITE_API_URL || "/api";

export interface ConnectionInfo {
  connection_id: string;
  name: string;
  dialect: "postgresql" | "mysql" | "mssql" | "sqlite" | "duckdb";
  database: string;
  read_only: boolean;
  allowed_schemas: string[];
  created_at: string;
}

export interface ConnectionCreatePayload {
  name: string;
  dialect: ConnectionInfo["dialect"];
  host?: string;
  port?: number;
  database: string;
  username?: string;
  password?: string;
  url_override?: string;
  read_only?: boolean;
  allowed_schemas?: string[];
}

export interface PipelineEvent {
  timestamp: string;
  stage: string;
  message: string;
  details: Record<string, unknown>;
}

export interface RedactedColumnProfile {
  column_name: string;
  original_name: string;
  inferred_sql_type: string;
  null_pct: number;
  distinct_count: number;
  is_candidate_key: boolean;
  is_pii: boolean;
  pii_category: string;
  cleaning_notes: string[];
}

export interface SheetProfile {
  sheet_id: string;
  source_file: string;
  sheet_name: string;
  row_count: number;
  column_count: number;
  duplicate_rows_removed: number;
  footer_rows_stripped: number;
  columns: RedactedColumnProfile[];
}

export interface TablePreview {
  table_name: string;
  role: string;
  columns: string[];
  rows: Record<string, unknown>[];
  total_rows: number;
}

export interface SheetDiff {
  sheet_name: string;
  raw_headers: string[];
  clean_columns: string[];
  raw_sample_rows: unknown[][];
  cleaned_sample_rows: Record<string, unknown>[];
  duplicate_rows_removed: number;
  footer_rows_stripped: number;
}

export interface ETLReport {
  job_id: string;
  status: string;
  dataset_slug: string;
  target_schema: string;
  sheets_processed: number;
  total_rows_loaded: number;
  quarantined_rows: number;
  warnings: string[];
  events?: PipelineEvent[];
  sheet_profiles?: SheetProfile[];
  sheet_diffs?: SheetDiff[];
  table_previews?: TablePreview[];
  human_report?: string[];
  pause_reason?: string | null;
  error?: string | null;
  tables_created: Array<{
    table_name: string;
    role: string;
    rows_loaded: number;
    quarantined_rows: number;
  }>;
}

export interface ThemeConfig {
  name: string;
  mode: string;
  palette: string[];
  background_color: string;
  surface_color: string;
  border_color: string;
  text_primary: string;
  text_secondary: string;
  accent_color: string;
  card_radius_px: number;
}

export interface KPICardSpec {
  kpi_id: string;
  title: string;
  subtitle: string;
  formatted_value: string;
  accent_color?: string;
  error?: string | null;
}

export interface ChartSpec {
  chart_id: string;
  title: string;
  subtitle: string;
  chart_type: string;
  col_span: number;
  columns: string[];
  rows: Record<string, unknown>[];
  row_count: number;
  echarts_option: Record<string, unknown>;
  insight_note: string;
  error?: string | null;
}

export interface DashboardSpec {
  dashboard_id: string;
  title: string;
  description: string;
  executive_summary: string;
  mode: string;
  connection_id?: string | null;
  target_schema: string;
  theme: ThemeConfig;
  kpis: KPICardSpec[];
  charts: ChartSpec[];
  warnings: string[];
}

export interface AuthUser {
  user_id: string;
  email: string;
  name: string;
  workspace: string;
  auth_provider: string;
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(`${API_BASE}${path}`, {
    ...init,
    credentials: "include",
  });
  if (!res.ok) {
    const body = await res.text();
    throw new Error(body || `HTTP ${res.status}`);
  }
  return res.json() as Promise<T>;
}

export const api = {
  me: () => request<AuthUser>("/auth/me"),
  login: (payload: { email: string; password: string }) =>
    request<AuthUser>("/auth/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    }),
  register: (payload: {
    email: string;
    password: string;
    name: string;
    workspace: string;
  }) =>
    request<AuthUser>("/auth/register", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    }),
  logout: () => request<{ ok: boolean }>("/auth/logout", { method: "POST" }),
  googleLoginUrl: `${API_BASE}/auth/google/login`,
  listConnections: () => request<ConnectionInfo[]>("/connections"),
  createConnection: (payload: ConnectionCreatePayload) =>
    request<{ connection: ConnectionInfo }>("/connections", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    }),
  deleteConnection: (id: string) =>
    request(`/connections/${id}`, { method: "DELETE" }),
  getConnectionSchema: (id: string) =>
    request<{ connection_id: string; dialect: string; tables: Record<string, unknown> }>(
      `/connections/${id}/schema`
    ),

  uploadExcelBatch: (files: File[], datasetSlug: string) => {
    const form = new FormData();
    files.forEach((f) => form.append("files", f));
    form.append("dataset_slug", datasetSlug);
    return request<ETLReport>("/ingestion/upload", { method: "POST", body: form });
  },
  importCloudUrl: (payload: {
    url: string;
    dataset_slug: string;
    source_type: "google_sheets" | "google_drive";
  }) =>
    request<ETLReport>("/ingestion/import-url", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    }),
  listJobs: () => request<ETLReport[]>("/ingestion/jobs"),
  getJob: (jobId: string) => request<ETLReport>(`/ingestion/jobs/${jobId}`),
  resumeJob: (jobId: string, useLlm = true) =>
    request<ETLReport>(`/ingestion/jobs/${jobId}/resume`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ use_llm: useLlm }),
    }),
  streamJobUrl: (jobId: string) => `${API_BASE}/ingestion/jobs/${jobId}/stream`,
  downloadCleanedUrl: (jobId: string, fmt: "excel" | "csv") =>
    `${API_BASE}/ingestion/jobs/${jobId}/download/${fmt}`,

  listDashboards: () => request<DashboardSpec[]>("/dashboards"),
  generateAutoDashboard: (payload: {
    connection_id?: string | null;
    target_schema: string;
    style_prompt?: string;
    focus_topic?: string;
  }) =>
    request<DashboardSpec>("/dashboards/auto", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    }),
  createCustomChart: (payload: {
    prompt: string;
    dashboard_id?: string | null;
    connection_id?: string | null;
    target_schema: string;
    style_prompt?: string;
  }) =>
    request<DashboardSpec>("/dashboards/custom", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    }),
  restyleDashboard: (dashboardId: string, stylePrompt: string) =>
    request<DashboardSpec>(`/dashboards/${dashboardId}/theme`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ style_prompt: stylePrompt }),
    }),
  copilotChat: (payload: {
    message: string;
    dashboard_id?: string | null;
    connection_id?: string | null;
    target_schema: string;
  }) =>
    request<{
      reply: string;
      intent: string;
      dashboard?: DashboardSpec | null;
      sql_used?: string | null;
    }>("/chat", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    }),
  exportUrl: (
    dashboardId: string,
    fmt: "html" | "json" | "csv" | "markdown" | "excel" | "powerbi"
  ) => `${API_BASE}/dashboards/${dashboardId}/export/${fmt}`,

  // Google Drive & Live Google Sheets
  getGoogleDriveAuthorizeUrl: () =>
    request<{ authorize_url: string }>("/integrations/google/authorize"),
  listGoogleAccounts: () =>
    request<GoogleAccountConnection[]>("/integrations/google/accounts"),
  disconnectGoogleAccount: (accountId: string) =>
    request<{ disconnected: string }>(`/integrations/google/accounts/${accountId}`, {
      method: "DELETE",
    }),
  browseGoogleDriveFiles: (accountId: string, q?: string, pageToken?: string) => {
    const params = new URLSearchParams({ account_id: accountId });
    if (q) params.set("q", q);
    if (pageToken) params.set("page_token", pageToken);
    return request<{ files: DriveFileSummary[]; next_page_token?: string | null }>(
      `/integrations/google/drive/files?${params.toString()}`
    );
  },
  getGoogleDriveFileDetail: (accountId: string, fileId: string) =>
    request<DriveFileDetail>(
      `/integrations/google/drive/files/${fileId}?account_id=${encodeURIComponent(accountId)}`
    ),
  connectGoogleSheets: (payload: {
    account_id: string;
    spreadsheets: { spreadsheet_id: string; tab_ids?: number[]; dataset_slug?: string }[];
    use_llm?: boolean;
  }) =>
    request<GoogleSheetConnection[]>("/integrations/google/sheets/connect", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    }),
  listGoogleSheetConnections: () =>
    request<GoogleSheetConnection[]>("/integrations/google/sheets/connections"),
  syncGoogleSheetConnection: (connectionId: string) =>
    request<{ connection_id: string; status: string }>(
      `/integrations/google/sheets/connections/${connectionId}/sync`,
      { method: "POST" }
    ),
  disconnectGoogleSheetConnection: (connectionId: string) =>
    request<{ disconnected: string }>(
      `/integrations/google/sheets/connections/${connectionId}`,
      { method: "DELETE" }
    ),
};

export interface GoogleAccountConnection {
  account_id: string;
  user_id: string;
  workspace: string;
  google_email: string;
  google_sub: string;
  scopes: string[];
  status: string;
  created_at: string;
  updated_at: string;
}

export interface DriveTabInfo {
  sheet_id: number;
  title: string;
  index: number;
  row_count: number;
  column_count: number;
}

export interface DriveFileSummary {
  file_id: string;
  name: string;
  mime_type: string;
  is_google_sheet: boolean;
  modified_time?: string | null;
  owners: string[];
  trashed: boolean;
  web_view_link?: string | null;
}

export interface DriveFileDetail extends DriveFileSummary {
  tabs: DriveTabInfo[];
}

export interface GoogleSheetConnection {
  connection_id: string;
  account_id: string;
  user_id: string;
  workspace: string;
  spreadsheet_id: string;
  spreadsheet_name: string;
  selected_tab_ids: number[];
  selected_tab_names: string[];
  dataset_slug: string;
  target_schema: string;
  initial_job_id?: string | null;
  last_successful_sync_at?: string | null;
  last_observed_version?: string | null;
  last_snapshot_hash?: string | null;
  sync_status: string;
  pending_changes_count: number;
  retry_count: number;
  last_error?: string | null;
  sync_enabled: boolean;
  schema_version: number;
  created_at: string;
  updated_at: string;
}
