import React, { useCallback, useEffect, useState } from "react";
import { Eye, RefreshCw, Search } from "lucide-react";
import { adminApi, ApiError, isAbortError } from "../api/client";
import { useAuth } from "../auth/rbac";
import { useLatestRequest } from "../hooks/useLatestRequest";
import { AccessibleModal } from "../components/ui/Modal";
import {
  EmptyState,
  ErrorBanner,
  LoadingState,
  PageHeader,
  PaginationFooter,
  StatusBadge,
} from "../components/ui/ConsolePrimitives";

export default function CallHistoryContent() {
  const { hasPermission } = useAuth();
  const canRead = hasPermission("calls:read");
  const [items, setItems] = useState([]);
  const [total, setTotal] = useState(0);
  const [limit] = useState(25);
  const [offset, setOffset] = useState(0);

  const [q, setQ] = useState("");
  const [statusFilter, setStatusFilter] = useState("");
  const [language, setLanguage] = useState("");
  const [dateFrom, setDateFrom] = useState("");
  const [dateTo, setDateTo] = useState("");
  const [sortBy, setSortBy] = useState("created_at");
  const [sortOrder, setSortOrder] = useState("desc");
  const [appliedQuery, setAppliedQuery] = useState({ q: "", dateFrom: "", dateTo: "" });

  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);
  const [detail, setDetail] = useState(null);
  const [detailLoading, setDetailLoading] = useState(false);

  const { next, isLatest } = useLatestRequest();
  const detailReq = useLatestRequest();

  const load = useCallback(
    async (targetOffset = offset) => {
      if (!canRead) {
        setLoading(false);
        return;
      }
      const { seq, signal } = next();
      setLoading(true);
      setError(null);
      try {
        const res = await adminApi.listCalls(
          {
            q: appliedQuery.q || undefined,
            status: statusFilter || undefined,
            language: language || undefined,
            date_from: appliedQuery.dateFrom || undefined,
            date_to: appliedQuery.dateTo || undefined,
            sort_by: sortBy,
            sort_order: sortOrder,
            limit,
            offset: targetOffset,
          },
          signal
        );
        if (isLatest(seq)) {
          setItems(res.items || []);
          setTotal(res.total || 0);
        }
      } catch (err) {
        if (!isAbortError(err) && isLatest(seq)) {
          setError(err instanceof ApiError ? err.message : "Failed to load call records.");
        }
      } finally {
        if (isLatest(seq)) {
          setLoading(false);
        }
      }
    },
    [canRead, appliedQuery, statusFilter, language, sortBy, sortOrder, limit, offset, next, isLatest]
  );

  useEffect(() => {
    load(offset);
  }, [offset, load]);

  if (!canRead) {
    return (
      <div className="p-4 sm:p-6">
        <ErrorBanner message="Access Denied: Your role does not include calls:read permission." />
      </div>
    );
  }

  const openDetail = async (callId) => {
    const { seq, signal } = detailReq.next();
    setDetailLoading(true);
    setDetail(null);
    setError(null);
    try {
      const res = await adminApi.getCallDetail(callId, signal);
      if (detailReq.isLatest(seq)) {
        setDetail(res);
      }
    } catch (err) {
      if (!isAbortError(err) && detailReq.isLatest(seq)) {
        setError(err instanceof ApiError ? err.message : "Failed to load call detail.");
      }
    } finally {
      if (detailReq.isLatest(seq)) {
        setDetailLoading(false);
      }
    }
  };

  const handleFilterSubmit = (e) => {
    e.preventDefault();
    if (dateFrom && dateTo && dateFrom > dateTo) {
      setError("'From date' must not be later than 'To date'.");
      return;
    }
    const nextFilters = { q: q.trim(), dateFrom, dateTo };
    const changed =
      nextFilters.q !== appliedQuery.q ||
      nextFilters.dateFrom !== appliedQuery.dateFrom ||
      nextFilters.dateTo !== appliedQuery.dateTo;
    if (changed) {
      setAppliedQuery(nextFilters);
      if (offset !== 0) setOffset(0);
    } else {
      load(offset);
    }
  };

  return (
    <div className="p-4 sm:p-6 space-y-4">
      <PageHeader
        title="Call Management & Queries"
        subtitle="PII-masked call logs, conversational turns, evaluation ratings, and linked complaints."
        actions={
          <button
            type="button"
            onClick={() => load(offset)}
            className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-md border bg-white text-[13px] font-semibold focus-ring"
            style={{ borderColor: "var(--color-border-strong)" }}
          >
            <RefreshCw className="size-3.5" />
            Refresh
          </button>
        }
      />

      <form onSubmit={handleFilterSubmit} className="card flex flex-wrap items-center gap-2.5 p-3.5">
        <div className="relative flex-1 min-w-[180px]">
          <Search className="size-4 absolute left-3 top-1/2 -translate-y-1/2 pointer-events-none" style={{ color: "var(--color-text-muted)" }} />
          <input
            type="text"
            aria-label="Search call ID, summary, or masked caller"
            value={q}
            onChange={(e) => setQ(e.target.value)}
            placeholder="Search Call ID or summary…"
            className="w-full pl-9 pr-3 py-1.5 text-[13px]"
          />
        </div>
        <select
          aria-label="Filter calls by status"
          value={statusFilter}
          onChange={(e) => {
            setStatusFilter(e.target.value);
            if (offset !== 0) setOffset(0);
          }}
          className="px-2.5 py-1.5 text-[13px]"
        >
          <option value="">All Statuses</option>
          <option value="connected">connected</option>
          <option value="completed">completed</option>
          <option value="timeout">timeout</option>
          <option value="failed">failed</option>
          <option value="rejected_limit">rejected_limit</option>
        </select>
        <select
          aria-label="Filter calls by language"
          value={language}
          onChange={(e) => {
            setLanguage(e.target.value);
            if (offset !== 0) setOffset(0);
          }}
          className="px-2.5 py-1.5 text-[13px]"
        >
          <option value="">All Languages</option>
          <option value="mr-IN">Marathi (mr-IN)</option>
          <option value="hi-IN">Hindi (hi-IN)</option>
          <option value="en-IN">English (en-IN)</option>
        </select>
        <input type="date" aria-label="Date from" value={dateFrom} onChange={(e) => setDateFrom(e.target.value)} className="px-2.5 py-1.5 text-[13px]" />
        <input type="date" aria-label="Date to" value={dateTo} onChange={(e) => setDateTo(e.target.value)} className="px-2.5 py-1.5 text-[13px]" />
        <select
          aria-label="Sort calls by field"
          value={sortBy}
          onChange={(e) => {
            setSortBy(e.target.value);
            if (offset !== 0) setOffset(0);
          }}
          className="px-2.5 py-1.5 text-[13px]"
        >
          <option value="created_at">Sort: Timestamp</option>
          <option value="duration_seconds">Sort: Duration</option>
          <option value="status">Sort: Status</option>
          <option value="ist_date">Sort: IST Date</option>
        </select>
        <select
          aria-label="Sort direction"
          value={sortOrder}
          onChange={(e) => {
            setSortOrder(e.target.value);
            if (offset !== 0) setOffset(0);
          }}
          className="px-2.5 py-1.5 text-[13px]"
        >
          <option value="desc">Newest / Desc</option>
          <option value="asc">Oldest / Asc</option>
        </select>
        <button
          type="submit"
          className="px-3.5 py-1.5 rounded-md text-[13px] font-semibold text-white focus-ring"
          style={{ background: "var(--color-accent)" }}
        >
          Filter
        </button>
      </form>

      <ErrorBanner message={error} onRetry={() => load(offset)} />

      {loading ? (
        <LoadingState rows={6} label="Loading call records" />
      ) : (
        <div className="card p-0 overflow-hidden">
          {items.length === 0 ? (
            <div className="p-4">
              <EmptyState title="No calls match the selected filters" description="Adjust search terms or date filters to view records." />
            </div>
          ) : (
            <div className="overflow-x-auto">
              <table>
                <thead>
                  <tr>
                    <th scope="col">Call ID</th>
                    <th scope="col">Masked Caller</th>
                    <th scope="col">IST Date</th>
                    <th scope="col">Lang</th>
                    <th scope="col">Intent</th>
                    <th scope="col">Duration</th>
                    <th scope="col">Turns</th>
                    <th scope="col">Status</th>
                    <th scope="col">Actions</th>
                  </tr>
                </thead>
                <tbody>
                  {items.map((c) => (
                    <tr key={c.provider_call_id}>
                      <td className="font-mono text-[12px]">{c.provider_call_id}</td>
                      <td className="font-mono text-[12px]">{c.caller_masked}</td>
                      <td className="text-[12.5px]">{c.ist_date}</td>
                      <td className="text-[12.5px]">{c.detected_language || "—"}</td>
                      <td className="font-mono text-[12px]">{c.primary_intent || "—"}</td>
                      <td className="text-[12.5px]">{c.duration_seconds}s</td>
                      <td className="text-[12.5px]">{c.turn_count ?? 0}</td>
                      <td><StatusBadge value={c.status} /></td>
                      <td>
                        <button
                          type="button"
                          onClick={() => openDetail(c.provider_call_id)}
                          className="inline-flex items-center gap-1 px-2.5 py-1 rounded border bg-white text-[12px] font-semibold focus-ring"
                          style={{ borderColor: "var(--color-border-strong)" }}
                        >
                          <Eye className="size-3.5" />
                          Inspect
                        </button>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
          <PaginationFooter total={total} limit={limit} offset={offset} onChange={setOffset} />
        </div>
      )}

      <AccessibleModal
        open={Boolean(detail || detailLoading)}
        onClose={() => !detailLoading && setDetail(null)}
        title={detail ? `Call Detail — ${detail.call?.provider_call_id}` : "Loading Call Detail"}
        maxWidth="820px"
        busy={detailLoading}
      >
        {detailLoading || !detail ? (
          <LoadingState rows={4} label="Loading call transcript and evaluation" />
        ) : (
          <div className="space-y-4 text-[13px]">
            <div className="grid grid-cols-2 sm:grid-cols-4 gap-3">
              <div className="p-3 rounded-md" style={{ background: "var(--color-surface-inset)" }}>
                <div className="text-[11px] uppercase font-bold" style={{ color: "var(--color-text-muted)" }}>Caller</div>
                <div className="font-mono font-semibold mt-0.5">{detail.call?.caller_masked}</div>
              </div>
              <div className="p-3 rounded-md" style={{ background: "var(--color-surface-inset)" }}>
                <div className="text-[11px] uppercase font-bold" style={{ color: "var(--color-text-muted)" }}>Language</div>
                <div className="font-semibold mt-0.5">{detail.call?.detected_language || "—"}</div>
              </div>
              <div className="p-3 rounded-md" style={{ background: "var(--color-surface-inset)" }}>
                <div className="text-[11px] uppercase font-bold" style={{ color: "var(--color-text-muted)" }}>Duration</div>
                <div className="font-semibold mt-0.5">{detail.call?.duration_seconds}s</div>
              </div>
              <div className="p-3 rounded-md" style={{ background: "var(--color-surface-inset)" }}>
                <div className="text-[11px] uppercase font-bold" style={{ color: "var(--color-text-muted)" }}>Status</div>
                <div className="mt-0.5"><StatusBadge value={detail.call?.status} /></div>
              </div>
            </div>

            {detail.evaluation && (
              <div className="p-3.5 rounded-md border" style={{ borderColor: "var(--color-border-strong)" }}>
                <div className="font-bold mb-1">
                  AI Evaluation: {detail.evaluation.overall_rating} (Score: {detail.evaluation.satisfaction_score}/5)
                </div>
                <p style={{ color: "var(--color-text-secondary)" }}>{detail.evaluation.summary}</p>
              </div>
            )}

            <div>
              <h3 className="text-[13.5px] font-bold mb-2">
                Conversation Transcript ({(detail.transcripts || []).length} turns)
              </h3>
              {(detail.transcripts || []).length === 0 ? (
                <EmptyState title="No transcript turns stored" description="This call ended before any conversational turns were logged." />
              ) : (
                <div className="space-y-2.5">
                  {detail.transcripts.map((t) => (
                    <div
                      key={t.id || `${t.call_id}-${t.turn_index}`}
                      className="p-3 rounded-md border"
                      style={{ borderColor: "var(--color-border)" }}
                    >
                      <div className="flex flex-wrap justify-between gap-2 text-[11px] mb-1" style={{ color: "var(--color-text-muted)" }}>
                        <span>Turn #{t.turn_index} · {t.language} · Intent: <strong className="font-mono">{t.intent || "—"}</strong></span>
                        <span>{t.latency_ms}ms</span>
                      </div>
                      <div><strong>Caller:</strong> {t.user_text}</div>
                      <div className="mt-1" style={{ color: "var(--color-text-secondary)" }}>
                        <strong>Assistant:</strong> {t.bot_response}
                      </div>
                    </div>
                  ))}
                </div>
              )}
            </div>
          </div>
        )}
      </AccessibleModal>
    </div>
  );
}
