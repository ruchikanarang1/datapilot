import { useState } from "react";
import { MessageSquare, PanelRightClose, PanelRightOpen, Send, Sparkles } from "lucide-react";
import { api, DashboardSpec } from "../api";

interface ChatMessage {
  role: "user" | "assistant";
  text: string;
  sql?: string | null;
}

interface ChatSidebarProps {
  activeDashboardId: string | null;
  connectionId: string | null;
  targetSchema: string;
  onDashboardUpdated: (dash: DashboardSpec) => void;
}

export function ChatSidebar({
  activeDashboardId,
  connectionId,
  targetSchema,
  onDashboardUpdated,
}: ChatSidebarProps) {
  const [collapsed, setCollapsed] = useState(true);
  const [input, setInput] = useState("");
  const [sending, setSending] = useState(false);
  const [messages, setMessages] = useState<ChatMessage[]>([
    {
      role: "assistant",
      text: "Ask me anything about your data, or tell me to add/edit/remove a KPI or chart, or restyle colors (e.g. 'Make it dark emerald and gold').",
    },
  ]);

  const sendMessage = async (textOverride?: string) => {
    const msg = (textOverride ?? input).trim();
    if (!msg || sending) return;
    if (!textOverride) setInput("");

    setMessages((prev) => [...prev, { role: "user", text: msg }]);
    setSending(true);
    try {
      const res = await api.copilotChat({
        message: msg,
        dashboard_id: activeDashboardId,
        connection_id: connectionId,
        target_schema: targetSchema || "public",
      });
      if (res.dashboard) {
        onDashboardUpdated(res.dashboard);
      }
      setMessages((prev) => [
        ...prev,
        { role: "assistant", text: res.reply, sql: res.sql_used },
      ]);
    } catch (err) {
      setMessages((prev) => [
        ...prev,
        { role: "assistant", text: `Error: ${err instanceof Error ? err.message : String(err)}` },
      ]);
    } finally {
      setSending(false);
    }
  };

  if (collapsed) {
    return (
      <button
        onClick={() => setCollapsed(false)}
        title="Open DataPilot Copilot"
        style={{
          position: "fixed",
          right: 22,
          bottom: 22,
          zIndex: 50,
          display: "inline-flex",
          alignItems: "center",
          gap: 8,
          background: "var(--accent)",
          color: "#fff",
          border: "none",
          borderRadius: 999,
          padding: "11px 18px",
          fontWeight: 600,
          fontSize: "0.88rem",
          boxShadow: "var(--shadow-lg)",
          cursor: "pointer",
        }}
      >
        <Sparkles size={16} /> Copilot
      </button>
    );
  }

  return (
    <aside
      style={{
        width: 340,
        flexShrink: 0,
        background: "var(--bg-surface)",
        borderLeft: "1px solid var(--border-soft)",
        display: "flex",
        flexDirection: "column",
        height: "100vh",
        position: "sticky",
        top: 0,
      }}
    >
      <div
        style={{
          height: 62,
          padding: "0 16px",
          borderBottom: "1px solid var(--border-soft)",
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
        }}
      >
        <div style={{ display: "flex", alignItems: "center", gap: 8, fontWeight: 700, fontSize: "0.94rem" }}>
          <Sparkles size={16} color="#6366f1" />
          <span>DataPilot Copilot</span>
        </div>
        <button
          className="btn-ghost"
          style={{ padding: 6, border: "none" }}
          onClick={() => setCollapsed(true)}
          title="Collapse Copilot"
        >
          <PanelRightClose size={17} color="#64748b" />
        </button>
      </div>

      <div
        style={{
          flex: 1,
          overflowY: "auto",
          padding: 14,
          display: "flex",
          flexDirection: "column",
          gap: 10,
        }}
      >
        {messages.map((m, idx) => (
          <div
            key={idx}
            style={{
              padding: "10px 12px",
              borderRadius: 12,
              fontSize: "0.84rem",
              lineHeight: 1.45,
              alignSelf: m.role === "user" ? "flex-end" : "flex-start",
              maxWidth: "90%",
              background: m.role === "user" ? "var(--accent)" : "var(--bg-page)",
              color: m.role === "user" ? "#fff" : "var(--text-primary)",
              border: m.role === "user" ? "none" : "1px solid var(--border-soft)",
            }}
          >
            <div>{m.text}</div>
            {m.sql && (
              <details style={{ marginTop: 6, fontSize: "0.74rem", opacity: 0.85 }}>
                <summary style={{ cursor: "pointer" }}>SQL used</summary>
                <pre style={{ margin: "4px 0 0", whiteSpace: "pre-wrap" }}>{m.sql}</pre>
              </details>
            )}
          </div>
        ))}
      </div>

      <div style={{ padding: "8px 14px 4px", display: "flex", flexWrap: "wrap", gap: 6 }}>
        {["Add a KPI card", "Dark emerald & gold", "Remove last chart"].map((hint) => (
          <button
            key={hint}
            type="button"
            className="prompt-chip"
            style={{ fontSize: "0.72rem", padding: "4px 9px" }}
            onClick={() => setInput(hint)}
          >
            {hint}
          </button>
        ))}
      </div>

      <form
        onSubmit={(e) => {
          e.preventDefault();
          sendMessage();
        }}
        style={{
          padding: 12,
          borderTop: "1px solid var(--border-soft)",
          display: "flex",
          gap: 8,
        }}
      >
        <input
          className="input-light"
          value={input}
          onChange={(e) => setInput(e.target.value)}
          placeholder="Ask, add/edit/remove, or restyle..."
        />
        <button className="send-circle" type="submit" disabled={sending}>
          <Send size={15} />
        </button>
      </form>
    </aside>
  );
}
