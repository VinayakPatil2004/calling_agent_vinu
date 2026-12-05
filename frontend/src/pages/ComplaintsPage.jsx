import React, { useCallback, useEffect, useRef, useState } from "react";
import { AlertTriangle, CheckCircle2, Download, Plus, Search, UserPlus } from "lucide-react";
import { adminApi, isAbortError } from "../api/client";
import { useAuth } from "../auth/rbac";
import { useLatestRequest } from "../hooks/useLatestRequest";
import {
  buildComplaintTransitionPayload,
  getNextComplaintStage,
  mergeCaseListItem,
  unwrapComplaintResponse,
} from "../utils/caseContracts";
import { KpiCard } from "../components/ui/KpiCard";
import { AccessibleModal } from "../components/ui/Modal";
import { ConfirmDialog } from "../components/ui/ConfirmDialog";
import {
  EmptyState,
  ErrorBanner,
  LoadingState,
  PageHeader,
  PaginationFooter,
  StatusBadge,
} from "../components/ui/ConsolePrimitives";

const COMPLAINT_CATEGORIES = [
  "bus_not_arrived",
  "bus_delay",
  "driver_complaint",
  "conductor_behavior",
  "cleanliness",
  "overcrowding",
  "route_issue",
  "fare",
  "safety",
  "lost_property",
  "other",
];

export function ComplaintsPage() {
  const { user: currentUser, hasPermission } = useAuth();
  const canRead = hasPermission("complaints:read");
  const canWrite = hasPermission("complaints:write");
  const canReadUsers = hasPermission("users:read");
  const { next, isLatest } = useLatestRequest();
  const detailReq = useLatestRequest();

  const [items, setItems] = useState([]);
  const [total, setTotal] = useState(0);
  const [offset, setOffset] = useState(0);
  const limit = 20;

  const [q, setQ] = useState("");
  const [appliedQ, setAppliedQ] = useState("");
  const [statusFilter, setStatusFilter] = useState("");
  const [priorityFilter, setPriorityFilter] = useState("");
  const [slaBreached, setSlaBreached] = useState("");
  const [reloadTick, setReloadTick] = useState(0);

  const [loading, setLoading] = useState(true);
  const [exporting, setExporting] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  const [users, setUsers] = useState([]);
  const [showCreate, setShowCreate] = useState(false);
  const [createBusy, setCreateBusy] = useState(false);
  const [createError, setCreateError] = useState("");
  const [newForm, setNewForm] = useState({
    category: "bus_delay",
    priority: "MEDIUM",
    title: "",
    description: "",
    call_id: "",
    route_number: "",
    stop_name: "",
  });

  const [selected, setSelected] = useState(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [detailError, setDetailError] = useState("");
  const [transitionNotes, setTransitionNotes] = useState("");
  const [resolutionNotes, setResolutionNotes] = useState("");
  const [assignUid, setAssignUid] = useState("");
  const [commentText, setCommentText] = useState("");
  const [confirmCloseOpen, setConfirmCloseOpen] = useState(false);
  const [mutating, setMutating] = useState(false);
  const mutatingRef = useRef(false);
  const createBusyRef = useRef(false);

  const syncSelected = useCallback((complaint) => {
    setSelected(complaint);
    setAssignUid(complaint.assigned_to_user_id || "");
    setResolutionNotes(complaint.resolution_notes || "");
  }, []);

  const triggerRefresh = useCallback(
    (resetToFirstPage = false) => {
      if (resetToFirstPage && offset !== 0) {
        setOffset(0);
      } else {
        setReloadTick((n) => n + 1);
      }
    },
    [offset]
  );

  useEffect(() => {
    if (!canRead) {
      setLoading(false);
      return;
    }
    const { seq, signal } = next();
    setLoading(true);
    setError("");
    adminApi
      .listComplaints(
        {
          q: appliedQ || undefined,
          status: statusFilter || undefined,
          priority: priorityFilter || undefined,
          sla_breached: slaBreached || undefined,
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
        setError(err instanceof Error ? err.message : "Failed to load complaints");
      })
      .finally(() => {
        if (isLatest(seq)) setLoading(false);
      });
  }, [canRead, offset, appliedQ, statusFilter, priorityFilter, slaBreached, reloadTick, next, isLatest]);

  useEffect(() => {
    if (!canWrite || !canReadUsers) return;
    const ctrl = new AbortController();
    adminApi
      .listUsers({}, ctrl.signal)
      .then((res) => {
        setUsers(Array.isArray(res?.items) ? res.items : []);
      })
      .catch(() => {
        // Non-blocking fallback if user directory is restricted
      });
    return () => ctrl.abort();
  }, [canWrite, canReadUsers]);

  const openDetail = async (id) => {
    const { seq, signal } = detailReq.next();
    setDetailLoading(true);
    setError("");
    setDetailError("");
    try {
      const raw = await adminApi.getComplaintDetail(id, signal);
      if (!detailReq.isLatest(seq)) return;
      const detail = unwrapComplaintResponse(raw);
      syncSelected(detail);
      setTransitionNotes("");
      setCommentText("");
    } catch (err) {
      if (isAbortError(err) || !detailReq.isLatest(seq)) return;
      setSelected(null);
      setError(err instanceof Error ? err.message : "Failed to fetch complaint details");
    } finally {
      if (detailReq.isLatest(seq)) setDetailLoading(false);
    }
  };

  const handleSearch = (e) => {
    e.preventDefault();
    const nextQ = q.trim();
    if (nextQ === appliedQ) {
      triggerRefresh(true);
      return;
    }
    setAppliedQ(nextQ);
    if (offset !== 0) setOffset(0);
  };

  const handleFilterChange = (setter) => (value) => {
    setter(value);
    if (offset !== 0) setOffset(0);
  };

  const handleExport = async (fmt) => {
    setExporting(true);
    setError("");
    try {
      const meta = await adminApi.exportComplaints(
        {
          q: appliedQ || undefined,
          status: statusFilter || undefined,
          priority: priorityFilter || undefined,
          sla_breached: slaBreached || undefined,
        },
        fmt
      );
      if (meta?.truncated) {
        setNotice(
          `Exported complaints (${fmt.toUpperCase()}) with active filters (truncated at export cap; ${meta.totalCount || "additional"} matching records total).`
        );
      } else {
        setNotice(`Exported complaints (${fmt.toUpperCase()}) with active filters.`);
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : `Failed to export complaints (${fmt.toUpperCase()})`);
    } finally {
      setExporting(false);
    }
  };

  const handleCreate = async (e) => {
    e.preventDefault();
    if (createBusyRef.current) return;
    setCreateError("");
    if (newForm.title.trim().length < 3 || newForm.description.trim().length < 5) {
      setCreateError("Please enter a concise title and problem description.");
      return;
    }
    createBusyRef.current = true;
    setCreateBusy(true);
    try {
      const rawCreated = await adminApi.createComplaint({
        category: newForm.category,
        priority: newForm.priority,
        title: newForm.title.trim(),
        description: newForm.description.trim(),
        call_id: newForm.call_id.trim() || undefined,
        route_number: newForm.route_number.trim() || undefined,
        stop_name: newForm.stop_name.trim() || undefined,
      });
      const created = unwrapComplaintResponse(rawCreated);
      setShowCreate(false);
      setNewForm({
        category: "bus_delay",
        priority: "MEDIUM",
        title: "",
        description: "",
        call_id: "",
        route_number: "",
        stop_name: "",
      });
      setNotice(`Registered ticket ${created.ticket_number || "successfully"}.`);
      triggerRefresh(true);
    } catch (err) {
      setCreateError(err instanceof Error ? err.message : "Failed to register complaint");
    } finally {
      createBusyRef.current = false;
      setCreateBusy(false);
    }
  };

  const executeTransition = async (toStatus) => {
    if (!selected || mutatingRef.current) return;
    mutatingRef.current = true;
    setMutating(true);
    setError("");
    setDetailError("");
    try {
      const rawUpdated = await adminApi.transitionComplaint(
        selected.complaint_id,
        buildComplaintTransitionPayload(toStatus, {
          notes: transitionNotes,
          resolutionNotes,
          assignedToUserId: assignUid,
        })
      );
      const updated = unwrapComplaintResponse(rawUpdated);
      syncSelected(updated);
      setItems((prev) => mergeCaseListItem(prev, updated, "complaint_id"));
      setTransitionNotes("");
      setConfirmCloseOpen(false);
      setNotice(`Ticket ${updated.ticket_number} transitioned to ${updated.status || toStatus}.`);
      triggerRefresh(false);
    } catch (err) {
      setDetailError(err instanceof Error ? err.message : "Failed to transition complaint");
      setConfirmCloseOpen(false);
    } finally {
      mutatingRef.current = false;
      setMutating(false);
    }
  };

  const handleAssign = async () => {
    if (!selected || !assignUid || mutatingRef.current) return;
    mutatingRef.current = true;
    setMutating(true);
    setError("");
    setDetailError("");
    try {
      const rawUpdated = await adminApi.assignComplaint(selected.complaint_id, {
        assigned_to_user_id: assignUid,
        notes: transitionNotes.trim() || undefined,
      });
      const updated = unwrapComplaintResponse(rawUpdated);
      syncSelected(updated);
      setItems((prev) => mergeCaseListItem(prev, updated, "complaint_id"));
      setTransitionNotes("");
      setNotice(`Assigned ticket ${updated.ticket_number}.`);
      triggerRefresh(false);
    } catch (err) {
      setDetailError(err instanceof Error ? err.message : "Failed to assign complaint");
    } finally {
      mutatingRef.current = false;
      setMutating(false);
    }
  };

  const handleAddComment = async (e) => {
    e.preventDefault();
    if (!selected || !commentText.trim() || mutatingRef.current) return;
    mutatingRef.current = true;
    setMutating(true);
    setError("");
    setDetailError("");
    try {
      const rawUpdated = await adminApi.addComplaintComment(selected.complaint_id, commentText.trim());
      const updated = unwrapComplaintResponse(rawUpdated);
      syncSelected(updated);
      setItems((prev) => mergeCaseListItem(prev, updated, "complaint_id"));
      setCommentText("");
      setNotice(`Added internal note to ${updated.ticket_number}.`);
    } catch (err) {
      setDetailError(err instanceof Error ? err.message : "Failed to post note");
    } finally {
      mutatingRef.current = false;
      setMutating(false);
    }
  };

  if (!canRead) {
    return (
      <div className="p-4 sm:p-6">
        <ErrorBanner message="Access Denied: Your role does not include complaints:read permission." />
      </div>
    );
  }

  const slaBreachedCount = items.filter((c) => c.sla_breached).length;
  const openInViewCount = items.filter((c) => !["RESOLVED", "CLOSED"].includes(c.status)).length;
  const nextStage = selected ? getNextComplaintStage(selected.status) : null;

  return (
    <div className="p-4 sm:p-6 space-y-5 max-w-[1440px] mx-auto">
      <PageHeader
        title="Citizen Complaints & SLA Escalations"
        subtitle="Six-stage complaint workflow backed by /api/admin/complaints with SLA tracking and audit history."
        actions={
          <div className="flex flex-wrap items-center gap-2">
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
            {canWrite && (
              <button
                type="button"
                onClick={() => {
                  setCreateError("");
                  setShowCreate(true);
                }}
                className="inline-flex items-center gap-1.5 px-3.5 py-2 rounded-lg text-[13px] font-semibold text-white focus-ring btn-press"
                style={{ background: "var(--color-accent)" }}
              >
                <Plus className="size-4" />
                Register Complaint
              </button>
            )}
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

      <ErrorBanner message={error} onRetry={() => triggerRefresh(false)} />

      <div className="grid grid-cols-1 sm:grid-cols-3 gap-4">
        <KpiCard label="Matching Complaints" value={total} icon={CheckCircle2} tone="accent" />
        <KpiCard label="Open In Current Page" value={openInViewCount} icon={AlertTriangle} tone="warning" />
        <KpiCard
          label="SLA Breached (Page)"
          value={slaBreachedCount}
          icon={AlertTriangle}
          tone={slaBreachedCount > 0 ? "danger" : "success"}
        />
      </div>

      {/* Filters */}
      <form onSubmit={handleSearch} className="card grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-5 gap-3">
        <div className="relative lg:col-span-2">
          <Search className="size-4 absolute left-3 top-2.5 text-slate-400" />
          <input
            aria-label="Search complaints"
            placeholder="Search ticket number, title, route, stop…"
            value={q}
            onChange={(e) => setQ(e.target.value)}
            className="w-full pl-9 pr-3 py-2 rounded-md border text-[13px] focus-ring"
            style={{ borderColor: "var(--color-border-strong)" }}
          />
        </div>
        <select
          aria-label="Filter by status"
          value={statusFilter}
          onChange={(e) => handleFilterChange(setStatusFilter)(e.target.value)}
          className="px-3 py-2 rounded-md border text-[13px] bg-white focus-ring"
          style={{ borderColor: "var(--color-border-strong)" }}
        >
          <option value="">All Statuses</option>
          {["NEW", "UNDER_REVIEW", "ASSIGNED", "IN_PROGRESS", "RESOLVED", "CLOSED"].map((s) => (
            <option key={s} value={s}>
              {s}
            </option>
          ))}
        </select>
        <select
          aria-label="Filter by priority"
          value={priorityFilter}
          onChange={(e) => handleFilterChange(setPriorityFilter)(e.target.value)}
          className="px-3 py-2 rounded-md border text-[13px] bg-white focus-ring"
          style={{ borderColor: "var(--color-border-strong)" }}
        >
          <option value="">All Priorities</option>
          {["CRITICAL", "HIGH", "MEDIUM", "LOW"].map((p) => (
            <option key={p} value={p}>
              {p}
            </option>
          ))}
        </select>
        <div className="flex gap-2">
          <select
            aria-label="Filter by SLA state"
            value={slaBreached}
            onChange={(e) => handleFilterChange(setSlaBreached)(e.target.value)}
            className="flex-1 min-w-0 px-3 py-2 rounded-md border text-[13px] bg-white focus-ring"
            style={{ borderColor: "var(--color-border-strong)" }}
          >
            <option value="">Any SLA</option>
            <option value="true">SLA Breached</option>
            <option value="false">Within SLA</option>
          </select>
          <button
            type="submit"
            className="px-3.5 py-2 rounded-md text-[13px] font-semibold text-white focus-ring shrink-0"
            style={{ background: "var(--color-accent)" }}
          >
            Apply
          </button>
        </div>
      </form>

      {loading ? (
        <LoadingState label="Loading complaints…" rows={6} />
      ) : items.length === 0 ? (
        <EmptyState
          title="No complaints match current filters"
          description="Try clearing search criteria or register a new citizen complaint ticket."
        />
      ) : (
        <div className="card p-0 overflow-hidden">
          <div className="table-scroll">
            <table className="data-table">
              <thead>
                <tr>
                  <th scope="col">Ticket #</th>
                  <th scope="col">Title &amp; Category</th>
                  <th scope="col">Priority</th>
                  <th scope="col">Status</th>
                  <th scope="col">SLA</th>
                  <th scope="col">Assignee</th>
                  <th scope="col">Updated</th>
                </tr>
              </thead>
              <tbody>
                {items.map((c) => (
                  <tr
                    key={c.complaint_id}
                    className="cursor-pointer focus-ring"
                    tabIndex={0}
                    role="button"
                    aria-label={`Inspect complaint ${c.ticket_number || c.complaint_id}: ${c.title || ""}`}
                    onClick={() => openDetail(c.complaint_id)}
                    onKeyDown={(e) => {
                      if (e.key === "Enter" || e.key === " ") {
                        e.preventDefault();
                        openDetail(c.complaint_id);
                      }
                    }}
                  >
                    <td className="font-mono text-[12.5px] font-bold" style={{ color: "var(--color-accent)" }}>
                      {c.ticket_number}
                    </td>
                    <td>
                      <div className="font-semibold text-[13px]">{c.title}</div>
                      <div className="text-[11.5px]" style={{ color: "var(--color-text-muted)" }}>
                        {c.category} {c.route_number ? `· Route ${c.route_number}` : ""}
                      </div>
                    </td>
                    <td>
                      <StatusBadge value={c.priority} />
                    </td>
                    <td>
                      <StatusBadge value={c.status} />
                    </td>
                    <td>
                      <StatusBadge value={c.sla_breached ? "BREACHED" : "OK"} />
                    </td>
                    <td className="text-[12.5px]">
                      {c.assigned_to_name || c.assigned_to_username || "Unassigned"}
                    </td>
                    <td className="font-mono text-[11.5px]" style={{ color: "var(--color-text-muted)" }}>
                      {c.updated_at ? new Date(c.updated_at).toLocaleString() : "—"}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <PaginationFooter total={total} limit={limit} offset={offset} onChange={setOffset} />
        </div>
      )}

      {/* Create Complaint Modal */}
      <AccessibleModal
        open={showCreate}
        onClose={() => setShowCreate(false)}
        title="Register Citizen Complaint"
        busy={createBusy}
        hasUnsavedChanges={Boolean(newForm.title || newForm.description)}
        footer={
          <>
            <button
              type="button"
              disabled={createBusy}
              onClick={() => setShowCreate(false)}
              className="px-3.5 py-2 rounded-md text-[13px] font-semibold border bg-white focus-ring"
              style={{ borderColor: "var(--color-border-strong)" }}
            >
              Cancel
            </button>
            <button
              type="submit"
              form="create-complaint-form"
              disabled={createBusy}
              className="px-4 py-2 rounded-md text-[13px] font-semibold text-white focus-ring disabled:opacity-60"
              style={{ background: "var(--color-accent)" }}
            >
              {createBusy ? "Submitting…" : "Create Ticket"}
            </button>
          </>
        }
      >
        <form id="create-complaint-form" onSubmit={handleCreate} className="space-y-3.5">
          {createError && <ErrorBanner message={createError} />}
          <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
            <div>
              <label htmlFor="cc-category" className="block text-[12px] font-semibold mb-1">
                Category
              </label>
              <select
                id="cc-category"
                value={newForm.category}
                onChange={(e) => setNewForm((s) => ({ ...s, category: e.target.value }))}
                className="w-full px-3 py-2 rounded-md border text-[13px] bg-white focus-ring"
                style={{ borderColor: "var(--color-border-strong)" }}
              >
                {COMPLAINT_CATEGORIES.map((cat) => (
                  <option key={cat} value={cat}>
                    {cat}
                  </option>
                ))}
              </select>
            </div>
            <div>
              <label htmlFor="cc-priority" className="block text-[12px] font-semibold mb-1">
                Priority
              </label>
              <select
                id="cc-priority"
                value={newForm.priority}
                onChange={(e) => setNewForm((s) => ({ ...s, priority: e.target.value }))}
                className="w-full px-3 py-2 rounded-md border text-[13px] bg-white focus-ring"
                style={{ borderColor: "var(--color-border-strong)" }}
              >
                {["LOW", "MEDIUM", "HIGH", "CRITICAL"].map((p) => (
                  <option key={p} value={p}>
                    {p}
                  </option>
                ))}
              </select>
            </div>
          </div>
          <div>
            <label htmlFor="cc-title" className="block text-[12px] font-semibold mb-1">
              Title *
            </label>
            <input
              id="cc-title"
              required
              minLength={3}
              value={newForm.title}
              onChange={(e) => setNewForm((s) => ({ ...s, title: e.target.value }))}
              className="w-full px-3 py-2 rounded-md border text-[13px] focus-ring"
              style={{ borderColor: "var(--color-border-strong)" }}
            />
          </div>
          <div>
            <label htmlFor="cc-desc" className="block text-[12px] font-semibold mb-1">
              Description *
            </label>
            <textarea
              id="cc-desc"
              required
              rows={3}
              minLength={5}
              value={newForm.description}
              onChange={(e) => setNewForm((s) => ({ ...s, description: e.target.value }))}
              className="w-full px-3 py-2 rounded-md border text-[13px] focus-ring"
              style={{ borderColor: "var(--color-border-strong)" }}
            />
          </div>
          <div className="grid grid-cols-1 sm:grid-cols-3 gap-3">
            <div>
              <label htmlFor="cc-route" className="block text-[12px] font-semibold mb-1">
                Route #
              </label>
              <input
                id="cc-route"
                value={newForm.route_number}
                onChange={(e) => setNewForm((s) => ({ ...s, route_number: e.target.value }))}
                className="w-full px-3 py-2 rounded-md border text-[13px] focus-ring"
                style={{ borderColor: "var(--color-border-strong)" }}
              />
            </div>
            <div>
              <label htmlFor="cc-stop" className="block text-[12px] font-semibold mb-1">
                Stop Name
              </label>
              <input
                id="cc-stop"
                value={newForm.stop_name}
                onChange={(e) => setNewForm((s) => ({ ...s, stop_name: e.target.value }))}
                className="w-full px-3 py-2 rounded-md border text-[13px] focus-ring"
                style={{ borderColor: "var(--color-border-strong)" }}
              />
            </div>
            <div>
              <label htmlFor="cc-callid" className="block text-[12px] font-semibold mb-1">
                Linked Call ID
              </label>
              <input
                id="cc-callid"
                value={newForm.call_id}
                onChange={(e) => setNewForm((s) => ({ ...s, call_id: e.target.value }))}
                className="w-full px-3 py-2 rounded-md border text-[13px] focus-ring"
                style={{ borderColor: "var(--color-border-strong)" }}
              />
            </div>
          </div>
        </form>
      </AccessibleModal>

      {/* Complaint Detail & Workflow Modal */}
      <AccessibleModal
        open={Boolean(selected) || detailLoading}
        onClose={() => {
          if (!mutating) {
            setSelected(null);
            setDetailError("");
          }
        }}
        title={selected ? `Complaint ${selected.ticket_number}` : "Loading Complaint…"}
        subtitle={selected ? `${selected.category} · Priority ${selected.priority}` : undefined}
        maxWidth="780px"
        busy={mutating}
      >
        {detailLoading ? (
          <LoadingState label="Loading complaint detail…" rows={4} />
        ) : (
          selected && (
            <div className="space-y-4 text-[13px]">
              <ErrorBanner message={detailError} />
              <div className="flex flex-wrap items-center gap-2">
                <StatusBadge value={selected.status} />
                <StatusBadge value={selected.priority} />
                <StatusBadge value={selected.sla_breached ? "BREACHED" : "OK"} />
                {selected.route_number && (
                  <span className="text-[12px]" style={{ color: "var(--color-text-secondary)" }}>
                    Route {selected.route_number}
                  </span>
                )}
                {selected.stop_name && (
                  <span className="text-[12px]" style={{ color: "var(--color-text-secondary)" }}>
                    Stop: {selected.stop_name}
                  </span>
                )}
                {(selected.assigned_to_name || selected.assigned_to_username) && (
                  <span className="text-[12px]" style={{ color: "var(--color-text-secondary)" }}>
                    Assignee: {selected.assigned_to_name || selected.assigned_to_username}
                  </span>
                )}
                {selected.caller_masked && (
                  <span className="text-[12px] font-mono" style={{ color: "var(--color-text-secondary)" }}>
                    Caller: {selected.caller_masked}
                  </span>
                )}
              </div>

              <div className="p-3.5 rounded-lg border" style={{ borderColor: "var(--color-border)", background: "var(--color-surface-subtle)" }}>
                <div className="font-bold mb-1">{selected.title}</div>
                <p style={{ color: "var(--color-text-secondary)" }}>{selected.description}</p>
                {selected.resolution_notes && (
                  <div className="mt-2 pt-2 border-t text-[12px]" style={{ borderColor: "var(--color-border)" }}>
                    <span className="font-semibold">Resolution Notes: </span>
                    <span style={{ color: "var(--color-text-secondary)" }}>{selected.resolution_notes}</span>
                  </div>
                )}
              </div>

              {canWrite && (
                <div className="p-3.5 rounded-lg border space-y-3" style={{ borderColor: "var(--color-border)" }}>
                  <div className="font-bold text-[12.5px] uppercase tracking-wide" style={{ color: "var(--color-text-muted)" }}>
                    Workflow Actions
                  </div>
                  <div className="flex flex-wrap items-center gap-2">
                    <select
                      aria-label="Assign complaint officer"
                      value={assignUid}
                      onChange={(e) => setAssignUid(e.target.value)}
                      className="flex-1 min-w-[200px] px-3 py-1.5 rounded-md border text-[13px] bg-white focus-ring"
                      style={{ borderColor: "var(--color-border-strong)" }}
                    >
                      <option value="">-- Select Assignee --</option>
                      {currentUser && (
                        <option value={currentUser.user_id}>
                          Assign to me ({currentUser.full_name || currentUser.username})
                        </option>
                      )}
                      {users
                        .filter((u) => u.user_id !== currentUser?.user_id && u.is_active)
                        .map((u) => (
                          <option key={u.user_id} value={u.user_id}>
                            {u.full_name} ({u.role})
                          </option>
                        ))}
                    </select>
                    <button
                      type="button"
                      disabled={mutating || !assignUid}
                      onClick={handleAssign}
                      className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-md border text-[12.5px] font-semibold bg-white focus-ring disabled:opacity-50"
                      style={{ borderColor: "var(--color-border-strong)" }}
                    >
                      <UserPlus className="size-3.5" />
                      Assign
                    </button>
                  </div>

                  <div className="grid grid-cols-1 sm:grid-cols-2 gap-2.5">
                    <div>
                      <label htmlFor="cmp-transition-notes" className="block text-[11.5px] font-semibold mb-1">
                        Transition Note
                      </label>
                      <input
                        id="cmp-transition-notes"
                        placeholder="Transition note (optional)"
                        value={transitionNotes}
                        onChange={(e) => setTransitionNotes(e.target.value)}
                        className="w-full px-3 py-1.5 rounded-md border text-[13px] focus-ring"
                        style={{ borderColor: "var(--color-border-strong)" }}
                      />
                    </div>
                    <div>
                      <label htmlFor="cmp-resolution-notes" className="block text-[11.5px] font-semibold mb-1">
                        Resolution Notes
                      </label>
                      <input
                        id="cmp-resolution-notes"
                        placeholder="Resolution notes (for RESOLVED / CLOSED)"
                        value={resolutionNotes}
                        onChange={(e) => setResolutionNotes(e.target.value)}
                        className="w-full px-3 py-1.5 rounded-md border text-[13px] focus-ring"
                        style={{ borderColor: "var(--color-border-strong)" }}
                      />
                    </div>
                  </div>

                  {nextStage && (
                    <div className="flex flex-wrap gap-2">
                      <button
                        type="button"
                        disabled={mutating}
                        onClick={() => {
                          if (nextStage === "CLOSED") {
                            setConfirmCloseOpen(true);
                          } else {
                            executeTransition(nextStage);
                          }
                        }}
                        className="px-3.5 py-1.5 rounded-md text-[12.5px] font-semibold text-white focus-ring disabled:opacity-60"
                        style={{ background: nextStage === "CLOSED" ? "var(--color-danger)" : "var(--color-accent)" }}
                      >
                        Advance Stage → {nextStage}
                      </button>
                    </div>
                  )}

                  <form onSubmit={handleAddComment} className="flex gap-2 pt-2 border-t" style={{ borderColor: "var(--color-border)" }}>
                    <label htmlFor="cmp-internal-comment" className="sr-only">
                      Internal audit comment
                    </label>
                    <input
                      id="cmp-internal-comment"
                      aria-label="Internal audit comment"
                      placeholder="Add internal audit comment…"
                      value={commentText}
                      onChange={(e) => setCommentText(e.target.value)}
                      className="flex-1 min-w-0 px-3 py-1.5 rounded-md border text-[13px] focus-ring"
                      style={{ borderColor: "var(--color-border-strong)" }}
                    />
                    <button
                      type="submit"
                      disabled={mutating || !commentText.trim()}
                      className="px-3.5 py-1.5 rounded-md border text-[12.5px] font-semibold bg-white focus-ring disabled:opacity-50"
                      style={{ borderColor: "var(--color-border-strong)" }}
                    >
                      Post Note
                    </button>
                  </form>
                </div>
              )}

              <div>
                <h4 className="font-bold text-[12.5px] uppercase tracking-wide mb-2" style={{ color: "var(--color-text-muted)" }}>
                  Lifecycle History ({selected.history?.length || 0})
                </h4>
                {(selected.history || []).length === 0 ? (
                  <div className="text-[12px] py-2" style={{ color: "var(--color-text-muted)" }}>
                    No lifecycle history recorded yet.
                  </div>
                ) : (
                  <div className="space-y-2 max-h-56 overflow-y-auto">
                    {(selected.history || []).map((h) => (
                      <div
                        key={h.history_id}
                        className="p-2.5 rounded border text-[12px]"
                        style={{ borderColor: "var(--color-border)" }}
                      >
                        <div className="flex items-center justify-between gap-2 font-semibold">
                          <span>
                            {h.action} {h.from_status ? `(${h.from_status} → ${h.to_status})` : `→ ${h.to_status}`}
                          </span>
                          <span className="font-mono text-[11px]" style={{ color: "var(--color-text-muted)" }}>
                            {h.created_at ? new Date(h.created_at).toLocaleString() : ""}
                          </span>
                        </div>
                        {h.notes && <div className="mt-1">{h.notes}</div>}
                        {h.actor_username && (
                          <div className="text-[11px] mt-0.5" style={{ color: "var(--color-text-muted)" }}>
                            Actor: {h.actor_username}
                          </div>
                        )}
                      </div>
                    ))}
                  </div>
                )}
              </div>
            </div>
          )
        )}
      </AccessibleModal>

      <ConfirmDialog
        open={confirmCloseOpen}
        title="Close Complaint Ticket"
        message={`Close ticket ${selected?.ticket_number}? Closing finalizes the citizen complaint lifecycle.`}
        confirmLabel="Close Ticket"
        danger
        busy={mutating}
        onConfirm={() => executeTransition("CLOSED")}
        onCancel={() => setConfirmCloseOpen(false)}
      />
    </div>
  );
}
export default ComplaintsPage;
