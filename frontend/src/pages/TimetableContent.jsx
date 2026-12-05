import React, { useCallback, useEffect, useState } from "react";
import { Clock, RefreshCw, Search } from "lucide-react";
import { adminApi, ApiError, isAbortError } from "../api/client";
import { useAuth } from "../auth/rbac";
import { useLatestRequest } from "../hooks/useLatestRequest";
import {
  EmptyState,
  ErrorBanner,
  LoadingState,
  PageHeader,
  PaginationFooter,
  StatusBadge,
} from "../components/ui/ConsolePrimitives";

export default function TimetableContent() {
  const { hasPermission } = useAuth();
  const canRead = hasPermission("knowledge:read");
  const [routes, setRoutes] = useState([]);
  const [rno, setRno] = useState("");
  const [appliedRno, setAppliedRno] = useState("");
  const [trips, setTrips] = useState([]);
  const [total, setTotal] = useState(0);
  const [offset, setOffset] = useState(0);
  const [limit] = useState(50);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);
  const { next, isLatest } = useLatestRequest();

  useEffect(() => {
    if (!canRead) return;
    const ctrl = new AbortController();
    adminApi
      .listKnowledgeRoutes({ limit: 500, offset: 0 }, ctrl.signal)
      .then((res) => {
        if (!ctrl.signal.aborted) setRoutes(res.items || []);
      })
      .catch(() => {});
    return () => ctrl.abort();
  }, [canRead]);

  const loadTrips = useCallback(
    async (routeNo, targetOffset) => {
      if (!canRead) {
        setLoading(false);
        return;
      }
      const { seq, signal } = next();
      setLoading(true);
      setError(null);
      try {
        const res = await adminApi.listKnowledgeTimetables(
          { rno: String(routeNo || "").trim() || undefined, limit, offset: targetOffset },
          signal
        );
        if (isLatest(seq)) {
          setTrips(res.items || []);
          setTotal(res.total || 0);
        }
      } catch (err) {
        if (!isAbortError(err) && isLatest(seq)) {
          setError(err instanceof ApiError ? err.message : "Failed to load timetable trips.");
        }
      } finally {
        if (isLatest(seq)) {
          setLoading(false);
        }
      }
    },
    [canRead, limit, next, isLatest]
  );

  useEffect(() => {
    loadTrips(appliedRno, offset);
  }, [appliedRno, offset, loadTrips]);

  if (!canRead) {
    return (
      <div className="p-4 sm:p-6">
        <ErrorBanner message="Access Denied: Your role does not include knowledge:read permission." />
      </div>
    );
  }

  const uniqueRnos = Array.from(new Set(routes.map((r) => String(r.rno || r.route_number || "")).filter(Boolean)));

  return (
    <div className="p-4 sm:p-6 space-y-4">
      <PageHeader
        title="Bus Timetable Explorer (Read-Only)"
        subtitle="Verified schedule trips from /api/admin/knowledge/timetables using actual starttrip/endtrip/eta/arrivalatdestination fields."
        actions={
          <button
            type="button"
            onClick={() => loadTrips(appliedRno, offset)}
            className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-md border bg-white text-[13px] font-semibold focus-ring"
            style={{ borderColor: "var(--color-border-strong)" }}
          >
            <RefreshCw className="size-3.5" />
            Refresh
          </button>
        }
      />

      <form
        onSubmit={(e) => {
          e.preventDefault();
          const trimmed = rno.trim();
          if (trimmed !== appliedRno) {
            setAppliedRno(trimmed);
            if (offset !== 0) setOffset(0);
          } else if (offset !== 0) {
            setOffset(0);
          } else {
            loadTrips(trimmed, 0);
          }
        }}
        className="card flex flex-wrap items-center gap-2.5 p-3.5"
      >
        <select
          aria-label="Filter timetable by route number"
          value={rno}
          onChange={(e) => {
            const nextVal = e.target.value;
            setRno(nextVal);
            setAppliedRno(nextVal);
            if (offset !== 0) setOffset(0);
          }}
          className="px-2.5 py-1.5 text-[13px]"
        >
          <option value="">All Route Numbers ({uniqueRnos.length})</option>
          {uniqueRnos.map((no) => (
            <option key={no} value={no}>
              Route {no}
            </option>
          ))}
        </select>
        <div className="relative flex-1 min-w-[180px]">
          <Search className="size-4 absolute left-2.5 top-1/2 -translate-y-1/2 pointer-events-none" style={{ color: "var(--color-text-muted)" }} />
          <input
            type="text"
            aria-label="Enter route number"
            value={rno}
            onChange={(e) => setRno(e.target.value)}
            placeholder="Type route number (e.g., 101, 103)…"
            className="w-full pl-8 pr-3 py-1.5 text-[13px]"
          />
        </div>
        <button
          type="submit"
          className="px-3.5 py-1.5 rounded-md text-[13px] font-semibold text-white"
          style={{ background: "var(--color-accent)" }}
        >
          Filter Trips
        </button>
      </form>

      <ErrorBanner message={error} onRetry={() => loadTrips(appliedRno, offset)} />

      {loading ? (
        <LoadingState rows={6} label="Loading GTFS timetables" />
      ) : (
        <div className="card p-0 overflow-hidden">
          {trips.length === 0 ? (
            <div className="p-4">
              <EmptyState title="No timetable trips found" description="Try clearing the route filter or choosing another route number." />
            </div>
          ) : (
            <div className="overflow-x-auto">
              <table>
                <thead>
                  <tr>
                    <th scope="col">Route</th>
                    <th scope="col">Trip ID</th>
                    <th scope="col">Departure (starttrip)</th>
                    <th scope="col">Arrival (endtrip)</th>
                    <th scope="col">ETA</th>
                    <th scope="col">Destination Arrival</th>
                    <th scope="col">Vehicle</th>
                    <th scope="col">Status</th>
                  </tr>
                </thead>
                <tbody>
                  {trips.map((t, idx) => (
                    <tr key={`${t.tripid || idx}-${t.rno || ""}`}>
                      <td className="font-mono font-semibold text-[12.5px]">
                        <Clock className="inline size-3.5 mr-1" />
                        {t.rno || t.routeno || "—"}
                      </td>
                      <td className="font-mono text-[12px]">{t.tripid ?? "—"}</td>
                      <td className="font-mono text-[12.5px]">{t.starttrip || "—"}</td>
                      <td className="font-mono text-[12.5px]">{t.endtrip || "—"}</td>
                      <td className="font-mono text-[12.5px]">{t.eta || "—"}</td>
                      <td className="font-mono text-[12.5px]">{t.arrivalatdestination || "—"}</td>
                      <td className="font-mono text-[12px]">{t.vehicleno || "—"}</td>
                      <td><StatusBadge value={t.trip_status || "SCHEDULED"} /></td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
          <PaginationFooter total={total} limit={limit} offset={offset} onChange={setOffset} />
        </div>
      )}
    </div>
  );
}
