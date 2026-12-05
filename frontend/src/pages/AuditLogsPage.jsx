import React, { useEffect, useState } from "react";
import { Download, ScrollText, Search } from "lucide-react";
import { adminApi, isAbortError } from "../api/client";
import { useAuth } from "../auth/rbac";
import { useLatestRequest } from "../hooks/useLatestRequest";
import { KpiCard } from "../components/ui/KpiCard";
import { AccessibleModal } from "../components/ui/Modal";
import {
  EmptyState,
  ErrorBanner,
  LoadingState,
  PageHeader,
  PaginationFooter,
  StatusBadge,
} from "../components/ui/ConsolePrimitives";

export function AuditLogsPage() {
  const { hasPermission } = useAuth();
  const canRead = hasPermission("audit_logs:read");
  const { next, isLatest } = useLatestRequest();

  const [items, setItems] = useState([]);
  const [total, setTotal] = useState(0);
  const [offset, setOffset] = useState(0);
  const limit = 25;

  const [actor, setActor] = useState("");
  const [action, setAction] = useState("");
  const [resourceType, setResourceType] = useState("");
  const [dateFrom, setDateFrom] = useState("");
  const [dateTo, setDateTo] = useState("");
  const [appliedFilters, setAppliedFilters] = useState({
    actor: "",
    action: "",
    resourceType: "",
    dateFrom: "",
    dateTo: "",
  });

  const [loading, setLoading] = useState(true);
  const [exporting, setExporting] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [selected, setSelected] = useState(null);

  useEffect(() => {
    if (!canRead) {
      setLoading(false);
      return;
    }
    const { seq, signal } = next();
    setLoading(true);
    setError("");
    adminApi
      .listAuditLogs(
        {
          actor: appliedFilters.actor || undefined,
          action: appliedFilters.action || undefined,
          resource_type: appliedFilters.resourceType || undefined,
          date_from: appliedFilters.dateFrom || undefined,
          date_to: appliedFilters.dateTo || undefined,
          limit,
          offset,
        },
        signal
      )
      .then((res) => {
        if (!isLatest(seq)) return;
        setItems(Array.isArray(res?.items) ? res.items : []);
        setTotal(Number(res?.total ?? 0));
      })
      .catch((err) => {
        if (isAbortError(err) || !isLatest(seq)) return;
        setError(err instanceof Error ? err.message : "Failed to load audit logs");
      })
      .finally(() => {
        if (isLatest(seq)) setLoading(false);
      });
  }, [canRead, offset, appliedFilters, next, isLatest]);

  const applyFilters = (e) => {
    e.preventDefault();
    if (dateFrom && dateTo && dateFrom > dateTo) {
      setError("'From date' must not be later than 'To date'.");
      return;
    }
    setError("");
    setAppliedFilters({
      actor: actor.trim(),
      action: action.trim(),
      resourceType: resourceType.trim(),
      dateFrom,
      dateTo,
    });
    if (offset !== 0) setOffset(0);
  };

  const handleExport = async (fmt) => {
    setExporting(true);
    setError("");
    try {
      await adminApi.exportAuditLogs(
        {
          actor: appliedFilters.actor || undefined,
          action: appliedFilters.action || undefined,
          resource_type: appliedFilters.resourceType || undefined,
          date_from: appliedFilters.dateFrom || undefined,
          date_to: appliedFilters.dateTo || undefined,
        },
        fmt
      );
      setNotice(`Exported audit logs (${fmt.toUpperCase()}) with active filters.`);
    } catch (err) {
      setError(err instanceof Error ? err.message : `Failed to export audit logs (${fmt.toUpperCase()})`);
    } finally {
      setExporting(false);
    }
  };

  if (!canRead) {
    return (
      <div className="p-4 sm:p-6">
        <ErrorBanner message="Access Denied: Your role does not include audit_logs:read permission." />
      </div>
    );
  }

  return (
    <div className="p-4 sm:p-6 space-y-5 max-w-[1440px] mx-auto">
      <PageHeader
        title="Administrative Audit Logs (Append-Only)"
        subtitle="Immutable trail of logins, complaint/incident transitions, RBAC changes, and exports backed by /api/admin/audit-logs."
        actions={
          <div className="flex flex-wrap gap-2">
            <button
              type="button"
              disabled={exporting}
              onClick={() => handleExport("csv")}
              className="inline-flex items-center gap-1.5 px-3 py-2 rounded-lg text-[12.5px] font-semibold border bg-white focus-ring disabled:opacity-60"
              style={{ borderColor: "var(--color-border-strong)" }}
            >
              <Download className="size-3.5" />
              {exporting ? "Exporting…" : "Export CSV"}
            </button>
            <button
              type="button"
              disabled={exporting}
              onClick={() => handleExport("json")}
              className="inline-flex items-center gap-1.5 px-3 py-2 rounded-lg text-[12.5px] font-semibold border bg-white focus-ring disabled:opacity-60"
              style={{ borderColor: "var(--color-border-strong)" }}
            >
              <Download className="size-3.5" />
              JSON
            </button>
          </div>
        }
      />

      {notice && (
        <div
          role="status"
          className="p-3 rounded-lg text-[13px] font-medium flex items-center justify-between gap-2"
          style={{
            background: "var(--color-success-subtle)",
            color: "var(--color-success)",
            border: "1px solid rgba(30, 122, 86, 0.25)",
          }}
        >
          <span>{notice}</span>
          <button type="button" onClick={() => setNotice("")} className="text-[12px] underline focus-ring">
            Dismiss
          </button>
        </div>
      )}

      <ErrorBanner message={error} />

      <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
        <KpiCard label="Total Matching Audit Entries" value={total} icon={ScrollText} tone="accent" />
        <KpiCard label="Entries In Current View" value={items.length} icon={Search} tone="indigo" />
      </div>

      <form onSubmit={applyFilters} className="card grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-6 gap-3">
        <input
          aria-label="Actor username"
          placeholder="Actor username"
          value={actor}
          onChange={(e) => setActor(e.target.value)}
          className="px-3 py-2 rounded-md border text-[13px] focus-ring"
          style={{ borderColor: "var(--color-border-strong)" }}
        />
        <input
          aria-label="Action"
          placeholder="Action (e.g. LOGIN)"
          value={action}
          onChange={(e) => setAction(e.target.value)}
          className="px-3 py-2 rounded-md border text-[13px] focus-ring"
          style={{ borderColor: "var(--color-border-strong)" }}
        />
        <input
          aria-label="Resource type"
          placeholder="Resource (complaint, user…)"
          value={resourceType}
          onChange={(e) => setResourceType(e.target.value)}
          className="px-3 py-2 rounded-md border text-[13px] focus-ring"
          style={{ borderColor: "var(--color-border-strong)" }}
        />
        <input
          aria-label="Date from"
          type="date"
          value={dateFrom}
          onChange={(e) => setDateFrom(e.target.value)}
          className="px-3 py-2 rounded-md border text-[13px] focus-ring"
          style={{ borderColor: "var(--color-border-strong)" }}
        />
        <input
          aria-label="Date to"
          type="date"
          value={dateTo}
          onChange={(e) => setDateTo(e.target.value)}
          className="px-3 py-2 rounded-md border text-[13px] focus-ring"
          style={{ borderColor: "var(--color-border-strong)" }}
        />
        <button
          type="submit"
          className="px-4 py-2 rounded-md text-[13px] font-semibold text-white focus-ring"
          style={{ background: "var(--color-accent)" }}
        >
          Filter Logs
        </button>
      </form>

      {loading ? (
        <LoadingState label="Loading immutable audit trail…" rows={6} />
      ) : items.length === 0 ? (
        <EmptyState
          title="No audit log entries match current filters"
          description="Try broadening actor, action, or date filters."
        />
      ) : (
        <div className="card p-0 overflow-hidden">
          <div className="table-scroll">
            <table className="data-table">
              <thead>
                <tr>
                  <th scope="col">Timestamp</th>
                  <th scope="col">Actor</th>
                  <th scope="col">Action</th>
                  <th scope="col">Resource</th>
                  <th scope="col">Method &amp; Path</th>
                  <th scope="col">Status</th>
                </tr>
              </thead>
              <tbody>
                {items.map((row) => (
                  <tr
                    key={row.audit_id}
                    className="cursor-pointer focus-ring"
                    tabIndex={0}
                    role="button"
                    aria-label={`Inspect audit entry ${row.action || row.audit_id}`}
                    onClick={() => setSelected(row)}
                    onKeyDown={(e) => {
                      if (e.key === "Enter" || e.key === " ") {
                        e.preventDefault();
                        setSelected(row);
                      }
                    }}
                  >
                    <td className="font-mono text-[11.5px]" style={{ color: "var(--color-text-muted)" }}>
                      {row.created_at ? new Date(row.created_at).toLocaleString() : "—"}
                    </td>
                    <td>
                      <div className="font-mono text-[12px] font-semibold">{row.actor_username || "system"}</div>
                      {row.actor_role && (
                        <div className="text-[11px]" style={{ color: "var(--color-text-muted)" }}>
                          {row.actor_role}
                        </div>
                      )}
                    </td>
                    <td className="font-mono text-[12px] font-semibold">{row.action}</td>
                    <td className="font-mono text-[12px]">
                      {row.resource_type}
                      {row.resource_id ? `:${row.resource_id}` : ""}
                    </td>
                    <td className="font-mono text-[11.5px] max-w-xs truncate">
                      {row.method} {row.path}
                    </td>
                    <td>
                      <StatusBadge value={row.status_code >= 400 ? "FAILED" : "OK"} />
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <PaginationFooter total={total} limit={limit} offset={offset} onChange={setOffset} />
        </div>
      )}

      <AccessibleModal
        open={Boolean(selected)}
        onClose={() => setSelected(null)}
        title={selected ? `Audit Entry: ${selected.action}` : "Audit Entry"}
        subtitle={selected?.created_at ? new Date(selected.created_at).toLocaleString() : undefined}
        maxWidth="640px"
      >
        {selected && (
          <div className="space-y-3 text-[12.5px]">
            <dl className="grid grid-cols-2 gap-2 p-3 rounded border" style={{ borderColor: "var(--color-border)" }}>
              <div>
                <dt style={{ color: "var(--color-text-muted)" }}>Actor</dt>
                <dd className="font-mono font-semibold">{selected.actor_username || "system"}</dd>
              </div>
              <div>
                <dt style={{ color: "var(--color-text-muted)" }}>Role</dt>
                <dd className="font-mono">{selected.actor_role || "—"}</dd>
              </div>
              <div>
                <dt style={{ color: "var(--color-text-muted)" }}>HTTP Endpoint</dt>
                <dd className="font-mono">
                  {selected.method} {selected.path} ({selected.status_code})
                </dd>
              </div>
              <div>
                <dt style={{ color: "var(--color-text-muted)" }}>Correlation ID</dt>
                <dd className="font-mono break-all">{selected.correlation_id || "—"}</dd>
              </div>
            </dl>
            <div>
              <div className="font-semibold mb-1">Sanitized Details</div>
              <pre
                className="p-3 rounded-lg border font-mono text-[11.5px] overflow-x-auto"
                style={{ borderColor: "var(--color-border)", background: "var(--color-surface-subtle)" }}
              >
                {JSON.stringify(selected.details || {}, null, 2)}
              </pre>
            </div>
          </div>
        )}
      </AccessibleModal>
    </div>
  );
}
export default AuditLogsPage;
