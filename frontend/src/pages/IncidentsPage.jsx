import React, { useCallback, useEffect, useRef, useState } from "react";
import { AlertTriangle, CheckCircle2, Plus, Search, ShieldAlert } from "lucide-react";
import { adminApi, isAbortError } from "../api/client";
import { useAuth } from "../auth/rbac";
import { useLatestRequest } from "../hooks/useLatestRequest";
import {
  buildIncidentUpdatePayload,
  getNextIncidentStage,
  mergeCaseListItem,
  unwrapIncidentResponse,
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

const INCIDENT_SEVERITIES = ["SEV-1", "SEV-2", "SEV-3", "SEV-4"];
const INCIDENT_SUBSYSTEMS = [
  "telephony",
  "stt",
  "tts",
  "llm",
  "redis",
  "database",
  "knowledge",
  "admin_console",
];
export function IncidentsPage() {
  const { user: currentUser, hasPermission } = useAuth();
  const canRead = hasPermission("incidents:read");
  const canWrite = hasPermission("incidents:write");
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
  const [severityFilter, setSeverityFilter] = useState("");
  const [reloadTick, setReloadTick] = useState(0);

  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [users, setUsers] = useState([]);

  const [showCreate, setShowCreate] = useState(false);
  const [createBusy, setCreateBusy] = useState(false);
  const [createError, setCreateError] = useState("");
  const [newForm, setNewForm] = useState({
    title: "",
    description: "",
    severity: "SEV-2",
    subsystem: "stt",
  });

  const [selected, setSelected] = useState(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [detailError, setDetailError] = useState("");
  const [editSeverity, setEditSeverity] = useState("SEV-2");
  const [editAssigneeId, setEditAssigneeId] = useState("");
  const [resSummary, setResSummary] = useState("");
  const [noteInput, setNoteInput] = useState("");
  const [mutating, setMutating] = useState(false);
  const [confirmCloseOpen, setConfirmCloseOpen] = useState(false);
  const mutatingRef = useRef(false);
  const createBusyRef = useRef(false);

  const syncSelected = useCallback((inc) => {
    setSelected(inc);
    setEditSeverity(inc.severity || "SEV-2");
    setEditAssigneeId(inc.assigned_to_user_id || "");
    setResSummary(inc.resolution_summary || "");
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
      .listIncidents(
        {
          q: appliedQ || undefined,
          status: statusFilter || undefined,
          severity: severityFilter || undefined,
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
        setError(err instanceof Error ? err.message : "Failed to load incidents");
      })
      .finally(() => {
        if (isLatest(seq)) setLoading(false);
      });
  }, [canRead, offset, appliedQ, statusFilter, severityFilter, reloadTick, next, isLatest]);

  useEffect(() => {
    if (!canWrite || !canReadUsers) return;
    const ctrl = new AbortController();
    adminApi
      .listUsers({}, ctrl.signal)
      .then((res) => {
        setUsers(Array.isArray(res?.items) ? res.items : []);
      })
      .catch(() => {
        // SYSTEM_OPERATOR does not hold users:read; self-assign still works gracefully
      });
    return () => ctrl.abort();
  }, [canWrite, canReadUsers]);

  const openDetail = async (id) => {
    const { seq, signal } = detailReq.next();
    setDetailLoading(true);
    setError("");
    setDetailError("");
    try {
      const raw = await adminApi.getIncidentDetail(id, signal);
      if (!detailReq.isLatest(seq)) return;
      const detail = unwrapIncidentResponse(raw);
      syncSelected(detail);
      setNoteInput("");
    } catch (err) {
      if (isAbortError(err) || !detailReq.isLatest(seq)) return;
      setSelected(null);
      setError(err instanceof Error ? err.message : "Failed to load incident details");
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

  const handleCreate = async (e) => {
    e.preventDefault();
    if (createBusyRef.current) return;
    setCreateError("");
    if (newForm.title.trim().length < 3 || newForm.description.trim().length < 5) {
      setCreateError("Please enter incident title and impact description.");
      return;
    }
    createBusyRef.current = true;
    setCreateBusy(true);
    try {
      const rawCreated = await adminApi.createIncident({
        title: newForm.title.trim(),
        description: newForm.description.trim(),
        severity: newForm.severity,
        subsystem: newForm.subsystem,
      });
      const created = unwrapIncidentResponse(rawCreated);
      setShowCreate(false);
      setNewForm({ title: "", description: "", severity: "SEV-2", subsystem: "stt" });
      setNotice(`Declared incident ${created.incident_number || "successfully"}.`);
      triggerRefresh(true);
    } catch (err) {
      setCreateError(err instanceof Error ? err.message : "Failed to declare incident");
    } finally {
      createBusyRef.current = false;
      setCreateBusy(false);
    }
  };

  const saveTriage = async () => {
    if (!selected || mutatingRef.current) return;
    mutatingRef.current = true;
    setMutating(true);
    setError("");
    setDetailError("");
    try {
      const rawUpdated = await adminApi.updateIncident(
        selected.incident_id,
        buildIncidentUpdatePayload({
          severity: editSeverity,
          assignedToUserId: editAssigneeId,
          resolutionSummary: resSummary,
        })
      );
      const updated = unwrapIncidentResponse(rawUpdated);
      syncSelected(updated);
      setItems((prev) => mergeCaseListItem(prev, updated, "incident_id"));
      setNotice(`Saved triage settings for ${updated.incident_number}.`);
      triggerRefresh(false);
    } catch (err) {
      setDetailError(err instanceof Error ? err.message : "Failed to update incident");
    } finally {
      mutatingRef.current = false;
      setMutating(false);
    }
  };

  const advanceStage = async (toStatus) => {
    if (!selected || mutatingRef.current) return;
    mutatingRef.current = true;
    setMutating(true);
    setError("");
    setDetailError("");
    try {
      const rawUpdated = await adminApi.updateIncident(
        selected.incident_id,
        buildIncidentUpdatePayload({
          status: toStatus,
          severity: editSeverity,
          assignedToUserId: editAssigneeId,
          resolutionSummary: resSummary,
          note: noteInput.trim() || `Transitioned incident to ${toStatus}`,
        })
      );
      const updated = unwrapIncidentResponse(rawUpdated);
      syncSelected(updated);
      setItems((prev) => mergeCaseListItem(prev, updated, "incident_id"));
      setNoteInput("");
      setConfirmCloseOpen(false);
      setNotice(`Incident ${updated.incident_number} is now ${updated.status || toStatus}.`);
      triggerRefresh(false);
    } catch (err) {
      setDetailError(err instanceof Error ? err.message : "Failed to advance incident status");
      setConfirmCloseOpen(false);
    } finally {
      mutatingRef.current = false;
      setMutating(false);
    }
  };

  const handleAddUpdate = async (e) => {
    e.preventDefault();
    if (!selected || !noteInput.trim() || mutatingRef.current) return;
    mutatingRef.current = true;
    setMutating(true);
    setError("");
    setDetailError("");
    try {
      const rawUpdated = await adminApi.addIncidentUpdate(selected.incident_id, noteInput.trim());
      const updated = unwrapIncidentResponse(rawUpdated);
      syncSelected(updated);
      setItems((prev) => mergeCaseListItem(prev, updated, "incident_id"));
      setNoteInput("");
      setNotice(`Logged timeline update on ${updated.incident_number}.`);
    } catch (err) {
      setDetailError(err instanceof Error ? err.message : "Failed to add timeline note");
    } finally {
      mutatingRef.current = false;
      setMutating(false);
    }
  };

  if (!canRead) {
    return (
      <div className="p-4 sm:p-6">
        <ErrorBanner message="Access Denied: Your role does not include incidents:read permission." />
      </div>
    );
  }

  const sev1Count = items.filter((i) => i.severity === "SEV-1" && i.status !== "CLOSED").length;
  const openCount = items.filter((i) => i.status !== "CLOSED" && i.status !== "RESOLVED").length;
  const nextStage = selected ? getNextIncidentStage(selected.status) : null;

  return (
    <div className="p-4 sm:p-6 space-y-5 max-w-[1440px] mx-auto">
      <PageHeader
        title="Operational Incidents & Severity Triage"
        subtitle="Five-stage incident management backed by /api/admin/incidents."
        actions={
          canWrite && (
            <button
              type="button"
              onClick={() => {
                setCreateError("");
                setShowCreate(true);
              }}
              className="inline-flex items-center gap-1.5 px-4 py-2 rounded-lg text-[13px] font-semibold text-white focus-ring btn-press"
              style={{ background: "var(--color-danger)" }}
            >
              <Plus className="size-4" />
              Declare Incident
            </button>
          )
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
        <KpiCard label="Total Matching Incidents" value={total} icon={ShieldAlert} tone="accent" />
        <KpiCard label="Active / Unresolved (Page)" value={openCount} icon={AlertTriangle} tone="warning" />
        <KpiCard
          label="Open SEV-1 (Page)"
          value={sev1Count}
          icon={CheckCircle2}
          tone={sev1Count > 0 ? "danger" : "success"}
        />
      </div>

      <form onSubmit={handleSearch} className="card grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-3">
        <div className="relative">
          <Search className="size-4 absolute left-3 top-2.5 text-slate-400" />
          <input
            aria-label="Search incidents"
            placeholder="Search incident # or title…"
            value={q}
            onChange={(e) => setQ(e.target.value)}
            className="w-full pl-9 pr-3 py-2 rounded-md border text-[13px] focus-ring"
            style={{ borderColor: "var(--color-border-strong)" }}
          />
        </div>
        <select
          aria-label="Filter by incident status"
          value={statusFilter}
          onChange={(e) => handleFilterChange(setStatusFilter)(e.target.value)}
          className="px-3 py-2 rounded-md border text-[13px] bg-white focus-ring"
          style={{ borderColor: "var(--color-border-strong)" }}
        >
          <option value="">All Statuses</option>
          {["OPEN", "INVESTIGATING", "MITIGATED", "RESOLVED", "CLOSED"].map((s) => (
            <option key={s} value={s}>
              {s}
            </option>
          ))}
        </select>
        <select
          aria-label="Filter by severity"
          value={severityFilter}
          onChange={(e) => handleFilterChange(setSeverityFilter)(e.target.value)}
          className="px-3 py-2 rounded-md border text-[13px] bg-white focus-ring"
          style={{ borderColor: "var(--color-border-strong)" }}
        >
          <option value="">All Severities</option>
          {INCIDENT_SEVERITIES.map((sev) => (
            <option key={sev} value={sev}>
              {sev}
            </option>
          ))}
        </select>
        <button
          type="submit"
          className="px-4 py-2 rounded-md text-[13px] font-semibold text-white focus-ring"
          style={{ background: "var(--color-accent)" }}
        >
          Apply Filters
        </button>
      </form>

      {loading ? (
        <LoadingState label="Loading incidents…" rows={5} />
      ) : items.length === 0 ? (
        <EmptyState
          title="No incidents found"
          description="No operational incidents match the current filter criteria."
        />
      ) : (
        <div className="card p-0 overflow-hidden">
          <div className="table-scroll">
            <table className="data-table">
              <thead>
                <tr>
                  <th scope="col">Incident #</th>
                  <th scope="col">Title</th>
                  <th scope="col">Subsystem</th>
                  <th scope="col">Severity</th>
                  <th scope="col">Status</th>
                  <th scope="col">Assignee</th>
                  <th scope="col">Started At</th>
                </tr>
              </thead>
              <tbody>
                {items.map((inc) => (
                  <tr
                    key={inc.incident_id}
                    className="cursor-pointer focus-ring"
                    tabIndex={0}
                    role="button"
                    aria-label={`Manage incident ${inc.incident_number || inc.incident_id}: ${inc.title || ""}`}
                    onClick={() => openDetail(inc.incident_id)}
                    onKeyDown={(e) => {
                      if (e.key === "Enter" || e.key === " ") {
                        e.preventDefault();
                        openDetail(inc.incident_id);
                      }
                    }}
                  >
                    <td className="font-mono text-[12.5px] font-bold" style={{ color: "var(--color-accent)" }}>
                      {inc.incident_number}
                    </td>
                    <td className="font-semibold">{inc.title}</td>
                    <td className="font-mono text-[12px]">{inc.subsystem}</td>
                    <td>
                      <StatusBadge value={inc.severity} />
                    </td>
                    <td>
                      <StatusBadge value={inc.status} />
                    </td>
                    <td className="text-[12.5px]">
                      {inc.assigned_to_name || inc.assigned_to_username || "Unassigned"}
                    </td>
                    <td className="font-mono text-[11.5px]" style={{ color: "var(--color-text-muted)" }}>
                      {inc.started_at ? new Date(inc.started_at).toLocaleString() : "—"}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <PaginationFooter total={total} limit={limit} offset={offset} onChange={setOffset} />
        </div>
      )}

      {/* Declare Incident Modal */}
      <AccessibleModal
        open={showCreate}
        onClose={() => setShowCreate(false)}
        title="Declare Operational Incident"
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
              form="create-incident-form"
              disabled={createBusy}
              className="px-4 py-2 rounded-md text-[13px] font-semibold text-white focus-ring disabled:opacity-60"
              style={{ background: "var(--color-danger)" }}
            >
              {createBusy ? "Declaring…" : "Declare Incident"}
            </button>
          </>
        }
      >
        <form id="create-incident-form" onSubmit={handleCreate} className="space-y-3.5">
          {createError && <ErrorBanner message={createError} />}
          <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
            <div>
              <label htmlFor="inc-sev" className="block text-[12px] font-semibold mb-1">
                Severity
              </label>
              <select
                id="inc-sev"
                value={newForm.severity}
                onChange={(e) => setNewForm((s) => ({ ...s, severity: e.target.value }))}
                className="w-full px-3 py-2 rounded-md border text-[13px] bg-white focus-ring"
                style={{ borderColor: "var(--color-border-strong)" }}
              >
                {INCIDENT_SEVERITIES.map((s) => (
                  <option key={s} value={s}>
                    {s}
                  </option>
                ))}
              </select>
            </div>
            <div>
              <label htmlFor="inc-sub" className="block text-[12px] font-semibold mb-1">
                Subsystem
              </label>
              <select
                id="inc-sub"
                value={newForm.subsystem}
                onChange={(e) => setNewForm((s) => ({ ...s, subsystem: e.target.value }))}
                className="w-full px-3 py-2 rounded-md border text-[13px] bg-white focus-ring"
                style={{ borderColor: "var(--color-border-strong)" }}
              >
                {INCIDENT_SUBSYSTEMS.map((sub) => (
                  <option key={sub} value={sub}>
                    {sub}
                  </option>
                ))}
              </select>
            </div>
          </div>
          <div>
            <label htmlFor="inc-title" className="block text-[12px] font-semibold mb-1">
              Incident Title *
            </label>
            <input
              id="inc-title"
              required
              minLength={3}
              value={newForm.title}
              onChange={(e) => setNewForm((s) => ({ ...s, title: e.target.value }))}
              className="w-full px-3 py-2 rounded-md border text-[13px] focus-ring"
              style={{ borderColor: "var(--color-border-strong)" }}
            />
          </div>
          <div>
            <label htmlFor="inc-desc" className="block text-[12px] font-semibold mb-1">
              Description *
            </label>
            <textarea
              id="inc-desc"
              required
              rows={3}
              minLength={5}
              value={newForm.description}
              onChange={(e) => setNewForm((s) => ({ ...s, description: e.target.value }))}
              className="w-full px-3 py-2 rounded-md border text-[13px] focus-ring"
              style={{ borderColor: "var(--color-border-strong)" }}
            />
          </div>
        </form>
      </AccessibleModal>

      {/* Incident Detail Modal */}
      <AccessibleModal
        open={Boolean(selected) || detailLoading}
        onClose={() => {
          if (!mutating) {
            setSelected(null);
            setDetailError("");
          }
        }}
        title={selected ? `Incident ${selected.incident_number}` : "Loading Incident…"}
        subtitle={selected ? `Subsystem: ${selected.subsystem}` : undefined}
        maxWidth="760px"
        busy={mutating}
      >
        {detailLoading ? (
          <LoadingState label="Loading incident detail…" rows={4} />
        ) : (
          selected && (
            <div className="space-y-4 text-[13px]">
              <ErrorBanner message={detailError} />
              <div className="flex flex-wrap items-center gap-2">
                <StatusBadge value={selected.severity} />
                <StatusBadge value={selected.status} />
                <span className="font-mono text-[12px] px-2 py-0.5 rounded bg-slate-100">
                  {selected.subsystem}
                </span>
                {(selected.assigned_to_name || selected.assigned_to_username) && (
                  <span className="text-[12px]" style={{ color: "var(--color-text-secondary)" }}>
                    Assignee: {selected.assigned_to_name || selected.assigned_to_username}
                  </span>
                )}
              </div>

              <div className="p-3.5 rounded-lg border" style={{ borderColor: "var(--color-border)", background: "var(--color-surface-subtle)" }}>
                <div className="font-bold mb-1">{selected.title}</div>
                <p style={{ color: "var(--color-text-secondary)" }}>{selected.description}</p>
                {selected.resolution_summary && (
                  <div className="mt-2 pt-2 border-t text-[12px]" style={{ borderColor: "var(--color-border)" }}>
                    <span className="font-semibold">Resolution Summary: </span>
                    <span style={{ color: "var(--color-text-secondary)" }}>{selected.resolution_summary}</span>
                  </div>
                )}
              </div>

              {canWrite && (
                <div className="p-3.5 rounded-lg border space-y-3" style={{ borderColor: "var(--color-border)" }}>
                  <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                    <div>
                      <label htmlFor="triage-sev" className="block text-[12px] font-semibold mb-1">
                        Severity
                      </label>
                      <select
                        id="triage-sev"
                        value={editSeverity}
                        onChange={(e) => setEditSeverity(e.target.value)}
                        className="w-full px-3 py-1.5 rounded-md border text-[13px] bg-white focus-ring"
                        style={{ borderColor: "var(--color-border-strong)" }}
                      >
                        {INCIDENT_SEVERITIES.map((sev) => (
                          <option key={sev} value={sev}>
                            {sev}
                          </option>
                        ))}
                      </select>
                    </div>
                    <div>
                      <label htmlFor="triage-assignee" className="block text-[12px] font-semibold mb-1">
                        Assignee
                      </label>
                      <select
                        id="triage-assignee"
                        value={editAssigneeId}
                        onChange={(e) => setEditAssigneeId(e.target.value)}
                        className="w-full px-3 py-1.5 rounded-md border text-[13px] bg-white focus-ring"
                        style={{ borderColor: "var(--color-border-strong)" }}
                      >
                        <option value="">Unassigned</option>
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
                    </div>
                  </div>

                  <div>
                    <label htmlFor="triage-res" className="block text-[12px] font-semibold mb-1">
                      Resolution Summary
                    </label>
                    <input
                      id="triage-res"
                      value={resSummary}
                      onChange={(e) => setResSummary(e.target.value)}
                      placeholder="Root cause / mitigation summary…"
                      className="w-full px-3 py-1.5 rounded-md border text-[13px] focus-ring"
                      style={{ borderColor: "var(--color-border-strong)" }}
                    />
                  </div>

                  <div className="flex flex-wrap gap-2">
                    <button
                      type="button"
                      disabled={mutating}
                      onClick={saveTriage}
                      className="px-3.5 py-1.5 rounded-md border text-[12.5px] font-semibold bg-white focus-ring disabled:opacity-50"
                      style={{ borderColor: "var(--color-border-strong)" }}
                    >
                      Save Triage
                    </button>
                    {nextStage && (
                      <button
                        type="button"
                        disabled={mutating}
                        onClick={() => {
                          if (nextStage === "CLOSED") {
                            setConfirmCloseOpen(true);
                          } else {
                            advanceStage(nextStage);
                          }
                        }}
                        className="px-3.5 py-1.5 rounded-md text-[12.5px] font-semibold text-white focus-ring disabled:opacity-60"
                        style={{ background: nextStage === "CLOSED" ? "var(--color-danger)" : "var(--color-accent)" }}
                      >
                        Advance → {nextStage}
                      </button>
                    )}
                  </div>

                  <form onSubmit={handleAddUpdate} className="flex gap-2 pt-2 border-t" style={{ borderColor: "var(--color-border)" }}>
                    <label htmlFor="inc-timeline-note" className="sr-only">
                      Timeline update note
                    </label>
                    <input
                      id="inc-timeline-note"
                      aria-label="Timeline update note"
                      placeholder="Add timeline update note…"
                      value={noteInput}
                      onChange={(e) => setNoteInput(e.target.value)}
                      className="flex-1 min-w-0 px-3 py-1.5 rounded-md border text-[13px] focus-ring"
                      style={{ borderColor: "var(--color-border-strong)" }}
                    />
                    <button
                      type="submit"
                      disabled={mutating || !noteInput.trim()}
                      className="px-3.5 py-1.5 rounded-md border text-[12.5px] font-semibold bg-white focus-ring disabled:opacity-50"
                      style={{ borderColor: "var(--color-border-strong)" }}
                    >
                      Post Update
                    </button>
                  </form>
                </div>
              )}

              <div>
                <h4 className="font-bold text-[12.5px] uppercase tracking-wide mb-2" style={{ color: "var(--color-text-muted)" }}>
                  Timeline Updates ({selected.updates?.length || 0})
                </h4>
                {(selected.updates || []).length === 0 ? (
                  <div className="text-[12px] py-2" style={{ color: "var(--color-text-muted)" }}>
                    No timeline updates recorded yet.
                  </div>
                ) : (
                  <div className="space-y-2 max-h-56 overflow-y-auto">
                    {(selected.updates || []).map((u) => (
                      <div key={u.update_id} className="p-2.5 rounded border text-[12px]" style={{ borderColor: "var(--color-border)" }}>
                        <div className="flex items-center justify-between gap-2 font-semibold">
                          <span>{u.from_status ? `${u.from_status} → ${u.to_status}` : u.to_status}</span>
                          <span className="font-mono text-[11px]" style={{ color: "var(--color-text-muted)" }}>
                            {u.created_at ? new Date(u.created_at).toLocaleString() : ""}
                          </span>
                        </div>
                        <div className="mt-1">{u.note}</div>
                        {u.actor_username && (
                          <div className="text-[11px] mt-0.5" style={{ color: "var(--color-text-muted)" }}>
                            Actor: {u.actor_username}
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
        title="Close Operational Incident"
        message={`Close incident ${selected?.incident_number}? Only close once verification and mitigation are complete.`}
        confirmLabel="Close Incident"
        danger
        busy={mutating}
        onConfirm={() => advanceStage("CLOSED")}
        onCancel={() => setConfirmCloseOpen(false)}
      />
    </div>
  );
}
export default IncidentsPage;
