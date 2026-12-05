import React from "react";
import { Lock, MicOff, PhoneOff, ShieldAlert, X } from "lucide-react";
import { VOICE_BLOCKED_REASON } from "../services/voiceSocket";

export function LiveVoiceAgentPanel({ isFloating = false, onClose }) {
  return (
    <div
      className="p-5 sm:p-6"
      style={{
        background: "var(--color-surface-card)",
        border: isFloating ? "none" : "1px solid var(--color-border)",
        borderRadius: "var(--radius-lg)",
      }}
    >
      <div className="flex items-start justify-between gap-3 mb-4">
        <div className="flex items-center gap-3 min-w-0">
          <div
            className="size-10 rounded-lg flex items-center justify-center shrink-0"
            style={{ background: "var(--color-danger-subtle)", color: "var(--color-danger)" }}
          >
            <ShieldAlert className="size-5" />
          </div>
          <div className="min-w-0">
            <div className="flex flex-wrap items-center gap-2">
              <h3 className="text-[15px] font-bold" style={{ color: "var(--color-text-primary)" }}>
                Live Voice Agent Console
              </h3>
              <span
                className="status-badge"
                style={{
                  background: "var(--color-danger-subtle)",
                  color: "var(--color-danger)",
                  borderColor: "rgba(200,75,75,0.3)",
                }}
              >
                {VOICE_BLOCKED_REASON}
              </span>
            </div>
            <p className="text-[12.5px] mt-0.5" style={{ color: "var(--color-text-secondary)" }}>
              Microphone streaming and browser call simulation are disabled until authenticated backend WebSocket transport is implemented.
            </p>
          </div>
        </div>
        {onClose && (
          <button
            type="button"
            aria-label="Close Live Voice Panel"
            onClick={onClose}
            className="p-1.5 rounded-md hover:bg-neutral-100 focus-ring shrink-0"
            style={{ color: "var(--color-text-muted)" }}
          >
            <X className="size-4" />
          </button>
        )}
      </div>

      <div
        role="alert"
        className="rounded-lg p-4 space-y-2 text-[13px]"
        style={{ background: "var(--color-surface-inset)", border: "1px solid var(--color-border-strong)" }}
      >
        <div className="font-semibold flex items-center gap-2" style={{ color: "var(--color-text-primary)" }}>
          <Lock className="size-4" style={{ color: "var(--color-danger)" }} />
          Required Backend Remediation Before Activation
        </div>
        <ul className="list-disc pl-5 space-y-1 text-[12.5px]" style={{ color: "var(--color-text-secondary)" }}>
          <li>
            Add operator JWT validation on an authenticated admin voice WebSocket endpoint (existing{" "}
            <code className="font-mono">/ws/conversation</code> accepts unauthenticated public connections and{" "}
            <code className="font-mono">/api/voice/ws</code> does not exist).
          </li>
          <li>
            Standardize audio container/VAD utterance framing or PCM ingress between client recorder and backend STT validation.
          </li>
          <li>
            Keep telephony, PBX (<code className="font-mono">0253-2570000</code>), and <code className="font-mono">PILOT_MODE_ENABLED=False</code> untouched.
          </li>
        </ul>
      </div>

      <div className="mt-4 flex flex-wrap items-center gap-2.5">
        <button
          type="button"
          disabled
          aria-disabled="true"
          className="inline-flex items-center gap-2 px-4 py-2 rounded-md text-[13px] font-semibold opacity-50 cursor-not-allowed text-white"
          style={{ background: "var(--color-accent)" }}
        >
          <MicOff className="size-4" />
          Connect Voice Session (Blocked)
        </button>
        <button
          type="button"
          disabled
          aria-disabled="true"
          className="inline-flex items-center gap-2 px-4 py-2 rounded-md text-[13px] font-semibold opacity-50 cursor-not-allowed border bg-white"
          style={{ borderColor: "var(--color-border-strong)", color: "var(--color-text-secondary)" }}
        >
          <PhoneOff className="size-4" />
          Call Simulation Disabled
        </button>
      </div>
    </div>
  );
}
