import React, { useState } from "react";
import { Database, FileSpreadsheet, Lock } from "lucide-react";
import { BrandMark } from "../components/common/BrandMark";
import type { ThemeMode } from "../components/shell/AppShell";

export interface AuthScreenProps {
  setupRequired: boolean;
  dataMode?: "real" | "sample";
  themeMode?: ThemeMode;
  onCycleTheme?: () => void;
  onAuthenticated: () => void;
}

async function responseError(response: Response, fallback: string): Promise<string> {
  try {
    const body = await response.json();
    if (body && typeof body.detail === "string" && body.detail) return body.detail;
  } catch {
    // Keep a useful fallback for non-JSON proxy errors.
  }
  return `${fallback} (${response.status})`;
}

export const AuthScreen: React.FC<AuthScreenProps> = ({
  setupRequired,
  dataMode = "real",
  themeMode = "system",
  onCycleTheme,
  onAuthenticated,
}) => {
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [confirmPassword, setConfirmPassword] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const submit = async (event: React.FormEvent) => {
    event.preventDefault();
    setError(null);
    if (setupRequired && password !== confirmPassword) {
      setError("The passwords do not match.");
      return;
    }
    setBusy(true);
    try {
      const response = await fetch(setupRequired ? "/api/auth/setup" : "/api/auth/login", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ username, password }),
      });
      if (!response.ok) throw new Error(await responseError(response, "Could not sign in"));
      onAuthenticated();
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "Authentication failed.");
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="min-h-screen grid grid-cols-1 lg:grid-cols-[1.05fr_1fr] bg-[var(--cv-surface)] text-[var(--cv-ink)]">
      <section className="relative overflow-hidden bg-[#17223f] text-[#f4ecdc] p-8 sm:p-12 lg:p-16 flex flex-col justify-between">
        <div className="flex items-center gap-3">
          <BrandMark size={38} />
          <div>
            <div className="text-[18px] font-semibold tracking-tight text-white">Chavanni</div>
            <div className="text-[10px] uppercase tracking-[0.14em] text-[#c3bca8]">
              Indian Family Wealth Ledger
            </div>
          </div>
        </div>
        <div className="my-10 max-w-md space-y-6">
          <h1 className="font-serif-display text-[30px] sm:text-[36px] leading-[1.18] text-white">
            Your family&apos;s money, accounted on your own ledger.
          </h1>
          <p className="text-[14px] leading-relaxed text-[#cfc7b4]">
            Mutual funds, stocks, ETFs, SGBs, EPF and PPF across every family PAN. Stored on your
            computer, with tax worksheets you can check.
          </p>
          <ul className="space-y-3 pt-2 text-[13px] text-[#e6dfcf]">
            <li className="flex items-start gap-2.5">
              <Database className="w-4 h-4 text-[#dfa74b] shrink-0 mt-0.5" />
              <span><strong className="text-white">Private ledger:</strong> review, edit or reverse every transaction.</span>
            </li>
            <li className="flex items-start gap-2.5">
              <FileSpreadsheet className="w-4 h-4 text-[#dfa74b] shrink-0 mt-0.5" />
              <span><strong className="text-white">Multi-PAN tax:</strong> tax worksheets across your family.</span>
            </li>
            <li className="flex items-start gap-2.5">
              <Lock className="w-4 h-4 text-[#dfa74b] shrink-0 mt-0.5" />
              <span><strong className="text-white">Local-first:</strong> your financial data stays on your computer.</span>
            </li>
          </ul>
        </div>
        <div className="text-[12px] text-[#a7a08f]">Self-hosted · No telemetry · Owner account protected</div>
      </section>

      <section className="relative flex flex-col items-center justify-center gap-4 px-6 py-6 sm:p-10">
        {onCycleTheme && (
          <button
            type="button"
            onClick={onCycleTheme}
            title={`Theme: ${themeMode}`}
            className="self-end sm:absolute sm:top-5 sm:right-5 px-2.5 py-1.5 rounded-[2px] border border-[var(--cv-rule)] text-[12px] text-[var(--cv-ink-muted)]"
          >
            {themeMode}
          </button>
        )}
        <form onSubmit={submit} className="w-full max-w-md cv-card p-6 sm:p-8 space-y-5">
          {dataMode === "sample" && (
            <div role="status" className="p-3 border border-[var(--cv-gold)]/60 bg-[var(--cv-gold-soft)] text-[12.5px]">
              Sample data is active. Sign in to explore it or leave sample data from inside the app.
            </div>
          )}
          <div>
            <div className="text-[11px] font-semibold uppercase tracking-wider text-[var(--cv-accent)]">
              {setupRequired ? "First-time setup" : "Owner sign in"}
            </div>
            <h2 className="text-[20px] font-semibold tracking-tight mt-1">
              {setupRequired ? "Create your owner account" : "Unlock your ledger"}
            </h2>
            <p className="text-[13px] text-[var(--cv-ink-muted)] mt-1 leading-relaxed">
              {setupRequired
                ? "Choose a username and password. This is the only account for this installation."
                : "Enter your owner username and password to continue."}
            </p>
          </div>
          <label className="block text-[12px] font-semibold text-[var(--cv-ink-muted)]">
            Username
            <input
              autoComplete="username"
              value={username}
              onChange={(event) => setUsername(event.target.value)}
              minLength={3}
              maxLength={64}
              pattern="[A-Za-z0-9][A-Za-z0-9._-]{2,63}"
              required
              className="mt-1.5 w-full px-3 py-2 rounded-[2px] border border-[var(--cv-rule-strong)] bg-[var(--cv-surface)] text-[14px]"
            />
          </label>
          <label className="block text-[12px] font-semibold text-[var(--cv-ink-muted)]">
            Password
            <input
              type="password"
              autoComplete={setupRequired ? "new-password" : "current-password"}
              value={password}
              onChange={(event) => setPassword(event.target.value)}
              minLength={setupRequired ? 12 : 1}
              maxLength={1024}
              required
              className="mt-1.5 w-full px-3 py-2 rounded-[2px] border border-[var(--cv-rule-strong)] bg-[var(--cv-surface)] text-[14px]"
            />
          </label>
          {setupRequired && (
            <label className="block text-[12px] font-semibold text-[var(--cv-ink-muted)]">
              Confirm password
              <input
                type="password"
                autoComplete="new-password"
                value={confirmPassword}
                onChange={(event) => setConfirmPassword(event.target.value)}
                minLength={12}
                maxLength={1024}
                required
                className="mt-1.5 w-full px-3 py-2 rounded-[2px] border border-[var(--cv-rule-strong)] bg-[var(--cv-surface)] text-[14px]"
              />
            </label>
          )}
          {error && (
            <div role="alert" className="p-3 border border-[var(--cv-error)] bg-[var(--cv-error-soft)] text-[var(--cv-error)] text-[12.5px]">
              {error}
            </div>
          )}
          <button
            type="submit"
            disabled={busy}
            className="w-full py-2.5 px-4 rounded-[2px] bg-[var(--cv-accent)] hover:bg-[var(--cv-accent-hover)] text-[var(--cv-accent-ink)] font-semibold text-[14px] disabled:opacity-60"
          >
            {busy ? "Please wait…" : setupRequired ? "Create owner account" : "Sign in"}
          </button>
          {setupRequired && (
            <p className="text-[11px] leading-relaxed text-[var(--cv-ink-muted)]">
              Use at least 12 characters. Your password is stored as a one-way scrypt hash, never as plain text.
            </p>
          )}
        </form>
      </section>
    </div>
  );
};
