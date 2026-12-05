import React, { useCallback, useEffect, useState } from "react";
import { Bot, CheckCircle2, RefreshCw, RotateCw, Search } from "lucide-react";
import { adminApi, isAbortError } from "../api/client";
import { useAuth } from "../auth/rbac";
import { useLatestRequest } from "../hooks/useLatestRequest";
import { countQueryIntelligenceStatuses } from "../utils/statusHelpers";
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

export function QueryIntelligencePage() {
  const { hasPermission } = useAuth();
  const canRead = hasPermission("query_intelligence:read");
  const canWrite = hasPermission("query_intelligence:write");
  const canReloadCache = canWrite;
  const { next, isLatest } = useLatestRequest();

  const [items, setItems] = useState([]);
  const [total, setTotal] = useState(0);
  const [offset, setOffset] = useState(0);
  const limit = 25;

  const [q, setQ] = useState("");
  const [appliedQ, setAppliedQ] = useState("");
  const [statusFilter, setStatusFilter] = useState("");
  const [reloadTick, setReloadTick] = useState(0);

  const [loading, setLoading] = useState(true);
  const [syncing, setSyncing] = useState(false);
  const [reloadingCache, setReloadingCache] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  const [reviewing, setReviewing] = useState(null);
  const [correctedIntent, setCorrectedIntent] = useState("");
  const [reviewNotes, setReviewNotes] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [confirmRejectOpen, setConfirmRejectOpen] = useState(false);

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
      .listQueryIntelligence(
        {
          q: appliedQ || undefined,
          status: statusFilter || undefined,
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
        setError(err instanceof Error ? err.message : "Failed to load query intelligence queue");
      })
      .finally(() => {
        if (isLatest(seq)) setLoading(false);
      });
  }, [canRead, offset, appliedQ, statusFilter, reloadTick, next, isLatest]);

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

  const handleSync = async () => {
    setSyncing(true);
    setError("");
    try {
      const res = await adminApi.syncQueryIntelligence();
      setNotice(`Synced ${res?.added ?? 0} new review item(s) from ${res?.scanned ?? 0} records.`);
      triggerRefresh(true);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to sync unrecognized queries");
    } finally {
      setSyncing(false);
    }
  };

  const handleReloadCache = async () => {
    setReloadingCache(true);
    setError("");
    try {
      await adminApi.reloadQueryIntelligence();
      setNotice("Reloaded runtime intent & correction matcher cache.");
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to reload matcher cache");
    } finally {
      setReloadingCache(false);
    }
  };

  const openReview = (item) => {
    setReviewing(item);
    setCorrectedIntent(item.suggested_intent || item.detected_intent || "");
    setReviewNotes(item.review_notes || "");
  };

  const submitReview = async (action) => {
    if (!reviewing) return;
    setSubmitting(true);
    setError("");
    try {
      await adminApi.reviewQueryIntelligence(reviewing.item_id, {
        action,
        corrected_intent: action === "APPROVE" ? correctedIntent.trim() || undefined : undefined,
        notes: reviewNotes.trim() || undefined,
      });
      setNotice(`Item ${action === "APPROVE" ? "approved & promoted" : "rejected"}.`);
      setConfirmRejectOpen(false);
      setReviewing(null);
      triggerRefresh(false);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to submit query review");
      setConfirmRejectOpen(false);
    } finally {
      setSubmitting(false);
    }
  };

  if (!canRead) {
    return (
      <div className="p-4 sm:p-6">
        <ErrorBanner message="Access Denied: Your role does not include query_intelligence:read permission." />
      </div>
    );
  }

  const { pendingCount, approvedCount } = countQueryIntelligenceStatuses(items);

  return (
    <div className="p-4 sm:p-6 space-y-5 max-w-[1440px] mx-auto">
      <PageHeader
        title="Query Intelligence & Intent Review"
        subtitle="Review low-confidence and unrecognized citizen utterances backed by /api/admin/query-intelligence."
        actions={
          <div className="flex flex-wrap gap-2">
            {canWrite && (
              <button
                type="button"
                disabled={syncing}
                onClick={handleSync}
                className="inline-flex items-center gap-1.5 px-3.5 py-2 rounded-lg text-[12.5px] font-semibold border bg-white focus-ring disabled:opacity-60"
                style={{ borderColor: "var(--color-border-strong)" }}
              >
                <RefreshCw className={`size-3.5 ${syncing ? "animate-spin" : ""}`} />
                {syncing ? "Syncing…" : "Sync Records"}
              </button>
            )}
            {canReloadCache && (
              <button
                type="button"
                disabled={reloadingCache}
                onClick={handleReloadCache}
                className="inline-flex items-center gap-1.5 px-3.5 py-2 rounded-lg text-[12.5px] font-semibold text-white focus-ring disabled:opacity-60"
                style={{ background: "var(--color-accent)" }}
              >
                <RotateCw className={`size-3.5 ${reloadingCache ? "animate-spin" : ""}`} />
                {reloadingCache ? "Reloading…" : "Reload Matcher Cache"}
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
        <KpiCard label="Total Queue Items" value={total} icon={Bot} tone="accent" />
        <KpiCard label="Pending Review (Page)" value={pendingCount} icon={RefreshCw} tone="warning" />
        <KpiCard label="Approved / Promoted (Page)" value={approvedCount} icon={CheckCircle2} tone="success" />
      </div>

      <form onSubmit={handleSearch} className="card grid grid-cols-1 sm:grid-cols-3 gap-3">
        <div className="relative sm:col-span-2">
          <Search className="size-4 absolute left-3 top-2.5 text-slate-400" />
          <input
            aria-label="Search utterances"
            placeholder="Search citizen utterance or intent…"
            value={q}
            onChange={(e) => setQ(e.target.value)}
            className="w-full pl-9 pr-3 py-2 rounded-md border text-[13px] focus-ring"
            style={{ borderColor: "var(--color-border-strong)" }}
          />
        </div>
        <div className="flex gap-2">
          <select
            aria-label="Filter review status"
            value={statusFilter}
            onChange={(e) => {
              setStatusFilter(e.target.value);
              if (offset !== 0) setOffset(0);
            }}
            className="flex-1 min-w-0 px-3 py-2 rounded-md border text-[13px] bg-white focus-ring"
            style={{ borderColor: "var(--color-border-strong)" }}
          >
            <option value="">All Statuses</option>
            {["PENDING_APPROVAL", "APPROVED", "PROMOTED", "REJECTED"].map((s) => (
              <option key={s} value={s}>
                {s}
              </option>
            ))}
          </select>
          <button
            type="submit"
            className="px-4 py-2 rounded-md text-[13px] font-semibold text-white focus-ring"
            style={{ background: "var(--color-accent)" }}
          >
            Apply
          </button>
        </div>
      </form>

      {loading ? (
        <LoadingState label="Loading query intelligence items…" rows={5} />
      ) : items.length === 0 ? (
        <EmptyState
          title="No query intelligence items found"
          description="No review items matched the current filter."
        />
      ) : (
        <div className="card p-0 overflow-hidden">
          <div className="table-scroll">
            <table className="data-table">
              <thead>
                <tr>
                  <th scope="col">Utterance</th>
                  <th scope="col">Category</th>
                  <th scope="col">Detected / Suggested</th>
                  <th scope="col">Lang</th>
                  <th scope="col">Status</th>
                  {canWrite && <th scope="col">Action</th>}
                </tr>
              </thead>
              <tbody>
                {items.map((item) => (
                  <tr key={item.item_id}>
                    <td className="max-w-md">
                      <div className="font-medium break-words">{item.utterance}</div>
                      {item.review_notes && (
                        <div className="text-[11.5px] mt-0.5" style={{ color: "var(--color-text-muted)" }}>
                          Note: {item.review_notes}
                        </div>
                      )}
                    </td>
                    <td className="font-mono text-[12px]">{item.category}</td>
                    <td className="font-mono text-[12px]">
                      {item.detected_intent || "unknown"} → {item.suggested_intent || "—"}
                    </td>
                    <td className="uppercase text-[12px]">{item.language || "—"}</td>
                    <td>
                      <StatusBadge value={item.status} />
                    </td>
                    {canWrite && (
                      <td>
                        <button
                          type="button"
                          onClick={() => openReview(item)}
                          className="px-2.5 py-1 rounded border text-[12px] font-semibold bg-white focus-ring"
                          style={{ borderColor: "var(--color-border-strong)" }}
                        >
                          Review
                        </button>
                      </td>
                    )}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <PaginationFooter total={total} limit={limit} offset={offset} onChange={setOffset} />
        </div>
      )}

      <AccessibleModal
        open={Boolean(reviewing)}
        onClose={() => {
          if (!submitting) setReviewing(null);
        }}
        title="Review Unrecognized / Low-Confidence Query"
        busy={submitting}
        footer={
          <>
            <button
              type="button"
              disabled={submitting}
              onClick={() => setConfirmRejectOpen(true)}
              className="px-3.5 py-2 rounded-md text-[13px] font-semibold text-white focus-ring disabled:opacity-60"
              style={{ background: "var(--color-danger)" }}
            >
              Reject
            </button>
            <button
              type="button"
              disabled={submitting}
              onClick={() => submitReview("APPROVE")}
              className="px-4 py-2 rounded-md text-[13px] font-semibold text-white focus-ring disabled:opacity-60"
              style={{ background: "var(--color-success)" }}
            >
              {submitting ? "Submitting…" : "Approve & Promote"}
            </button>
          </>
        }
      >
        {reviewing && (
          <div className="space-y-3.5 text-[13px]">
            <div className="p-3 rounded-lg border" style={{ borderColor: "var(--color-border)", background: "var(--color-surface-subtle)" }}>
              <div className="text-[11px] uppercase font-semibold" style={{ color: "var(--color-text-muted)" }}>
                Utterance
              </div>
              <div className="font-semibold mt-1">{reviewing.utterance}</div>
            </div>
            <div>
              <label htmlFor="qi-intent" className="block text-[12px] font-semibold mb-1">
                Corrected Intent
              </label>
              <input
                id="qi-intent"
                value={correctedIntent}
                onChange={(e) => setCorrectedIntent(e.target.value)}
                placeholder="e.g. route_timing_inquiry"
                className="w-full px-3 py-2 rounded-md border text-[13px] font-mono focus-ring"
                style={{ borderColor: "var(--color-border-strong)" }}
              />
            </div>
            <div>
              <label htmlFor="qi-notes" className="block text-[12px] font-semibold mb-1">
                Reviewer Notes
              </label>
              <textarea
                id="qi-notes"
                rows={3}
                value={reviewNotes}
                onChange={(e) => setReviewNotes(e.target.value)}
                className="w-full px-3 py-2 rounded-md border text-[13px] focus-ring"
                style={{ borderColor: "var(--color-border-strong)" }}
              />
            </div>
          </div>
        )}
      </AccessibleModal>

      <ConfirmDialog
        open={confirmRejectOpen}
        title="Reject Query Suggestion"
        message="Reject this query suggestion and mark it excluded from promotion?"
        confirmLabel="Reject Query"
        danger
        busy={submitting}
        onConfirm={() => submitReview("REJECT")}
        onCancel={() => setConfirmRejectOpen(false)}
      />
    </div>
  );
}
export default QueryIntelligencePage;
