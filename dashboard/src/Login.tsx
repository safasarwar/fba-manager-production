import { useState, type FormEvent } from "react";
import { api, ApiError, type Me } from "./api";

export function Login({ onLogin }: { onLogin: (me: Me) => void }) {
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const submit = async (e: FormEvent) => {
    e.preventDefault();
    setBusy(true); setError(null);
    try {
      onLogin(await api.login(username, password));
    } catch (err) {
      setError(err instanceof ApiError && err.status === 429
        ? "Too many failed attempts. Wait a few minutes and try again."
        : err instanceof ApiError && err.status === 401
          ? "Invalid username or password."
          : `Login failed: ${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setPassword("");
      setBusy(false);
    }
  };

  return (
    <div className="login-wrap">
      <form className="card login" onSubmit={submit}>
        <h1>FBA Manager</h1>
        <p className="muted small">Sign in to continue. Accounts are created by an administrator.</p>
        <div className="field">
          <label htmlFor="login-user">Username</label>
          <input id="login-user" autoComplete="username" autoFocus required value={username}
                 onChange={(e) => setUsername(e.target.value)} />
        </div>
        <div className="field">
          <label htmlFor="login-pass">Password</label>
          <input id="login-pass" type="password" autoComplete="current-password" required
                 value={password} onChange={(e) => setPassword(e.target.value)} />
        </div>
        {error && <div className="error-box" role="alert">{error}</div>}
        <button className="btn primary" type="submit" disabled={busy || !username || !password}>
          {busy ? "Signing in…" : "Sign in"}
        </button>
      </form>
    </div>
  );
}
