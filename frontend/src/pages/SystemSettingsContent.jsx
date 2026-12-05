import React, { useCallback, useEffect, useState } from "react";
import {
  Activity,
  Bot,
  Eye,
  EyeOff,
  KeyRound,
  Lock,
  Phone,
  RefreshCw,
  ShieldCheck,
  User,
  Volume2,
} from "lucide-react";
import { adminApi, isAbortError } from "../api/client";
import { useAuth } from "../auth/rbac";
import { ErrorBanner, PageHeader, StatusBadge } from "../components/ui/ConsolePrimitives";

function formatNumber(n) {
  const num = Number(n ?? 0);
  return Number.isFinite(num) ? num.toLocaleString() : "0";
}

export function SystemSettingsContent() {
  const { user } = useAuth();
  const [runtime, setRuntime] = useState(null);
  const [runtimeLoading, setRuntimeLoading] = useState(true);
  const [runtimeError, setRuntimeError] = useState("");
  const [reloadTick, setReloadTick] = useState(0);

  // Sarvam API Key rotation form state (SUPER_ADMIN only)
  const [sarvamKeyInput, setSarvamKeyInput] = useState("");
  const [showSarvamKey, setShowSarvamKey] = useState(false);
  const [persistToEnv, setPersistToEnv] = useState(true);
  const [resetCircuit, setResetCircuit] = useState(true);
  const [sarvamBusy, setSarvamBusy] = useState(false);
  const [sarvamNotice, setSarvamNotice] = useState("");
  const [sarvamError, setSarvamError] = useState("");

  // Own operator password change form state
  const [currentPassword, setCurrentPassword] = useState("");
  const [newPassword, setNewPassword] = useState("");
  const [confirmPassword, setConfirmPassword] = useState("");
  const [pwBusy, setPwBusy] = useState(false);
  const [pwNotice, setPwNotice] = useState("");
  const [pwError, setPwError] = useState("");

  const refreshRuntime = useCallback(() => setReloadTick((t) => t + 1), []);

  useEffect(() => {
    if (!user) return undefined;
    const ctrl = new AbortController();
    setRuntimeLoading(true);
    setRuntimeError("");
    adminApi
      .getSystemRuntimeSettings(ctrl.signal)
      .then((data) => {
        if (!ctrl.signal.aborted) {
          setRuntime(data);
        }
      })
      .catch((err) => {
        if (isAbortError(err) || ctrl.signal.aborted) return;
        setRuntimeError(err instanceof Error ? err.message : "Failed to load runtime agent settings");
      })
      .finally(() => {
        if (!ctrl.signal.aborted) {
          setRuntimeLoading(false);
        }
      });
    return () => ctrl.abort();
  }, [user, reloadTick]);

  if (!user) {
    return (
      <div className="p-4 sm:p-6">
        <ErrorBanner message="Authentication required to view operator session settings." />
      </div>
    );
  }

  const perms = user?.permissions || user?.role_info?.permissions || [];
  const canManageCredentials = user?.role === "SUPER_ADMIN" || Boolean(runtime?.can_manage_credentials);
  const sarvam = runtime?.sarvam || {};
  const llmProviders = runtime?.llm_providers || {};
  const pipeline = runtime?.agent_pipeline || {};
  const quotas = pipeline?.quotas || {};
  const kb = pipeline?.knowledge_base || {};
  const usage = runtime?.agent_usage || {};
  const ttsCache = usage?.tts_cache_stats || {};

  const handleSaveSarvamKey = async (e) => {
    e.preventDefault();
    setSarvamError("");
    setSarvamNotice("");
    const clean = sarvamKeyInput.trim();
    if (clean.length < 12 || /\s/.test(clean)) {
      setSarvamError("Enter a valid Sarvam API key (at least 12 non-whitespace characters, no spaces).");
      return;
    }
    setSarvamBusy(true);
    try {
      const res = await adminApi.updateSarvamApiKey({
        sarvam_api_key: clean,
        persist_to_env: persistToEnv,
        reset_circuit_breaker: resetCircuit,
      });
      setSarvamKeyInput("");
      setShowSarvamKey(false);
      setSarvamNotice(
        `Sarvam API key updated live (${res.masked_key || "configured"})${
          res.persisted_to_env ? " and saved to backend/.env" : ""
        }. Circuit breaker: ${res.circuit_state || "CLOSED"}.`
      );
      refreshRuntime();
    } catch (err) {
      setSarvamError(err instanceof Error ? err.message : "Failed to update Sarvam API key");
    } finally {
      setSarvamBusy(false);
    }
  };

  const handleChangePassword = async (e) => {
    e.preventDefault();
    setPwError("");
    setPwNotice("");
    if (!currentPassword) {
      setPwError("Enter your current password.");
      return;
    }
    if (newPassword.trim().length < 8) {
      setPwError("New password must contain at least 8 non-whitespace characters.");
      return;
    }
    if (newPassword !== confirmPassword) {
      setPwError("New password and confirmation do not match.");
      return;
    }
    setPwBusy(true);
    try {
      await adminApi.changeOwnPassword({
        current_password: currentPassword,
        new_password: newPassword,
      });
      setCurrentPassword("");
      setNewPassword("");
      setConfirmPassword("");
      setPwNotice("Your operator login password has been updated cleanly.");
    } catch (err) {
      setPwError(err instanceof Error ? err.message : "Failed to update password");
    } finally {
      setPwBusy(false);
    }
  };

  const intentEntries = Object.entries(usage?.intent_distribution || {}).slice(0, 6);
  const langEntries = Object.entries(usage?.language_distribution || {});

  return (
    <div className="p-4 sm:p-6 space-y-5 max-w-5xl mx-auto">
      <PageHeader
        title="System Settings & Operator Session"
        subtitle="Sarvam AI credential rotation, operator password management, agent pipeline usage, and RBAC posture."
        actions={
          <button
            type="button"
            onClick={refreshRuntime}
            disabled={runtimeLoading}
            className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-[12.5px] font-semibold border bg-white focus-ring disabled:opacity-60"
            style={{ borderColor: "var(--color-border-strong)" }}
          >
            <RefreshCw className={`size-3.5 ${runtimeLoading ? "animate-spin" : ""}`} />
            Refresh Runtime
          </button>
        }
      />

      {runtimeError && <ErrorBanner message={runtimeError} onRetry={refreshRuntime} />}

      {/* Row 1: Authenticated Operator & Helpline Invariants */}
      <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
        <div className="card space-y-3">
          <div className="flex items-center gap-2">
            <User className="size-4" style={{ color: "var(--color-accent)" }} />
            <h3 className="text-[14px] font-bold">Authenticated Operator</h3>
          </div>
          <dl className="text-[13px] space-y-2">
            <div className="flex justify-between gap-2">
              <dt style={{ color: "var(--color-text-muted)" }}>Username</dt>
              <dd className="font-mono font-semibold">{user?.username || "—"}</dd>
            </div>
            <div className="flex justify-between gap-2">
              <dt style={{ color: "var(--color-text-muted)" }}>Full Name</dt>
              <dd>{user?.full_name || "—"}</dd>
            </div>
            <div className="flex justify-between gap-2">
              <dt style={{ color: "var(--color-text-muted)" }}>Role</dt>
              <dd>
                <StatusBadge value={user?.role || "UNKNOWN"} />
              </dd>
            </div>
            <div className="flex justify-between gap-2">
              <dt style={{ color: "var(--color-text-muted)" }}>Email</dt>
              <dd>{user?.email || "Not set"}</dd>
            </div>
          </dl>
        </div>

        <div className="card space-y-3">
          <div className="flex items-center gap-2">
            <Phone className="size-4" style={{ color: "var(--color-accent)" }} />
            <h3 className="text-[14px] font-bold">Helpline &amp; Governance Invariants</h3>
          </div>
          <dl className="text-[13px] space-y-2">
            <div className="flex justify-between gap-2">
              <dt style={{ color: "var(--color-text-muted)" }}>Helpline Identity</dt>
              <dd className="font-mono font-semibold">{pipeline?.helpline_number || "0253-2570000"}</dd>
            </div>
            <div className="flex justify-between gap-2">
              <dt style={{ color: "var(--color-text-muted)" }}>Pilot Mode</dt>
              <dd>
                <StatusBadge value="PILOT_MODE_ENABLED=False (Read-Only)" />
              </dd>
            </div>
            <div className="flex justify-between gap-2">
              <dt style={{ color: "var(--color-text-muted)" }}>Live Voice Test Panel</dt>
              <dd>
                <StatusBadge value="BLOCKED" />
              </dd>
            </div>
            <div className="flex justify-between gap-2">
              <dt style={{ color: "var(--color-text-muted)" }}>VoiceLink Inbound DID</dt>
              <dd className="font-mono text-[12px] font-semibold">{pipeline?.inbound_did || "919484957050"}</dd>
            </div>
          </dl>
        </div>
      </div>

      {/* Row 2: Sarvam AI & Provider Credentials + Self-Service Operator Password Change */}
      <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
        <div className="card space-y-3">
          <div className="flex items-center justify-between gap-2">
            <div className="flex items-center gap-2">
              <KeyRound className="size-4" style={{ color: "var(--color-accent)" }} />
              <h3 className="text-[14px] font-bold">Sarvam AI Key &amp; Speech Credentials</h3>
            </div>
            <StatusBadge
              value={
                sarvam?.status === "active"
                  ? "ACTIVE"
                  : sarvam?.status === "exhausted"
                    ? "DEGRADED"
                    : sarvam?.status === "error"
                      ? "OPEN"
                      : "PENDING"
              }
            />
          </div>

          <dl className="text-[12.5px] space-y-1.5">
            <div className="flex justify-between gap-2">
              <dt style={{ color: "var(--color-text-muted)" }}>Current Sarvam Key</dt>
              <dd className="font-mono font-semibold">
                {sarvam?.configured ? sarvam?.masked_key || "Configured" : "Not configured (Edge-TTS/Google fallback)"}
              </dd>
            </div>
            <div className="flex justify-between gap-2">
              <dt style={{ color: "var(--color-text-muted)" }}>STT / TTS Models</dt>
              <dd className="font-mono">
                {sarvam?.stt_model || "saaras:v4"} · {sarvam?.tts_model || "bulbul:v3"} ({sarvam?.tts_speaker || "shubh"})
              </dd>
            </div>
            <div className="flex justify-between gap-2">
              <dt style={{ color: "var(--color-text-muted)" }}>Circuit Breaker</dt>
              <dd className="font-mono">
                {sarvam?.circuit_state || "CLOSED"}
                {sarvam?.quota_exhausted ? " (Quota Exhausted — HTTP 402)" : ""}
              </dd>
            </div>
            <div className="flex justify-between gap-2 flex-wrap">
              <dt style={{ color: "var(--color-text-muted)" }}>LLM Fallbacks</dt>
              <dd className="flex flex-wrap gap-1.5 text-[11.5px]">
                <span className="px-1.5 py-0.5 rounded border bg-white" style={{ borderColor: "var(--color-border)" }}>
                  Gemini: {llmProviders?.gemini?.configured ? "Ready" : "Off"}
                </span>
                <span className="px-1.5 py-0.5 rounded border bg-white" style={{ borderColor: "var(--color-border)" }}>
                  Groq: {llmProviders?.groq?.configured ? "Ready" : "Off"}
                </span>
                <span className="px-1.5 py-0.5 rounded border bg-white" style={{ borderColor: "var(--color-border)" }}>
                  OpenAI: {llmProviders?.openai?.configured ? "Ready" : "Off"}
                </span>
              </dd>
            </div>
          </dl>

          {sarvamNotice && (
            <div
              role="status"
              className="p-2.5 rounded-md text-[12.5px] font-medium"
              style={{
                background: "var(--color-success-subtle)",
                color: "var(--color-success)",
                border: "1px solid rgba(30, 122, 86, 0.25)",
              }}
            >
              {sarvamNotice}
            </div>
          )}
          <ErrorBanner message={sarvamError} />

          {canManageCredentials ? (
            <form onSubmit={handleSaveSarvamKey} className="space-y-3 pt-2 border-t" style={{ borderColor: "var(--color-border)" }}>
              <div>
                <label htmlFor="sarvam-api-key-input" className="block text-[12px] font-semibold mb-1">
                  Enter / Rotate Sarvam API Key (Live Update)
                </label>
                <div className="relative">
                  <input
                    id="sarvam-api-key-input"
                    type={showSarvamKey ? "text" : "password"}
                    autoComplete="off"
                    value={sarvamKeyInput}
                    onChange={(e) => setSarvamKeyInput(e.target.value)}
                    placeholder="Paste new SARVAM_API_KEY…"
                    className="w-full pr-10 pl-3 py-2 rounded-md border text-[13px] font-mono focus-ring"
                    style={{ borderColor: "var(--color-border-strong)" }}
                  />
                  <button
                    type="button"
                    aria-label={showSarvamKey ? "Hide Sarvam API key" : "Show Sarvam API key"}
                    onClick={() => setShowSarvamKey((s) => !s)}
                    className="absolute right-2.5 top-2 p-0.5 rounded focus-ring"
                    style={{ color: "var(--color-text-muted)" }}
                  >
                    {showSarvamKey ? <EyeOff className="size-4" /> : <Eye className="size-4" />}
                  </button>
                </div>
              </div>

              <div className="flex flex-wrap gap-4 text-[12px]" style={{ color: "var(--color-text-secondary)" }}>
                <label className="inline-flex items-center gap-1.5 cursor-pointer">
                  <input
                    type="checkbox"
                    checked={persistToEnv}
                    onChange={(e) => setPersistToEnv(e.target.checked)}
                  />
                  Save to backend/.env
                </label>
                <label className="inline-flex items-center gap-1.5 cursor-pointer">
                  <input
                    type="checkbox"
                    checked={resetCircuit}
                    onChange={(e) => setResetCircuit(e.target.checked)}
                  />
                  Reset Sarvam circuit breaker
                </label>
              </div>

              <button
                type="submit"
                disabled={sarvamBusy}
                className="px-4 py-2 rounded-md text-[12.5px] font-semibold text-white focus-ring disabled:opacity-60"
                style={{ background: "var(--color-accent)" }}
              >
                {sarvamBusy ? "Updating Key…" : "Save Sarvam API Key"}
              </button>
            </form>
          ) : (
            <div
              className="p-2.5 rounded-md text-[12px] flex items-start gap-2"
              style={{ background: "var(--color-surface-subtle)", color: "var(--color-text-secondary)" }}
            >
              <Lock className="size-3.5 shrink-0 mt-0.5" style={{ color: "var(--color-accent)" }} />
              <span>Only SUPER_ADMIN operators can update or rotate Sarvam API credentials.</span>
            </div>
          )}
        </div>

        {/* Self-Service Operator Login Credential Rotation */}
        <div className="card space-y-3">
          <div className="flex items-center gap-2">
            <Lock className="size-4" style={{ color: "var(--color-accent)" }} />
            <h3 className="text-[14px] font-bold">Change My Operator Password</h3>
          </div>
          <p className="text-[12.5px]" style={{ color: "var(--color-text-secondary)" }}>
            Rotate your own Admin Console password cleanly. Server validates your current password and writes an audit
            entry. Manage other accounts under <strong>Users &amp; Roles</strong>.
          </p>

          {pwNotice && (
            <div
              role="status"
              className="p-2.5 rounded-md text-[12.5px] font-medium"
              style={{
                background: "var(--color-success-subtle)",
                color: "var(--color-success)",
                border: "1px solid rgba(30, 122, 86, 0.25)",
              }}
            >
              {pwNotice}
            </div>
          )}
          <ErrorBanner message={pwError} />

          <form onSubmit={handleChangePassword} className="space-y-2.5">
            <div>
              <label htmlFor="self-current-pw" className="block text-[12px] font-semibold mb-1">
                Current Password
              </label>
              <input
                id="self-current-pw"
                type="password"
                autoComplete="current-password"
                value={currentPassword}
                onChange={(e) => setCurrentPassword(e.target.value)}
                className="w-full px-3 py-1.5 rounded-md border text-[13px] focus-ring"
                style={{ borderColor: "var(--color-border-strong)" }}
              />
            </div>
            <div className="grid grid-cols-1 sm:grid-cols-2 gap-2.5">
              <div>
                <label htmlFor="self-new-pw" className="block text-[12px] font-semibold mb-1">
                  New Password (min 8 chars)
                </label>
                <input
                  id="self-new-pw"
                  type="password"
                  autoComplete="new-password"
                  value={newPassword}
                  onChange={(e) => setNewPassword(e.target.value)}
                  className="w-full px-3 py-1.5 rounded-md border text-[13px] focus-ring"
                  style={{ borderColor: "var(--color-border-strong)" }}
                />
              </div>
              <div>
                <label htmlFor="self-confirm-pw" className="block text-[12px] font-semibold mb-1">
                  Confirm New Password
                </label>
                <input
                  id="self-confirm-pw"
                  type="password"
                  autoComplete="new-password"
                  value={confirmPassword}
                  onChange={(e) => setConfirmPassword(e.target.value)}
                  className="w-full px-3 py-1.5 rounded-md border text-[13px] focus-ring"
                  style={{ borderColor: "var(--color-border-strong)" }}
                />
              </div>
            </div>
            <button
              type="submit"
              disabled={pwBusy}
              className="px-4 py-2 rounded-md text-[12.5px] font-semibold text-white focus-ring disabled:opacity-60"
              style={{ background: "var(--color-accent)" }}
            >
              {pwBusy ? "Updating Password…" : "Update My Password"}
            </button>
          </form>
        </div>
      </div>

      {/* Row 3: How Calling Agent Works & Live Agent Usage Telemetry */}
      <div className="card space-y-4">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2">
            <Bot className="size-4" style={{ color: "var(--color-accent)" }} />
            <h3 className="text-[14px] font-bold">How the Calling Agent Works &amp; Live Usage</h3>
          </div>
          <span className="text-[11.5px] font-mono" style={{ color: "var(--color-text-muted)" }}>
            Languages: {(pipeline?.supported_languages || ["mr-IN", "hi-IN", "en-IN"]).join(" · ")}
          </span>
        </div>

        {/* Live Usage Telemetry Metrics */}
        <div className="grid grid-cols-2 sm:grid-cols-4 gap-3">
          <div className="p-3 rounded-lg border" style={{ background: "var(--color-surface-subtle)", borderColor: "var(--color-border)" }}>
            <div className="text-[11.5px] font-semibold" style={{ color: "var(--color-text-muted)" }}>
              Total Persisted Calls
            </div>
            <div className="text-[18px] font-bold mt-0.5">
              {formatNumber(usage?.total_calls)}
            </div>
            <div className="text-[11px]" style={{ color: "var(--color-text-secondary)" }}>
              Today: {formatNumber(usage?.total_calls_today)} · Avg {usage?.avg_duration_seconds ?? 0}s
            </div>
          </div>

          <div className="p-3 rounded-lg border" style={{ background: "var(--color-surface-subtle)", borderColor: "var(--color-border)" }}>
            <div className="text-[11.5px] font-semibold" style={{ color: "var(--color-text-muted)" }}>
              Caller Quota &amp; Watchdog
            </div>
            <div className="text-[18px] font-bold mt-0.5">
              {quotas?.max_connected_calls_per_day ?? 3} calls/day
            </div>
            <div className="text-[11px]" style={{ color: "var(--color-text-secondary)" }}>
              Max {quotas?.max_call_duration_seconds ?? 180}s/call ({quotas?.call_limit_reset_timezone || "Asia/Kolkata"})
            </div>
          </div>

          <div className="p-3 rounded-lg border" style={{ background: "var(--color-surface-subtle)", borderColor: "var(--color-border)" }}>
            <div className="text-[11.5px] font-semibold" style={{ color: "var(--color-text-muted)" }}>
              Dynamic TTS Cache
            </div>
            <div className="text-[18px] font-bold mt-0.5">
              {ttsCache?.hit_ratio_percent ?? 0}% hit ratio
            </div>
            <div className="text-[11px]" style={{ color: "var(--color-text-secondary)" }}>
              {formatNumber(ttsCache?.hits)} hits / {formatNumber(ttsCache?.total_queries)} queries
            </div>
          </div>

          <div className="p-3 rounded-lg border" style={{ background: "var(--color-surface-subtle)", borderColor: "var(--color-border)" }}>
            <div className="text-[11.5px] font-semibold" style={{ color: "var(--color-text-muted)" }}>
              Transit Knowledge Base
            </div>
            <div className="text-[18px] font-bold mt-0.5">
              {formatNumber(kb?.routes_count)} bus lines
            </div>
            <div className="text-[11px]" style={{ color: "var(--color-text-secondary)" }}>
              {formatNumber(kb?.timetables_count)} trips · {formatNumber(kb?.stations_count)} stops
            </div>
          </div>
        </div>

        {/* 4-Stage Voice Agent Architecture Pipeline */}
        <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-3 text-[12.5px]">
          <div className="p-3 rounded-lg border bg-white space-y-1" style={{ borderColor: "var(--color-border)" }}>
            <div className="font-bold flex items-center gap-1.5">
              <Phone className="size-3.5" style={{ color: "var(--color-accent)" }} />
              1. Inbound Voice Channels
            </div>
            <p style={{ color: "var(--color-text-secondary)" }}>
              Accepts VoiceLink / Exotel SIP audio on <span className="font-mono">{pipeline?.helpline_number || "0253-2570000"}</span> and
              citizen web audio on <span className="font-mono">/</span> with 8kHz↔16kHz PCM resampling and server call-limit enforcement.
            </p>
          </div>

          <div className="p-3 rounded-lg border bg-white space-y-1" style={{ borderColor: "var(--color-border)" }}>
            <div className="font-bold flex items-center gap-1.5">
              <Activity className="size-3.5" style={{ color: "var(--color-accent)" }} />
              2. Sarvam STT ({sarvam?.stt_model || "saaras:v4"})
            </div>
            <p style={{ color: "var(--color-text-secondary)" }}>
              Transcribes Marathi, Hindi, and English citizen speech. If no Sarvam key is active or HTTP 402 trips the
              circuit breaker, auto-falls back to <span className="font-mono">{sarvam?.fallback_stt || "google_free_stt"}</span>.
            </p>
          </div>

          <div className="p-3 rounded-lg border bg-white space-y-1" style={{ borderColor: "var(--color-border)" }}>
            <div className="font-bold flex items-center gap-1.5">
              <Bot className="size-3.5" style={{ color: "var(--color-accent)" }} />
              3. Hybrid Transit Engine
            </div>
            <p style={{ color: "var(--color-text-secondary)" }}>
              Resolves routes, timetables, fares, and bus policies using GTFS TransitNetworkGraph + HybridPolicyEngine,
              assisted by Gemini / Groq / OpenAI tool calling.
            </p>
          </div>

          <div className="p-3 rounded-lg border bg-white space-y-1" style={{ borderColor: "var(--color-border)" }}>
            <div className="font-bold flex items-center gap-1.5">
              <Volume2 className="size-3.5" style={{ color: "var(--color-accent)" }} />
              4. Sarvam TTS ({sarvam?.tts_model || "bulbul:v3"})
            </div>
            <p style={{ color: "var(--color-text-secondary)" }}>
              Checks DynamicTTSCache first, then synthesizes natural voice via Sarvam{" "}
              <span className="font-mono">{sarvam?.tts_speaker || "shubh"}</span> (or Microsoft Edge-TTS fallback) and logs masked records.
            </p>
          </div>
        </div>

        {/* Observed Intents & Languages */}
        {(intentEntries.length > 0 || langEntries.length > 0) && (
          <div className="grid grid-cols-1 md:grid-cols-2 gap-3 pt-1 text-[12px]">
            <div>
              <div className="font-semibold mb-1.5" style={{ color: "var(--color-text-secondary)" }}>
                Top Citizen Query Intents
              </div>
              <div className="flex flex-wrap gap-1.5">
                {intentEntries.map(([intent, count]) => (
                  <span
                    key={intent}
                    className="px-2 py-1 rounded border bg-white font-mono"
                    style={{ borderColor: "var(--color-border)" }}
                  >
                    {intent}: {count}
                  </span>
                ))}
              </div>
            </div>
            <div>
              <div className="font-semibold mb-1.5" style={{ color: "var(--color-text-secondary)" }}>
                Observed Call Languages
              </div>
              <div className="flex flex-wrap gap-1.5">
                {langEntries.map(([lang, count]) => (
                  <span
                    key={lang}
                    className="px-2 py-1 rounded border bg-white font-mono"
                    style={{ borderColor: "var(--color-border)" }}
                  >
                    {lang}: {count}
                  </span>
                ))}
              </div>
            </div>
          </div>
        )}
      </div>

      {/* Row 4: Effective Permissions */}
      <div className="card space-y-3">
        <div className="flex items-center gap-2">
          <ShieldCheck className="size-4" style={{ color: "var(--color-accent)" }} />
          <h3 className="text-[14px] font-bold">Effective Permissions ({perms.length})</h3>
        </div>
        <div className="flex flex-wrap gap-1.5">
          {perms.length === 0 ? (
            <span className="text-[12.5px]" style={{ color: "var(--color-text-muted)" }}>
              No granular permissions returned by /api/admin/auth/me.
            </span>
          ) : (
            perms.map((p) => (
              <span
                key={p}
                className="font-mono text-[11.5px] px-2 py-1 rounded border bg-white"
                style={{ borderColor: "var(--color-border)" }}
              >
                {p}
              </span>
            ))
          )}
        </div>
      </div>
    </div>
  );
}
export default SystemSettingsContent;
