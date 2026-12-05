import React, { useCallback, useEffect, useState } from "react";
import { Link } from "react-router-dom";
import {
  Activity,
  AlertTriangle,
  Ban,
  Bot,
  CheckCircle2,
  PhoneCall,
  RefreshCw,
} from "lucide-react";
import {
  Area,
  AreaChart,
  CartesianGrid,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";
import { adminApi, isAbortError } from "../api/client";
import { useAuth } from "../auth/rbac";
import { useLatestRequest } from "../hooks/useLatestRequest";
import { normalizeOverviewPayload } from "../utils/overviewContracts";
import { KpiCard } from "../components/ui/KpiCard";
import {
  EmptyState,
  ErrorBanner,
  LoadingState,
  PageHeader,
  StatusBadge,
} from "../components/ui/ConsolePrimitives";

const INTENT_LABELS = {
  route_query: "Route Query",
  timetable: "Timetable",
  fare_inquiry: "Fare Inquiry",
  bus_pass: "Bus Pass",
  hospital_navigation: "Hospital Navigation",
  helpline: "Helpline",
  unknown: "Unclassified",
};

function formatIntent(intent) {
  return INTENT_LABELS[intent] || String(intent || "unknown").replace(/_/g, " ");
}

export default function DashboardContent() {
  const { hasPermission } = useAuth();
  const canRead = hasPermission("overview:read");
  const [days, setDays] = useState(7);
  const [data, setData] = useState(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);
  const { next, isLatest } = useLatestRequest();

  const load = useCallback(
    async (windowDays = days) => {
      if (!canRead) {
        setLoading(false);
        return;
      }
      const { seq, signal } = next();
      setLoading(true);
      setError(null);
      try {
        const res = await adminApi.getOverview(windowDays, signal);
        const normalized = normalizeOverviewPayload(res);
        if (isLatest(seq)) {
          setData(normalized);
        }
      } catch (err) {
        if (!isAbortError(err) && isLatest(seq)) {
          setError(err instanceof Error ? err.message : "Failed to load operations overview.");
        }
      } finally {
        if (isLatest(seq)) {
          setLoading(false);
        }
      }
    },
    [canRead, days, next, isLatest]
  );

  useEffect(() => {
    load(days);
  }, [days, load]);

  if (!canRead) {
    return (
      <div className="p-4 sm:p-6">
        <ErrorBanner message="Access Denied: Your role does not include overview:read permission." />
      </div>
    );
  }

  const intentEntries = Object.entries(data?.intent_distribution || {});
  const intentTotal = intentEntries.reduce((acc, [, v]) => acc + Number(v || 0), 0);
  const complaintEntries = Object.entries(data?.complaint_status_distribution || {});
  const complaintTotal = complaintEntries.reduce((acc, [, v]) => acc + Number(v || 0), 0);

  return (
    <div className="p-4 sm:p-6 space-y-5">
      <PageHeader
        title="Operations Overview"
        subtitle="Real-time metrics aggregated from persisted SQLite WAL call logs, complaints, incidents, and query intelligence."
        actions={
          <div className="flex items-center gap-2">
            <select
              aria-label="Overview time window"
              value={days}
              onChange={(e) => setDays(Number(e.target.value))}
              className="px-3 py-1.5 text-[13px] rounded-md border bg-white"
            >
              <option value={7}>Last 7 Days</option>
              <option value={14}>Last 14 Days</option>
              <option value={30}>Last 30 Days</option>
            </select>
            <button
              type="button"
              onClick={() => load(days)}
              className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-md border bg-white text-[13px] font-semibold focus-ring"
              style={{ borderColor: "var(--color-border-strong)", color: "var(--color-text-primary)" }}
            >
              <RefreshCw className="size-3.5" />
              Refresh
            </button>
          </div>
        }
      />

      <ErrorBanner message={error} onRetry={() => load(days)} />

      {loading && !data ? (
        <LoadingState rows={6} label="Loading operations overview" />
      ) : !data ? (
        <EmptyState
          title="Operations overview unavailable"
          description="No overview metrics were returned by the backend."
        />
      ) : (
        <>
            <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-4">
              <KpiCard
                label="Total Calls"
                value={data.total_calls ?? 0}
                context={`Today (IST): ${data.total_calls_today ?? 0} · Active: ${data.active_calls ?? 0}`}
                tone="accent"
                icon={PhoneCall}
                liveDot={Boolean(data.active_calls > 0)}
              />
              <KpiCard
                label="Open Complaints"
                value={data.open_complaints ?? 0}
                context={`SLA Breached: ${data.sla_breached_complaints ?? 0}`}
                tone={data.sla_breached_complaints > 0 ? "danger" : "warning"}
                icon={CheckCircle2}
              />
              <KpiCard
                label="Open Incidents"
                value={data.open_incidents ?? 0}
                context={`Total logged: ${data.total_incidents ?? 0}`}
                tone={data.open_incidents > 0 ? "warning" : "success"}
                icon={AlertTriangle}
              />
              <KpiCard
                label="Pending Query Review"
                value={data.pending_query_intelligence ?? 0}
                context={`Completed calls: ${data.completed_calls ?? 0}`}
                tone="neutral"
                icon={Bot}
              />
            </div>

            {data.health_summary && (
              <div className="card flex flex-wrap items-center justify-between gap-3 py-3.5 px-4">
                <div className="flex items-center gap-2 text-[13px] font-semibold" style={{ color: "var(--color-text-primary)" }}>
                  <Activity className="size-4" style={{ color: "var(--color-accent)" }} />
                  Platform Subsystem Status
                </div>
                <div className="flex flex-wrap items-center gap-3 text-[12px]">
                  <span>DB: <StatusBadge value={data.health_summary.database} /></span>
                  <span>Redis: <StatusBadge value={data.health_summary.redis} /></span>
                  <span>STT: <StatusBadge value={data.health_summary.stt} /></span>
                  <span>TTS: <StatusBadge value={data.health_summary.tts} /></span>
                  <span>LLM: <StatusBadge value={data.health_summary.llm} /></span>
                  <span>Pilot Mode: <StatusBadge value={data.health_summary.pilot_mode_enabled ? "TRUE" : "DISABLED"} /></span>
                </div>
              </div>
            )}

            <div className="grid grid-cols-1 lg:grid-cols-3 gap-4">
              <section className="card lg:col-span-2" aria-label="Call volume trend chart">
                <div className="flex items-center justify-between gap-2 mb-3">
                  <h3 className="text-[14px] font-bold" style={{ color: "var(--color-text-primary)" }}>
                    Call Volume Trend ({days}d)
                  </h3>
                  <span className="text-[12px]" style={{ color: "var(--color-text-muted)" }}>
                    Avg duration: {data.avg_duration_seconds ?? 0}s
                  </span>
                </div>
                {Array.isArray(data.volume_chart) && data.volume_chart.length > 0 ? (
                  <div className="h-60 w-full">
                    <ResponsiveContainer width="100%" height="100%">
                      <AreaChart data={data.volume_chart}>
                        <CartesianGrid strokeDasharray="3 3" stroke="rgba(19,32,56,0.08)" />
                        <XAxis dataKey="date" tick={{ fontSize: 11 }} />
                        <YAxis allowDecimals={false} tick={{ fontSize: 11 }} />
                        <Tooltip />
                        <Area
                          type="monotone"
                          dataKey="total"
                          name="Total Calls"
                          stroke="#1B3B6F"
                          fill="rgba(27,59,111,0.14)"
                          strokeWidth={2}
                        />
                        <Area
                          type="monotone"
                          dataKey="completed"
                          name="Completed"
                          stroke="#1E7A56"
                          fill="rgba(30,122,86,0.12)"
                          strokeWidth={2}
                        />
                      </AreaChart>
                    </ResponsiveContainer>
                  </div>
                ) : (
                  <EmptyState
                    title="No call volume history in window"
                    description="Volume series will populate automatically as calls are persisted."
                  />
                )}
              </section>

              <section className="card space-y-3" aria-label="Live Fleet GPS status">
                <div className="flex items-center justify-between gap-2">
                  <h3 className="text-[14px] font-bold" style={{ color: "var(--color-text-primary)" }}>
                    Live Fleet GPS Telemetry
                  </h3>
                  <StatusBadge value="NOT INTEGRATED" />
                </div>
                <div
                  className="p-3.5 rounded-lg flex items-start gap-2.5 text-[12.5px]"
                  style={{ background: "var(--color-warning-subtle)", color: "var(--color-text-secondary)" }}
                >
                  <Ban className="size-4 shrink-0 mt-0.5" style={{ color: "var(--color-warning)" }} />
                  <div>
                    Real-time GPS tracking (<code className="font-mono">/api/tracking/fleet</code>) is not implemented in the backend. Use{" "}
                    <Link to="/transit-map-admin" className="font-semibold underline" style={{ color: "var(--color-accent)" }}>
                      Bus Routes &amp; Map
                    </Link>{" "}
                    to inspect static GTFS routes and stations.
                  </div>
                </div>
              </section>
            </div>

            <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
              <section className="card" aria-label="Intent distribution">
                <div className="flex items-center justify-between mb-3">
                  <h3 className="text-[14px] font-bold" style={{ color: "var(--color-text-primary)" }}>
                    Intent Distribution
                  </h3>
                  <span className="text-[12px]" style={{ color: "var(--color-text-muted)" }}>
                    {intentTotal} turn(s)
                  </span>
                </div>
                {intentEntries.length === 0 || intentTotal === 0 ? (
                  <EmptyState
                    title="No intent telemetry recorded"
                    description="Intent counts appear here after caller turns are stored."
                  />
                ) : (
                  <div className="space-y-2.5" role="list">
                    {intentEntries.map(([intent, count]) => {
                      const pct = Math.round((Number(count) / intentTotal) * 100);
                      return (
                        <div key={intent} role="listitem">
                          <div className="flex justify-between text-[12.5px] mb-1">
                            <span className="font-semibold">{formatIntent(intent)}</span>
                            <span>{count} ({pct}%)</span>
                          </div>
                          <div
                            className="h-2 rounded-full overflow-hidden"
                            style={{ background: "var(--color-surface-inset)" }}
                            role="progressbar"
                            aria-label={`${formatIntent(intent)} share`}
                            aria-valuenow={pct}
                            aria-valuemin={0}
                            aria-valuemax={100}
                          >
                            <div className="h-full rounded-full" style={{ width: `${pct}%`, background: "var(--color-accent)" }} />
                          </div>
                        </div>
                      );
                    })}
                  </div>
                )}
              </section>

              <section className="card" aria-label="Complaint status distribution">
                <div className="flex items-center justify-between mb-3">
                  <h3 className="text-[14px] font-bold" style={{ color: "var(--color-text-primary)" }}>
                    Complaint Status Distribution
                  </h3>
                  <span className="text-[12px]" style={{ color: "var(--color-text-muted)" }}>
                    {complaintTotal} ticket(s)
                  </span>
                </div>
                {complaintEntries.length === 0 || complaintTotal === 0 ? (
                  <EmptyState
                    title="No complaint tickets recorded"
                    description="6-stage lifecycle distribution appears once complaints are logged."
                  />
                ) : (
                  <div className="space-y-2.5" role="list">
                    {complaintEntries.map(([stage, count]) => {
                      const pct = Math.round((Number(count) / complaintTotal) * 100);
                      return (
                        <div key={stage} role="listitem">
                          <div className="flex justify-between items-center text-[12.5px] mb-1">
                            <StatusBadge value={stage} />
                            <span>{count} ({pct}%)</span>
                          </div>
                          <div
                            className="h-2 rounded-full overflow-hidden"
                            style={{ background: "var(--color-surface-inset)" }}
                            role="progressbar"
                            aria-label={`${stage} share`}
                            aria-valuenow={pct}
                            aria-valuemin={0}
                            aria-valuemax={100}
                          >
                            <div className="h-full rounded-full" style={{ width: `${pct}%`, background: "var(--color-coral)" }} />
                          </div>
                        </div>
                      );
                    })}
                  </div>
                )}
              </section>
            </div>

            <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
              <div className="card p-0 overflow-hidden">
                <div className="px-5 py-3.5 flex items-center justify-between" style={{ borderBottom: "1px solid var(--color-border)" }}>
                  <h3 className="text-[14px] font-bold">Recent Calls (PII Masked)</h3>
                  <Link to="/call-history" className="text-[12px] font-semibold" style={{ color: "var(--color-accent)" }}>
                    View all
                  </Link>
                </div>
                {!data.recent_calls || data.recent_calls.length === 0 ? (
                  <div className="p-4">
                    <EmptyState title="No recent calls" description="Persisted calls will list here." />
                  </div>
                ) : (
                  <div className="overflow-x-auto">
                    <table>
                      <thead>
                        <tr>
                          <th scope="col">Call ID</th>
                          <th scope="col">Caller</th>
                          <th scope="col">Lang</th>
                          <th scope="col">Duration</th>
                          <th scope="col">Status</th>
                        </tr>
                      </thead>
                      <tbody>
                        {data.recent_calls.map((c) => (
                          <tr key={c.provider_call_id}>
                            <td className="font-mono text-[12px]">{String(c.provider_call_id).slice(0, 18)}</td>
                            <td className="font-mono text-[12px]">{c.caller_masked}</td>
                            <td className="text-[12.5px]">{c.detected_language || "—"}</td>
                            <td className="text-[12.5px]">{c.duration_seconds}s</td>
                            <td><StatusBadge value={c.status} /></td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                )}
              </div>

              <div className="card p-0 overflow-hidden">
                <div className="px-5 py-3.5 flex items-center justify-between" style={{ borderBottom: "1px solid var(--color-border)" }}>
                  <h3 className="text-[14px] font-bold">Priority Open Complaints</h3>
                  <Link to="/complaints" className="text-[12px] font-semibold" style={{ color: "var(--color-accent)" }}>
                    Manage
                  </Link>
                </div>
                {!data.priority_complaints || data.priority_complaints.length === 0 ? (
                  <div className="p-4">
                    <EmptyState title="No open complaints" description="Open citizen tickets sorted by priority appear here." />
                  </div>
                ) : (
                  <div className="overflow-x-auto">
                    <table>
                      <thead>
                        <tr>
                          <th scope="col">Ticket</th>
                          <th scope="col">Title</th>
                          <th scope="col">Priority</th>
                          <th scope="col">Status</th>
                        </tr>
                      </thead>
                      <tbody>
                        {data.priority_complaints.map((cmp) => (
                          <tr key={cmp.complaint_id}>
                            <td className="font-mono text-[12px]">{cmp.ticket_number}</td>
                            <td className="text-[12.5px]">{cmp.title}</td>
                            <td><StatusBadge value={cmp.priority} /></td>
                            <td><StatusBadge value={cmp.status} /></td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                )}
              </div>
            </div>
          </>
      )}
    </div>
  );
}
