import { useState } from "react";
import { ArrowRight, Sparkles } from "lucide-react";
import { api, AuthUser } from "../api";

export type UserSession = AuthUser;

interface LoginViewProps {
  onLogin: (user: UserSession) => void;
}

export function LoginView({ onLogin }: LoginViewProps) {
  const [mode, setMode] = useState<"login" | "register">("login");
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [name, setName] = useState("");
  const [workspace, setWorkspace] = useState("Acme Distributors");
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    setSubmitting(true);
    setError(null);
    try {
      const user =
        mode === "register"
          ? await api.register({ email, password, name, workspace })
          : await api.login({ email, password });
      onLogin(user);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div className="auth-page">
      <div className="auth-card">
        <div className="brand-row">
          <div className="brand-mark">
            <Sparkles size={17} />
          </div>
          <span>DataPilot</span>
        </div>

        <h1 className="auth-title">
          {mode === "login" ? "Welcome back" : "Create your account"}
        </h1>
        <p className="auth-sub">
          Sign in to clean data, query databases, and build executive dashboards.
        </p>

        {error && <div className="error-banner">{error}</div>}

        <form className="stack-form" onSubmit={handleSubmit}>
          {mode === "register" && (
            <>
              <div>
                <label className="field-label">Full Name</label>
                <input
                  className="input-light"
                  required
                  value={name}
                  onChange={(e) => setName(e.target.value)}
                  placeholder="Ruchika Narang"
                />
              </div>
              <div>
                <label className="field-label">Workspace / Company</label>
                <input
                  className="input-light"
                  required
                  value={workspace}
                  onChange={(e) => setWorkspace(e.target.value)}
                  placeholder="Acme Distributors"
                />
              </div>
            </>
          )}

          <div>
            <label className="field-label">Work Email</label>
            <input
              className="input-light"
              type="email"
              required
              value={email}
              onChange={(e) => setEmail(e.target.value)}
              placeholder="you@company.com"
            />
          </div>

          <div>
            <label className="field-label">Password</label>
            <input
              className="input-light"
              type="password"
              required
              minLength={mode === "register" ? 8 : 1}
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              placeholder={mode === "register" ? "At least 8 characters" : "Enter password"}
            />
          </div>

          <button className="btn-primary" type="submit" disabled={submitting}>
            {submitting
              ? "Please wait..."
              : mode === "login"
                ? "Sign In"
                : "Create Account"}{" "}
            <ArrowRight size={16} />
          </button>
        </form>

        <div className="divider-text">or</div>

        <button
          type="button"
          className="btn-ghost"
          style={{ width: "100%" }}
          onClick={() => {
            window.location.href = api.googleLoginUrl;
          }}
        >
          Continue with Google
        </button>

        <div style={{ textAlign: "center", marginTop: 18 }}>
          <button
            type="button"
            className="skip-link"
            onClick={() => {
              setError(null);
              setMode(mode === "login" ? "register" : "login");
            }}
          >
            {mode === "login"
              ? "Need an account? Create one"
              : "Already have an account? Sign in"}
          </button>
        </div>
      </div>
    </div>
  );
}
