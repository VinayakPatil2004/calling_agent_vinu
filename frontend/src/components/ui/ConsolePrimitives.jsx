import React from "react";
import { AlertCircle, Ban, ChevronLeft, ChevronRight, Inbox } from "lucide-react";

export function StatusBadge({ value }) {
  const v = String(value || "UNKNOWN").toUpperCase();
  let bg = "var(--color-surface-inset)";
  let text = "var(--color-text-secondary)";
  let border = "var(--color-border-strong)";

  if (["HEALTHY", "OK", "CLOSED", "RESOLVED", "COMPLETED", "APPROVED", "PROMOTED", "LOW", "ACTIVE", "TRUE"].includes(v)) {
    bg = "var(--color-success-subtle)";
    text = "var(--color-success)";
    border = "rgba(30, 122, 86, 0.25)";
  } else if (
    ["DEGRADED", "PENDING", "PENDING_APPROVAL", "UNDER_REVIEW", "ASSIGNED", "IN_PROGRESS", "INVESTIGATING", "MITIGATED", "MEDIUM", "SEV-3", "STANDALONE", "HOLD", "CHECKED_IN"].includes(v)
  ) {
    bg = "var(--color-warning-subtle)";
    text = "var(--color-warning)";
    border = "rgba(200, 109, 45, 0.28)";
  } else if (
    ["OPEN", "CRITICAL", "HIGH", "SEV-1", "SEV-2", "UNAVAILABLE", "FAILED", "REJECTED", "REJECTED_LIMIT", "BREACHED", "BLOCKED", "INACTIVE", "CANCELLED", "NO_SHOW"].includes(v)
  ) {
    bg = "var(--color-danger-subtle)";
    text = "var(--color-danger)";
    border = "rgba(200, 75, 75, 0.28)";
  } else if (["NEW", "CONNECTED", "SEV-4", "CONFIRMED", "AVAILABLE"].includes(v)) {
    bg = "var(--color-info-subtle)";
    text = "var(--color-info)";
    border = "rgba(27, 59, 111, 0.25)";
  }

  return (
    <span
      className="status-badge whitespace-nowrap"
      style={{ background: bg, color: text, borderColor: border }}
    >
      {value ?? "—"}
    </span>
  );
}

export function PageHeader({ title, subtitle, actions }) {
  return (
    <div className="flex flex-wrap items-start justify-between gap-4 mb-5">
      <div className="min-w-0">
        <h2 className="text-[20px] font-bold heading-tight" style={{ color: "var(--color-text-primary)" }}>
          {title}
        </h2>
        {subtitle && (
          <p className="text-[13px] mt-1" style={{ color: "var(--color-text-secondary)" }}>
            {subtitle}
          </p>
        )}
      </div>
      {actions && <div className="flex flex-wrap items-center gap-2">{actions}</div>}
    </div>
  );
}

export function ErrorBanner({ message, onRetry }) {
  if (!message) return null;
  return (
    <div
      role="alert"
      className="mb-4 p-3.5 rounded-lg flex flex-wrap items-center justify-between gap-3 text-[13px]"
      style={{
        background: "var(--color-danger-subtle)",
        border: "1px solid rgba(200, 75, 75, 0.25)",
        color: "var(--color-danger)",
      }}
    >
      <div className="flex items-start gap-2.5 min-w-0">
        <AlertCircle className="size-4 shrink-0 mt-0.5" />
        <span className="font-medium break-words">{message}</span>
      </div>
      {onRetry && (
        <button
          type="button"
          onClick={onRetry}
          className="px-3 py-1 rounded border text-[12px] font-semibold bg-white focus-ring shrink-0"
          style={{ borderColor: "rgba(200, 75, 75, 0.35)", color: "var(--color-danger)" }}
        >
          Retry
        </button>
      )}
    </div>
  );
}

export function LoadingState({ label = "Loading records…", rows = 4 }) {
  return (
    <div className="card space-y-3" role="status" aria-live="polite" aria-busy="true">
      <span className="sr-only">{label}</span>
      {Array.from({ length: rows }).map((_, i) => (
        <div
          key={i}
          className="h-4 rounded animate-pulse"
          style={{ width: `${92 - (i % 3) * 14}%`, background: "var(--color-surface-inset)" }}
        />
      ))}
    </div>
  );
}

export function EmptyState({ title, description, action }) {
  return (
    <div className="card py-10 px-6 text-center">
      <div
        className="mx-auto mb-3 size-10 rounded-full flex items-center justify-center"
        style={{ background: "var(--color-surface-inset)", color: "var(--color-text-muted)" }}
      >
        <Inbox className="size-5" />
      </div>
      <div className="text-[14px] font-bold" style={{ color: "var(--color-text-primary)" }}>
        {title}
      </div>
      <div className="text-[12.5px] mt-1 max-w-md mx-auto" style={{ color: "var(--color-text-secondary)" }}>
        {description}
      </div>
      {action && <div className="mt-4">{action}</div>}
    </div>
  );
}

export function PaginationFooter({ total, limit, offset, onChange }) {
  const start = total === 0 ? 0 : offset + 1;
  const end = Math.min(offset + limit, total);
  return (
    <nav
      aria-label="Pagination"
      className="flex flex-wrap items-center justify-between gap-3 px-4 py-3 text-[12.5px]"
      style={{ borderTop: "1px solid var(--color-border)", color: "var(--color-text-secondary)" }}
    >
      <span>
        Showing <strong>{start}–{end}</strong> of <strong>{total}</strong>
      </span>
      <div className="flex items-center gap-2">
        <button
          type="button"
          disabled={offset === 0}
          onClick={() => onChange(Math.max(0, offset - limit))}
          className="inline-flex items-center gap-1 px-2.5 py-1.5 rounded border text-[12px] font-semibold bg-white disabled:opacity-45 focus-ring"
          style={{ borderColor: "var(--color-border-strong)" }}
        >
          <ChevronLeft className="size-3.5" />
          Previous
        </button>
        <button
          type="button"
          disabled={offset + limit >= total}
          onClick={() => onChange(offset + limit)}
          className="inline-flex items-center gap-1 px-2.5 py-1.5 rounded border text-[12px] font-semibold bg-white disabled:opacity-45 focus-ring"
          style={{ borderColor: "var(--color-border-strong)" }}
        >
          Next
          <ChevronRight className="size-3.5" />
        </button>
      </div>
    </nav>
  );
}

export function NotIntegratedView({ moduleName, missingEndpoints, existingAlternative }) {
  return (
    <div className="p-4 sm:p-6 max-w-4xl">
      <PageHeader
        title={moduleName}
        subtitle="Status: NOT INTEGRATED — No backing backend API exists in the current CityLinc FastAPI server."
        actions={<StatusBadge value="NOT INTEGRATED" />}
      />
      <div className="card space-y-4">
        <div className="flex items-start gap-3">
          <div
            className="p-2.5 rounded-lg shrink-0"
            style={{ background: "var(--color-warning-subtle)", color: "var(--color-warning)" }}
          >
            <Ban className="size-5" />
          </div>
          <div className="space-y-2 text-[13.5px]" style={{ color: "var(--color-text-secondary)" }}>
            <p className="font-semibold" style={{ color: "var(--color-text-primary)" }}>
              This feature is disabled because required backend endpoints are not implemented.
            </p>
            <p>
              In accordance with production security and data-integrity rules, synthetic records,
              hardcoded demo data, and browser-only persistence have been removed rather than
              simulating operational state.
            </p>
            <div>
              <div className="font-semibold text-[12px] uppercase tracking-wide mb-1" style={{ color: "var(--color-text-primary)" }}>
                Missing Backend Contracts
              </div>
              <ul className="list-disc pl-5 font-mono text-[12px] space-y-1">
                {missingEndpoints.map((ep) => (
                  <li key={ep}>{ep}</li>
                ))}
              </ul>
            </div>
            {existingAlternative && (
              <p className="pt-1 text-[12.5px]">
                <strong>Available Backend Alternative:</strong> {existingAlternative}
              </p>
            )}
          </div>
        </div>
      </div>
    </div>
  );
}
