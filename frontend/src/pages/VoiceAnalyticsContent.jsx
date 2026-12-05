import React, { useCallback, useEffect, useState } from "react";
import { Activity, BarChart3, CheckCircle2, Clock, Download, PhoneCall } from "lucide-react";
import { Bar, BarChart, CartesianGrid, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import { adminApi, ApiError, isAbortError } from "../api/client";
import { useAuth } from "../auth/rbac";
import { useLatestRequest } from "../hooks/useLatestRequest";
import { KpiCard } from "../components/ui/KpiCard";
import { EmptyState, ErrorBanner, LoadingState, PageHeader } from "../components/ui/ConsolePrimitives";

export default function VoiceAnalyticsContent() {
  const { hasPermission } = useAuth();
  const canRead = hasPermission("analytics:read");
  const [days, setDays] = useState(30);
  const [dateFrom, setDateFrom] = useState("");
  const [dateTo, setDateTo] = useState("");
  const [applied, setApplied] = useState({ days: 30, dateFrom: "", dateTo: "" });
  const [data, setData] = useState(null);
  const [loading, setLoading] = useState(true);
  const [exporting, setExporting] = useState(false);
  const [error, setError] = useState(null);
  const { next, isLatest } = useLatestRequest();

  const load = useCallback(async () => {
    if (!canRead) {
      setLoading(false);
      return;
    }
    const { seq, signal } = next();
    setLoading(true);
    setError(null);
    try {
      const params =
        applied.dateFrom || applied.dateTo
          ? { date_from: applied.dateFrom || undefined, date_to: applied.dateTo || undefined }
          : { days: applied.days };
      const res = await adminApi.getAnalytics(params, signal);
      if (isLatest(seq)) {
        setData(res);
      }
    } catch (err) {
      if (!isAbortError(err) && isLatest(seq)) {
        setError(err instanceof ApiError ? err.message : "Failed to load analytics.");
      }
    } finally {
      if (isLatest(seq)) {
        setLoading(false);
      }
    }
  }, [canRead, applied, next, isLatest]);

  useEffect(() => {
    load();
  }, [load]);

  if (!canRead) {
    return (
      <div className="p-4 sm:p-6">
        <ErrorBanner message="Access Denied: Your role does not include analytics:read permission." />
      </div>
    );
  }

  const handleExport = async () => {
    setExporting(true);
    setError(null);
    try {
      const params =
        applied.dateFrom || applied.dateTo
          ? { date_from: applied.dateFrom || undefined, date_to: applied.dateTo || undefined }
          : { days: applied.days };
      await adminApi.exportAnalytics(params, "csv");
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "Analytics export failed.");
    } finally {
      setExporting(false);
    }
  };

  const trends = data?.daily_trends || data?.trends || [];

  return (
    <div className="p-4 sm:p-6 space-y-5">
      <PageHeader
        title="Voice Analytics & Trends"
        subtitle="Aggregations computed directly from SQLite WAL call records, turn latencies, and complaint SLAs."
        actions={
          <button
            type="button"
            disabled={exporting}
            onClick={handleExport}
            className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-md border bg-white text-[13px] font-semibold focus-ring disabled:opacity-50"
            style={{ borderColor: "var(--color-border-strong)" }}
          >
            <Download className="size-3.5" />
            {exporting ? "Exporting…" : "Export CSV"}
          </button>
        }
      />

      <form
        onSubmit={(e) => {
          e.preventDefault();
          if (dateFrom && dateTo && dateFrom > dateTo) {
            setError("Invalid date range: 'From date' must not be after 'To date'.");
            return;
          }
          setApplied({ days, dateFrom, dateTo });
        }}
        className="card flex flex-wrap items-center gap-2.5 p-3.5"
      >
        <select
          aria-label="Analytics time preset"
          value={days}
          onChange={(e) => {
            const nextDays = Number(e.target.value);
            setDays(nextDays);
            setDateFrom("");
            setDateTo("");
            setApplied({ days: nextDays, dateFrom: "", dateTo: "" });
          }}
          className="px-2.5 py-1.5 text-[13px]"
        >
          <option value={7}>Last 7 Days</option>
          <option value={14}>Last 14 Days</option>
          <option value={30}>Last 30 Days</option>
          <option value={90}>Last 90 Days</option>
        </select>
        <input type="date" aria-label="From date" value={dateFrom} onChange={(e) => setDateFrom(e.target.value)} className="px-2.5 py-1.5 text-[13px]" />
        <input type="date" aria-label="To date" value={dateTo} onChange={(e) => setDateTo(e.target.value)} className="px-2.5 py-1.5 text-[13px]" />
        <button
          type="submit"
          className="px-3.5 py-1.5 rounded-md text-[13px] font-semibold text-white focus-ring"
          style={{ background: "var(--color-accent)" }}
        >
          Apply Window
        </button>
        {(dateFrom || dateTo || applied.dateFrom || applied.dateTo) && (
          <button
            type="button"
            onClick={() => {
              setDateFrom("");
              setDateTo("");
              setApplied({ days, dateFrom: "", dateTo: "" });
            }}
            className="px-3 py-1.5 rounded-md border bg-white text-[13px] font-semibold"
            style={{ borderColor: "var(--color-border-strong)" }}
          >
            Clear Dates
          </button>
        )}
      </form>

      <ErrorBanner message={error} onRetry={load} />

      {loading && !data ? (
        <LoadingState rows={6} label="Loading voice analytics" />
      ) : (
        data && (
          <>
            <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-4">
              <KpiCard
                label="Total Calls"
                value={data.total_calls ?? 0}
                context={`Completed: ${data.completed_calls ?? 0} · Failed: ${data.failed_calls ?? 0}`}
                tone="accent"
                icon={PhoneCall}
              />
              <KpiCard
                label="Completion Rate"
                value={`${data.completion_rate ?? 0}%`}
                context={`Fallback: ${data.fallback_rate ?? 0}%`}
                tone="success"
                icon={CheckCircle2}
              />
              <KpiCard
                label="Avg Duration"
                value={`${data.avg_duration_seconds ?? 0}s`}
                context={`Min: ${data.min_duration_seconds ?? "N/A"} · Max: ${data.max_duration_seconds ?? "N/A"}`}
                tone="neutral"
                icon={Clock}
              />
              <KpiCard
                label="SLA Compliance"
                value={`${data.sla_compliance_rate ?? 100}%`}
                context={`Breached: ${data.complaint_metrics?.breached ?? 0} / ${data.complaint_metrics?.total ?? 0}`}
                tone={(data.complaint_metrics?.breached ?? 0) > 0 ? "warning" : "success"}
                icon={Activity}
              />
            </div>

            <section className="card" aria-label="Daily call volume chart">
              <div className="flex items-center justify-between mb-3">
                <h3 className="text-[14px] font-bold flex items-center gap-2">
                  <BarChart3 className="size-4" style={{ color: "var(--color-accent)" }} />
                  Daily Call Volume Trends
                </h3>
              </div>
              {trends.length === 0 ? (
                <EmptyState title="No trend rows in window" description="Select a wider date range to view daily aggregates." />
              ) : (
                <div className="h-64 w-full">
                  <ResponsiveContainer width="100%" height="100%">
                    <BarChart data={trends}>
                      <CartesianGrid strokeDasharray="3 3" stroke="rgba(19,32,56,0.08)" />
                      <XAxis dataKey="date" tick={{ fontSize: 11 }} />
                      <YAxis allowDecimals={false} tick={{ fontSize: 11 }} />
                      <Tooltip />
                      <Bar dataKey="total_calls" name="Total Calls" fill="#1B3B6F" radius={[4, 4, 0, 0]} />
                      <Bar dataKey="completed_calls" name="Completed" fill="#1E7A56" radius={[4, 4, 0, 0]} />
                    </BarChart>
                  </ResponsiveContainer>
                </div>
              )}
            </section>

            <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
              <section className="card" aria-label="Language distribution">
                <h3 className="text-[14px] font-bold mb-3">Language Distribution</h3>
                {(data.language_distribution || []).length === 0 ? (
                  <EmptyState title="No language records" description="No calls recorded in window." />
                ) : (
                  <div className="space-y-2.5">
                    {data.language_distribution.map((row) => {
                      const pct = data.total_calls > 0 ? Math.round((row.count / data.total_calls) * 100) : 0;
                      return (
                        <div key={row.language}>
                          <div className="flex justify-between text-[12.5px] mb-1">
                            <strong>{row.language}</strong>
                            <span>{row.count} ({pct}%)</span>
                          </div>
                          <div
                            className="h-2 rounded-full overflow-hidden"
                            style={{ background: "var(--color-surface-inset)" }}
                            role="progressbar"
                            aria-label={`${row.language} share`}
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

              <section className="card p-0 overflow-hidden" aria-label="Intent distribution and latency">
                <div className="px-5 py-3.5" style={{ borderBottom: "1px solid var(--color-border)" }}>
                  <h3 className="text-[14px] font-bold">Intent Distribution &amp; Latency</h3>
                </div>
                {(data.intent_distribution || []).length === 0 ? (
                  <div className="p-4">
                    <EmptyState title="No turn intents recorded" description="Conversational turn intents appear here." />
                  </div>
                ) : (
                  <div className="overflow-x-auto">
                    <table>
                      <thead>
                        <tr>
                          <th scope="col">Intent</th>
                          <th scope="col">Turns</th>
                          <th scope="col">Avg Latency</th>
                        </tr>
                      </thead>
                      <tbody>
                        {data.intent_distribution.map((row) => (
                          <tr key={row.intent}>
                            <td className="font-mono text-[12px]">{row.intent}</td>
                            <td className="text-[12.5px]">{row.count}</td>
                            <td className="text-[12.5px]">{row.avg_latency_ms != null ? `${row.avg_latency_ms}ms` : "N/A"}</td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                )}
              </section>
            </div>
          </>
        )
      )}
    </div>
  );
}
