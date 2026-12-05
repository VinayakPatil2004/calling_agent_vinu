import React, { useCallback, useEffect, useState } from "react";
import { Activity, Database, Phone, RefreshCw, Server } from "lucide-react";
import { adminApi, isAbortError } from "../api/client";
import { useAuth } from "../auth/rbac";
import { useLatestRequest } from "../hooks/useLatestRequest";
import { getHealthCardTone } from "../utils/statusHelpers";
import { KpiCard } from "../components/ui/KpiCard";
import {
  ErrorBanner,
  LoadingState,
  PageHeader,
  StatusBadge,
} from "../components/ui/ConsolePrimitives";

function formatHealthValue(v) {
  if (v === null || v === undefined) return "—";
  if (typeof v === "boolean" || typeof v === "number" || typeof v === "string") {
    return String(v);
  }
  if (Array.isArray(v)) {
    return v.map((item) => formatHealthValue(item)).join(", ") || "[]";
  }
  if (typeof v === "object") {
    if (typeof v.state === "string") {
      return v.is_quota_exhausted ? `${v.state} (quota exhausted)` : v.state;
    }
    return Object.entries(v)
      .map(([subKey, subVal]) => `${subKey}: ${formatHealthValue(subVal)}`)
      .join(" | ");
  }
  return String(v);
}

function renderSubCard(title, data) {
  const entries = data && typeof data === "object" ? Object.entries(data) : [];
  return (
    <div key={title} className="card space-y-2.5">
      <div className="flex items-center justify-between gap-2">
        <h3 className="text-[14px] font-bold">{title}</h3>
        <StatusBadge value={data?.status || (data?.configured === false ? "UNCONFIGURED" : "UNKNOWN")} />
      </div>
      <dl className="text-[12.5px] space-y-1.5">
        {entries
          .filter(([k]) => k !== "status")
          .map(([k, v]) => (
            <div key={k} className="flex justify-between gap-3">
              <dt className="font-mono text-[11.5px] shrink-0" style={{ color: "var(--color-text-muted)" }}>
                {k}
              </dt>
              <dd className="font-mono text-[12px] text-right break-words">
                {formatHealthValue(v)}
              </dd>
            </div>
          ))}
      </dl>
    </div>
  );
}

export function SystemHealthPage() {
  const { hasPermission } = useAuth();
  const canRead = hasPermission("health:read");
  const { next, isLatest } = useLatestRequest();

  const [health, setHealth] = useState(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");

  const load = useCallback(async () => {
    if (!canRead) {
      setLoading(false);
      return;
    }
    const { seq, signal } = next();
    setLoading(true);
    setError("");
    try {
      const res = await adminApi.getSystemHealth(signal);
      if (!isLatest(seq)) return;
      setHealth(res);
    } catch (err) {
      if (isAbortError(err) || !isLatest(seq)) return;
      setError(err instanceof Error ? err.message : "Failed to load system health telemetry");
    } finally {
      if (isLatest(seq)) setLoading(false);
    }
  }, [canRead, next, isLatest]);

  useEffect(() => {
    load();
  }, [load]);

  if (!canRead) {
    return (
      <div className="p-4 sm:p-6">
        <ErrorBanner message="Access Denied: Your role does not include health:read permission." />
      </div>
    );
  }

  return (
    <div className="p-4 sm:p-6 space-y-5 max-w-[1440px] mx-auto">
      <PageHeader
        title="System Health & Dependency Diagnostics"
        subtitle="Real-time subsystem readiness from /api/admin/health (database, Redis, Sarvam STT/TTS, LLM, telephony)."
        actions={
          <button
            type="button"
            onClick={load}
            disabled={loading}
            className="inline-flex items-center gap-1.5 px-3.5 py-2 rounded-lg text-[12.5px] font-semibold border bg-white focus-ring disabled:opacity-60"
            style={{ borderColor: "var(--color-border-strong)" }}
          >
            <RefreshCw className={`size-3.5 ${loading ? "animate-spin" : ""}`} />
            Refresh Telemetry
          </button>
        }
      />

      <ErrorBanner message={error} onRetry={load} />

      {loading && !health ? (
        <LoadingState label="Probing backend health…" rows={5} />
      ) : (
        health && (
          <>
            <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-4">
              <KpiCard
                label="Overall Platform"
                value={String(health.status || "UNKNOWN").toUpperCase()}
                icon={Activity}
                tone={getHealthCardTone("overall", health.status)}
              />
              <KpiCard
                label="Database (SQLite/WAL)"
                value={String(health.database?.status || "UNKNOWN").toUpperCase()}
                icon={Database}
                tone={getHealthCardTone("database", health.database?.status)}
              />
              <KpiCard
                label="Redis Coordination"
                value={String(health.redis?.status || "UNKNOWN").toUpperCase()}
                icon={Server}
                tone={getHealthCardTone("redis", health.redis?.status)}
              />
              <KpiCard
                label="Pilot Mode Policy"
                value={health.telephony?.pilot_mode_enabled ? "ENABLED" : "OFF (Safe)"}
                context={`Helpline: ${health.telephony?.main_helpline_pbx || "0253-2570000"}`}
                icon={Phone}
                tone="indigo"
              />
            </div>

            <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-4">
              {renderSubCard("Database", health.database)}
              {renderSubCard("Redis", health.redis)}
              {renderSubCard("Telephony & PBX", health.telephony)}
              {renderSubCard("Speech-to-Text (Sarvam STT)", health.stt)}
              {renderSubCard("Text-to-Speech (Sarvam TTS)", health.tts)}
              {renderSubCard("LLM & Workers", {
                ...(health.llm || {}),
                workers_status: health.workers?.status || "ACTIVE",
              })}
            </div>
          </>
        )
      )}
    </div>
  );
}
export default SystemHealthPage;
