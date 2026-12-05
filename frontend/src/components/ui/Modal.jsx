import React, { useEffect, useId, useRef, useState } from "react";
import { X } from "lucide-react";

let activeModalLocks = 0;
let previousBodyOverflow = "";

const FOCUSABLE_SELECTOR = [
  "a[href]",
  "button:not([disabled])",
  'input:not([disabled]):not([type="hidden"])',
  "select:not([disabled])",
  "textarea:not([disabled])",
  '[tabindex]:not([tabindex="-1"])',
].join(", ");

export function AccessibleModal({
  open,
  onClose,
  title,
  subtitle,
  children,
  footer,
  maxWidth = "720px",
  role = "dialog",
  hasUnsavedChanges = false,
  busy = false,
}) {
  const titleId = useId();
  const panelRef = useRef(null);
  const previousFocusRef = useRef(null);
  const [confirmingDiscard, setConfirmingDiscard] = useState(false);

  const attemptClose = () => {
    if (busy) return;
    if (hasUnsavedChanges && !confirmingDiscard) {
      setConfirmingDiscard(true);
      return;
    }
    setConfirmingDiscard(false);
    onClose();
  };

  useEffect(() => {
    if (!open || typeof document === "undefined") return undefined;
    if (activeModalLocks === 0) {
      previousBodyOverflow = document.body.style.overflow;
      document.body.style.overflow = "hidden";
    }
    activeModalLocks += 1;
    return () => {
      activeModalLocks = Math.max(0, activeModalLocks - 1);
      if (activeModalLocks === 0) {
        document.body.style.overflow = previousBodyOverflow;
      }
    };
  }, [open]);

  useEffect(() => {
    if (!open) return;
    const onKeyDown = (e) => {
      if (e.key !== "Escape") return;
      const panel = panelRef.current;
      if (!panel) return;
      const dialogs = document.querySelectorAll('[role="dialog"], [role="alertdialog"]');
      if (dialogs.length > 0 && dialogs[dialogs.length - 1] !== panel) return;
      e.preventDefault();
      e.stopPropagation();
      if (busy) return;
      if (hasUnsavedChanges && !confirmingDiscard) {
        setConfirmingDiscard(true);
        return;
      }
      setConfirmingDiscard(false);
      onClose();
    };
    document.addEventListener("keydown", onKeyDown);
    return () => document.removeEventListener("keydown", onKeyDown);
  }, [open, busy, hasUnsavedChanges, confirmingDiscard, onClose]);

  useEffect(() => {
    if (!open) return;
    setConfirmingDiscard(false);
    previousFocusRef.current = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    const raf = window.requestAnimationFrame(() => {
      const panel = panelRef.current;
      if (!panel) return;
      const focusables = Array.from(panel.querySelectorAll(FOCUSABLE_SELECTOR));
      const firstInput = focusables.find((el) => ["INPUT", "SELECT", "TEXTAREA"].includes(el.tagName));
      const target = firstInput || focusables[0] || panel;
      target.focus();
    });
    return () => {
      window.cancelAnimationFrame(raf);
      const prev = previousFocusRef.current;
      if (prev && typeof prev.focus === "function" && document.contains(prev)) {
        prev.focus();
      }
    };
  }, [open]);

  if (!open) return null;

  const handleKeyDown = (e) => {
    if (e.key === "Tab" && panelRef.current) {
      const focusables = Array.from(panelRef.current.querySelectorAll(FOCUSABLE_SELECTOR));
      if (focusables.length === 0) {
        e.preventDefault();
        panelRef.current.focus();
        return;
      }
      const first = focusables[0];
      const last = focusables[focusables.length - 1];
      const active = document.activeElement;
      if (e.shiftKey) {
        if (active === first || !panelRef.current.contains(active)) {
          e.preventDefault();
          last.focus();
        }
      } else if (active === last || !panelRef.current.contains(active)) {
        e.preventDefault();
        first.focus();
      }
    }
  };

  return (
    <div
      className="fixed inset-0 z-50 bg-black/40 flex items-center justify-center p-4"
      onClick={attemptClose}
      onKeyDown={handleKeyDown}
    >
      <div
        ref={panelRef}
        role={role}
        aria-modal="true"
        aria-labelledby={titleId}
        tabIndex={-1}
        style={{
          maxWidth,
          width: "100%",
          maxHeight: "90vh",
          background: "var(--color-surface-card)",
          border: "1px solid var(--color-border)",
          borderRadius: "var(--radius-lg)",
          boxShadow: "0 20px 50px -12px rgba(19,32,56,0.25)",
        }}
        className="flex flex-col overflow-hidden outline-none"
        onClick={(e) => e.stopPropagation()}
      >
        <div
          className="px-5 py-4 flex items-start justify-between gap-3 shrink-0"
          style={{ borderBottom: "1px solid var(--color-border)" }}
        >
          <div className="min-w-0">
            {subtitle && (
              <div className="font-mono text-[11px] truncate" style={{ color: "var(--color-text-muted)" }}>
                {subtitle}
              </div>
            )}
            <h2 id={titleId} className="text-[16px] font-bold leading-snug" style={{ color: "var(--color-text-primary)" }}>
              {title}
            </h2>
          </div>
          <button
            type="button"
            aria-label="Close modal"
            disabled={busy}
            onClick={attemptClose}
            className="p-1.5 rounded-md hover:bg-neutral-100 focus-ring shrink-0"
            style={{ color: "var(--color-text-secondary)" }}
          >
            <X className="size-4" />
          </button>
        </div>

        {confirmingDiscard && (
          <div
            role="alert"
            className="px-5 py-3 flex flex-wrap items-center justify-between gap-2 text-[12px]"
            style={{ background: "var(--color-warning-subtle)", borderBottom: "1px solid rgba(200,109,45,0.2)" }}
          >
            <span className="font-semibold" style={{ color: "var(--color-warning)" }}>
              Discard unsaved changes?
            </span>
            <div className="flex items-center gap-2">
              <button
                type="button"
                className="px-2.5 py-1 rounded border text-[12px] font-semibold bg-white"
                onClick={() => setConfirmingDiscard(false)}
              >
                Keep Editing
              </button>
              <button
                type="button"
                className="px-2.5 py-1 rounded text-[12px] font-semibold text-white"
                style={{ background: "var(--color-danger)" }}
                onClick={() => {
                  setConfirmingDiscard(false);
                  onClose();
                }}
              >
                Discard &amp; Close
              </button>
            </div>
          </div>
        )}

        <div className="flex-1 overflow-y-auto p-5">{children}</div>

        {footer && (
          <div
            className="px-5 py-3 flex flex-wrap items-center justify-end gap-2 shrink-0"
            style={{ borderTop: "1px solid var(--color-border)", background: "var(--color-surface-inset)" }}
          >
            {footer}
          </div>
        )}
      </div>
    </div>
  );
}
