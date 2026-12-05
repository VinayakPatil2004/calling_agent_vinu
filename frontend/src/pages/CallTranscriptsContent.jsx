import React, { useCallback, useEffect, useState } from "react";
import { RefreshCw, Search, Volume2 } from "lucide-react";
import { adminApi, ApiError, isAbortError } from "../api/client";
import { useAuth } from "../auth/rbac";
import { useLatestRequest } from "../hooks/useLatestRequest";
import {
  EmptyState,
  ErrorBanner,
  LoadingState,
  PageHeader,
  StatusBadge,
} from "../components/ui/ConsolePrimitives";

export default function CallTranscriptsContent() {
  const { hasPermission } = useAuth();
  const canRead = hasPermission("calls:read");
  const [calls, setCalls] = useState([]);
  const [selectedId, setSelectedId] = useState(null);
  const [detail, setDetail] = useState(null);
  const [search, setSearch] = useState("");
  const [loadingList, setLoadingList] = useState(true);
  const [loadingDetail, setLoadingDetail] = useState(false);
  const [error, setError] = useState(null);

  const listReq = useLatestRequest();
  const detailReq = useLatestRequest();

  const loadList = useCallback(
    async (query = search) => {
      if (!canRead) {
        setLoadingList(false);
        return;
      }
      const { seq, signal } = listReq.next();
      setLoadingList(true);
      setError(null);
      try {
        const res = await adminApi.listCalls({ q: query.trim() || undefined, limit: 50, offset: 0 }, signal);
        if (listReq.isLatest(seq)) {
          const rows = res.items || [];
          setCalls(rows);
          if (rows.length > 0) {
            setSelectedId((prev) => prev || rows[0].provider_call_id);
          }
        }
      } catch (err) {
        if (!isAbortError(err) && listReq.isLatest(seq)) {
          setError(err instanceof ApiError ? err.message : "Failed to load call logs.");
        }
      } finally {
        if (listReq.isLatest(seq)) {
          setLoadingList(false);
        }
      }
    },
    [canRead, search, listReq]
  );

  useEffect(() => {
    if (canRead) loadList("");
    else setLoadingList(false);
  }, [canRead]); // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    if (!canRead || !selectedId) {
      setDetail(null);
      return;
    }
    const { seq, signal } = detailReq.next();
    setLoadingDetail(true);
    adminApi
      .getCallDetail(selectedId, signal)
      .then((res) => {
        if (detailReq.isLatest(seq)) setDetail(res);
      })
      .catch((err) => {
        if (!isAbortError(err) && detailReq.isLatest(seq)) {
          setError(err instanceof ApiError ? err.message : "Failed to load call transcript.");
        }
      })
      .finally(() => {
        if (detailReq.isLatest(seq)) setLoadingDetail(false);
      });
  }, [canRead, selectedId, detailReq]);

  if (!canRead) {
    return (
      <div className="p-4 sm:p-6">
        <ErrorBanner message="Access Denied: Your role does not include calls:read permission." />
      </div>
    );
  }

  return (
    <div className="p-4 sm:p-6 space-y-4">
      <PageHeader
        title="Voice Logs & Transcripts"
        subtitle="Turn-by-turn transcripts and AI evaluations loaded directly from /api/admin/calls/{id} (PII masked server-side)."
        actions={
          <button
            type="button"
            onClick={() => loadList(search)}
            className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-md border bg-white text-[13px] font-semibold focus-ring"
            style={{ borderColor: "var(--color-border-strong)" }}
          >
            <RefreshCw className="size-3.5" />
            Refresh
          </button>
        }
      />

      <ErrorBanner message={error} onRetry={() => loadList(search)} />

      <div className="grid grid-cols-1 lg:grid-cols-3 gap-4">
        <section className="card p-0 overflow-hidden" aria-label="Call transcript list">
          <form
            onSubmit={(e) => {
              e.preventDefault();
              loadList(search);
            }}
            className="p-3 flex gap-2"
            style={{ borderBottom: "1px solid var(--color-border)" }}
          >
            <div className="relative flex-1">
              <Search className="size-4 absolute left-2.5 top-1/2 -translate-y-1/2 pointer-events-none" style={{ color: "var(--color-text-muted)" }} />
              <input
                type="text"
                aria-label="Search voice logs"
                value={search}
                onChange={(e) => setSearch(e.target.value)}
                placeholder="Filter by Call ID or summary…"
                className="w-full pl-8 pr-2.5 py-1.5 text-[12.5px]"
              />
            </div>
            <button
              type="submit"
              className="px-3 py-1.5 rounded text-[12px] font-semibold text-white"
              style={{ background: "var(--color-accent)" }}
            >
              Go
            </button>
          </form>

          {loadingList ? (
            <div className="p-3">
              <LoadingState rows={5} label="Loading voice call list" />
            </div>
          ) : calls.length === 0 ? (
            <div className="p-4">
              <EmptyState title="No recorded voice calls" description="Completed or active calls will appear here." />
            </div>
          ) : (
            <div className="divide-y max-h-[560px] overflow-y-auto" style={{ borderColor: "var(--color-border)" }}>
              {calls.map((c) => {
                const active = c.provider_call_id === selectedId;
                return (
                  <button
                    key={c.provider_call_id}
                    type="button"
                    onClick={() => setSelectedId(c.provider_call_id)}
                    className="w-full text-left px-4 py-3 transition-theme hover:bg-neutral-50"
                    style={{ background: active ? "var(--color-accent-subtle)" : "transparent" }}
                  >
                    <div className="flex items-center justify-between gap-2">
                      <span className="font-mono text-[12px] font-semibold truncate">{c.provider_call_id}</span>
                      <StatusBadge value={c.status} />
                    </div>
                    <div className="text-[11.5px] mt-1 flex items-center justify-between" style={{ color: "var(--color-text-secondary)" }}>
                      <span>{c.caller_masked} · {c.detected_language || "—"}</span>
                      <span>{c.turn_count ?? 0} turns · {c.duration_seconds}s</span>
                    </div>
                  </button>
                );
              })}
            </div>
          )}
        </section>

        <section className="card lg:col-span-2" aria-label="Selected transcript turns">
          {!selectedId ? (
            <EmptyState title="Select a call" description="Choose a call record on the left to inspect its masked transcript." />
          ) : loadingDetail ? (
            <LoadingState rows={5} label="Loading call transcript" />
          ) : !detail ? (
            <EmptyState title="Transcript unavailable" description="Select a call record to load transcript turns." />
          ) : (
            <div className="space-y-4">
              <div className="flex flex-wrap items-center justify-between gap-3 pb-3" style={{ borderBottom: "1px solid var(--color-border)" }}>
                <div className="flex items-center gap-2.5">
                  <Volume2 className="size-4" style={{ color: "var(--color-accent)" }} />
                  <div>
                    <div className="font-mono text-[13px] font-bold">{detail.call?.provider_call_id}</div>
                    <div className="text-[12px]" style={{ color: "var(--color-text-muted)" }}>
                      Caller {detail.call?.caller_masked} · {detail.call?.ist_date} · {detail.call?.detected_language || "—"}
                    </div>
                  </div>
                </div>
                <StatusBadge value={detail.call?.status} />
              </div>

              {(detail.transcripts || []).length === 0 ? (
                <EmptyState title="No dialogue turns recorded" description="No speech turns were persisted for this call." />
              ) : (
                <div className="space-y-3 max-h-[480px] overflow-y-auto pr-1">
                  {detail.transcripts.map((t) => (
                    <div
                      key={t.id || `${t.call_id}-${t.turn_index}`}
                      className="p-3.5 rounded-lg border"
                      style={{ borderColor: "var(--color-border)", background: "var(--color-surface)" }}
                    >
                      <div className="flex flex-wrap justify-between gap-2 text-[11px] mb-1.5" style={{ color: "var(--color-text-muted)" }}>
                        <span>Turn #{t.turn_index} · {t.language} · Intent: <strong className="font-mono">{t.intent || "—"}</strong></span>
                        <span>Latency: {t.latency_ms}ms</span>
                      </div>
                      <div className="text-[13px]"><strong>Caller:</strong> {t.user_text}</div>
                      <div className="text-[13px] mt-1.5" style={{ color: "var(--color-text-secondary)" }}>
                        <strong>Assistant:</strong> {t.bot_response}
                      </div>
                    </div>
                  ))}
                </div>
              )}
            </div>
          )}
        </section>
      </div>
    </div>
  );
}
