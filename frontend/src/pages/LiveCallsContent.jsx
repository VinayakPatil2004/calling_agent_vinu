import React, { useCallback, useEffect, useState } from "react";
import { Activity, PhoneCall, RefreshCw } from "lucide-react";
import { adminApi, ApiError, isAbortError } from "../api/client";
import { useAuth } from "../auth/rbac";
import { useLatestRequest } from "../hooks/useLatestRequest";
import { LiveVoiceAgentPanel } from "../components/LiveVoiceAgentPanel";
import { KpiCard } from "../components/ui/KpiCard";
import {
  EmptyState,
  ErrorBanner,
  LoadingState,
  PageHeader,
  StatusBadge,
} from "../components/ui/ConsolePrimitives";

export default function LiveCallsContent() {
  const { hasPermission } = useAuth();
  const canRead = hasPermission("calls:read");
  const [overview, setOverview] = useState(null);
  const [recentCalls, setRecentCalls] = useState([]);
  const [loading, setLoading] = useState(true);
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
      const [ovRes, callsRes] = await Promise.all([
        adminApi.getOverview(1, signal),
        adminApi.listCalls({ limit: 25, offset: 0 }, signal),
      ]);
      if (isLatest(seq)) {
        setOverview(ovRes);
        setRecentCalls(callsRes.items || []);
      }
    } catch (err) {
      if (!isAbortError(err) && isLatest(seq)) {
        setError(err instanceof ApiError ? err.message : "Failed to load call activity.");
      }
    } finally {
      if (isLatest(seq)) {
        setLoading(false);
      }
    }
  }, [canRead, next, isLatest]);

  useEffect(() => {
    load();
  }, [load]);

  if (!canRead) {
    return (
      <div className="p-4 sm:p-6">
        <ErrorBanner message="Access Denied: Your role does not include calls:read permission." />
      </div>
    );
  }

  return (
    <div className="p-4 sm:p-6 space-y-5">
      <PageHeader
        title="Calling Agent & Live Session Monitor"
        subtitle="Reads active call telemetry from /api/admin/overview and recent calls from /api/admin/calls. Interactive browser voice remains BLOCKED."
        actions={
          <button
            type="button"
            onClick={load}
            className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-md border bg-white text-[13px] font-semibold focus-ring"
            style={{ borderColor: "var(--color-border-strong)" }}
          >
            <RefreshCw className="size-3.5" />
            Refresh
          </button>
        }
      />

      <LiveVoiceAgentPanel />

      <ErrorBanner message={error} onRetry={load} />

      {loading && !overview ? (
        <LoadingState rows={5} label="Loading active call sessions" />
      ) : (
        <>
          <div className="grid grid-cols-1 sm:grid-cols-3 gap-4">
            <KpiCard
              label="Active Calls"
              value={overview?.active_calls ?? 0}
              context={`Active context sessions: ${overview?.active_sessions_count ?? 0}`}
              tone="accent"
              icon={PhoneCall}
              liveDot={Boolean((overview?.active_calls ?? 0) > 0)}
            />
            <KpiCard
              label="Calls Today (IST)"
              value={overview?.total_calls_today ?? 0}
              context={`Completed (window): ${overview?.completed_calls ?? 0}`}
              tone="success"
              icon={Activity}
            />
            <KpiCard
              label="Pilot Boundary"
              value={overview?.health_summary?.pilot_mode_enabled ? "ACTIVE" : "OFF"}
              context="Main PBX 0253-2570000 Preserved"
              tone="neutral"
            />
          </div>

          <div className="card p-0 overflow-hidden">
            <div className="px-5 py-3.5 flex items-center justify-between" style={{ borderBottom: "1px solid var(--color-border)" }}>
              <h3 className="text-[14px] font-bold">Recent Persisted Calls</h3>
              <StatusBadge value="PARTIALLY INTEGRATED" />
            </div>
            {recentCalls.length === 0 ? (
              <div className="p-4">
                <EmptyState
                  title="No call records stored yet"
                  description="Calls handled via VoiceLink or WebRTC will appear here automatically."
                />
              </div>
            ) : (
              <div className="overflow-x-auto">
                <table>
                  <thead>
                    <tr>
                      <th scope="col">Call ID</th>
                      <th scope="col">Masked Caller</th>
                      <th scope="col">IST Date</th>
                      <th scope="col">Language</th>
                      <th scope="col">Primary Intent</th>
                      <th scope="col">Duration</th>
                      <th scope="col">Status</th>
                    </tr>
                  </thead>
                  <tbody>
                    {recentCalls.map((c) => (
                      <tr key={c.provider_call_id}>
                        <td className="font-mono text-[12px]">{c.provider_call_id}</td>
                        <td className="font-mono text-[12px]">{c.caller_masked}</td>
                        <td className="text-[12.5px]">{c.ist_date}</td>
                        <td className="text-[12.5px]">{c.detected_language || "—"}</td>
                        <td className="font-mono text-[12px]">{c.primary_intent || "—"}</td>
                        <td className="text-[12.5px]">{c.duration_seconds}s</td>
                        <td><StatusBadge value={c.status} /></td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </div>
        </>
      )}
    </div>
  );
}
