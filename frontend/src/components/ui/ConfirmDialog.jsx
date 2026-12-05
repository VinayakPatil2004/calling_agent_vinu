import React from "react";
import { AlertTriangle } from "lucide-react";
import { AccessibleModal } from "./Modal";

export function ConfirmDialog({
  open,
  title,
  message,
  confirmLabel = "Confirm",
  danger = true,
  busy = false,
  onConfirm,
  onCancel,
}) {
  return (
    <AccessibleModal
      open={open}
      onClose={onCancel}
      title={title}
      role="alertdialog"
      maxWidth="460px"
      busy={busy}
      footer={
        <>
          <button
            type="button"
            disabled={busy}
            onClick={onCancel}
            className="px-3.5 py-2 rounded-md text-[13px] font-semibold border bg-white focus-ring"
            style={{ borderColor: "var(--color-border-strong)", color: "var(--color-text-secondary)" }}
          >
            Cancel
          </button>
          <button
            type="button"
            disabled={busy}
            onClick={onConfirm}
            className="px-3.5 py-2 rounded-md text-[13px] font-semibold text-white focus-ring disabled:opacity-60"
            style={{ background: danger ? "var(--color-danger)" : "var(--color-accent)" }}
          >
            {busy ? "Processing…" : confirmLabel}
          </button>
        </>
      }
    >
      <div className="flex items-start gap-3">
        <div
          className="p-2 rounded-lg shrink-0"
          style={{
            background: danger ? "var(--color-danger-subtle)" : "var(--color-warning-subtle)",
            color: danger ? "var(--color-danger)" : "var(--color-warning)",
          }}
        >
          <AlertTriangle className="size-5" />
        </div>
        <p className="text-[13.5px] leading-relaxed" style={{ color: "var(--color-text-secondary)" }}>
          {message}
        </p>
      </div>
    </AccessibleModal>
  );
}
