import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

import {
  TOKEN_KEY,
  ApiError,
  adminApi,
  assetUrl,
  buildQuery,
  getApiOrigin,
  getStoredToken,
  isAbortError,
  purgeLegacyAuthKeys,
  registerUnauthorizedHandler,
  setStoredToken,
} from "../api/client.js";
import {
  VOICE_PANEL_BLOCKED,
  VOICE_BLOCKED_REASON,
  VoiceSocketService,
} from "../services/voiceSocket.js";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const SRC_ROOT = path.resolve(__dirname, "..");

function walkFiles(dir) {
  const entries = fs.readdirSync(dir, { withFileTypes: true });
  const files = [];
  for (const entry of entries) {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) {
      files.push(...walkFiles(full));
    } else if (/\.(js|jsx|mjs|css)$/.test(entry.name)) {
      files.push(full);
    }
  }
  return files;
}

test("API client builds query params cleanly and handles same-origin default", () => {
  assert.equal(getApiOrigin(), "");
  assert.equal(buildQuery({}), "");
  assert.equal(
    buildQuery({ q: "nashik", status: "OPEN", empty: "", undef: undefined, n: null, limit: 25 }),
    "?q=nashik&status=OPEN&limit=25"
  );
  assert.equal(assetUrl("citilinc-logo.png"), "/admin/citilinc-logo.png");
  assert.equal(assetUrl("/citilinc-logo.png"), "/admin/citilinc-logo.png");
  assert.equal(isAbortError(new DOMException("aborted", "AbortError")), true);
  assert.equal(isAbortError(new Error("network")), false);
});

test("Legacy bypass keys are purged and sessionStorage isolates tokens with localStorage cleanup (H-01)", () => {
  const localMap = new Map([
    ["citylink_access_token", "frontend_bypass_token"],
    ["callingAgentAdminName", "Admin"],
    ["callingAgentAdminRole", "Admin"],
    ["callingAgentAdminId", "1"],
  ]);
  const sessionMap = new Map();
  globalThis.localStorage = {
    getItem: (k) => (localMap.has(k) ? localMap.get(k) : null),
    setItem: (k, v) => localMap.set(k, String(v)),
    removeItem: (k) => localMap.delete(k),
  };
  globalThis.sessionStorage = {
    getItem: (k) => (sessionMap.has(k) ? sessionMap.get(k) : null),
    setItem: (k, v) => sessionMap.set(k, String(v)),
    removeItem: (k) => sessionMap.delete(k),
  };

  purgeLegacyAuthKeys();
  assert.equal(localMap.size, 0);
  setStoredToken("jwt-sample-token");
  assert.equal(getStoredToken(), "jwt-sample-token");
  assert.equal(sessionMap.get(TOKEN_KEY), "jwt-sample-token");
  assert.equal(localMap.has(TOKEN_KEY), false);

  // Simulate pre-H01 active session migrated safely once into sessionStorage
  sessionMap.clear();
  localMap.set(TOKEN_KEY, "migrated-legacy-jwt");
  assert.equal(getStoredToken(), "migrated-legacy-jwt");
  assert.equal(sessionMap.get(TOKEN_KEY), "migrated-legacy-jwt");
  assert.equal(localMap.has(TOKEN_KEY), false);

  setStoredToken(null);
  assert.equal(getStoredToken(), null);
  assert.equal(sessionMap.has(TOKEN_KEY), false);
  assert.equal(localMap.has(TOKEN_KEY), false);
});

test("adminApi attaches Bearer token and handles 401 unauthorized cleanup", async () => {
  const store = new Map([[TOKEN_KEY, "valid-token-123"]]);
  globalThis.localStorage = {
    getItem: (k) => (store.has(k) ? store.get(k) : null),
    setItem: (k, v) => store.set(k, String(v)),
    removeItem: (k) => store.delete(k),
  };

  let unauthorizedCalled = 0;
  registerUnauthorizedHandler(() => {
    unauthorizedCalled += 1;
  });

  const calls = [];
  const origFetch = globalThis.fetch;
  globalThis.fetch = async (url, opts) => {
    calls.push({ url, opts });
    if (url.includes("/health")) {
      return new Response(JSON.stringify({ status: "healthy" }), {
        status: 200,
        headers: { "content-type": "application/json" },
      });
    }
    return new Response(JSON.stringify({ detail: "Invalid token" }), {
      status: 401,
      headers: { "content-type": "application/json" },
    });
  };

  try {
    const ok = await adminApi.getSystemHealth();
    assert.equal(ok.status, "healthy");
    assert.equal(calls[0].url, "/api/admin/health");
    const sentAuth = new Headers(calls[0].opts.headers).get("Authorization");
    assert.equal(sentAuth, "Bearer valid-token-123");

    await assert.rejects(
      () => adminApi.getOverview(7),
      (err) => err instanceof ApiError && err.status === 401
    );
    assert.equal(unauthorizedCalled, 1);
    assert.equal(getStoredToken(), null);
  } finally {
    globalThis.fetch = origFetch;
    registerUnauthorizedHandler(null);
  }
});

test("Live Voice Socket strictly enforces BLOCKED policy (Decision 4)", () => {
  assert.equal(VOICE_PANEL_BLOCKED, true);
  assert.match(VOICE_BLOCKED_REASON, /BLOCKED/);

  const events = [];
  const svc = new VoiceSocketService({
    onStateChange: (s) => events.push(["state", s]),
    onError: (e) => events.push(["error", e]),
  });

  assert.equal(svc.connect(), false);
  assert.equal(svc.sendAudio(new Uint8Array([1, 2])), false);
  assert.equal(svc.state, "BLOCKED");
  assert.deepEqual(events[0], ["state", "BLOCKED"]);
  assert.match(events[1][1], /BLOCKED/);
});

test("Replacement source contains zero bypass tokens, hardcoded dev origins, or mock business data", () => {
  const allFiles = walkFiles(SRC_ROOT).filter(
    (f) => !f.endsWith("frontend_integration.test.mjs")
  );
  assert.ok(allFiles.length >= 25, "Expected complete replacement src/ tree");

  for (const file of allFiles) {
    const rel = path.relative(SRC_ROOT, file).replace(/\\/g, "/");
    const content = fs.readFileSync(file, "utf8");

    if (rel !== "api/client.js") {
      assert.equal(
        content.includes("frontend_bypass_token"),
        false,
        `Forbidden bypass token literal found in ${rel}`
      );
    }
    assert.equal(
      content.includes("http://127.0.0.1:8000"),
      false,
      `Hardcoded localhost URL found in ${rel}`
    );
    assert.equal(
      content.includes("admin123"),
      false,
      `Hardcoded demo password found in ${rel}`
    );
    assert.equal(
      content.includes("/api/voice/ws") && !rel.includes("voiceSocket") && !rel.includes("LiveVoiceAgentPanel"),
      false,
      `Unexpected /api/voice/ws reference in ${rel}`
    );
  }

  const appSource = fs.readFileSync(path.join(SRC_ROOT, "App.jsx"), "utf8");
  assert.match(appSource, /<BrowserRouter basename="\/admin">/);
  for (const requiredRoute of [
    "/dashboard",
    "/complaints",
    "/query-intelligence",
    "/health",
    "/incidents",
    "/audit-logs",
    "/users-roles",
    "/transit-map-admin",
    "/timetable",
    "/voice-analytics",
    "/digital-tickets",
    "/ticket-pass",
    "/follow-ups",
    "/call-scripts",
  ]) {
    assert.ok(
      appSource.includes(`path="${requiredRoute}"`),
      `Missing required route ${requiredRoute} in App.jsx`
    );
  }
});

test("AuthContext preserves session token and loading state across StrictMode AbortError (M-05)", async () => {
  const authSrc = fs.readFileSync(path.join(SRC_ROOT, "auth", "AuthContext.jsx"), "utf8");
  assert.match(authSrc, /isAbortError/);
  assert.match(authSrc, /if \(isAbortError\(err\) \|\| ctrl\.signal\.aborted\) return;/);
  assert.match(authSrc, /if \(!ctrl\.signal\.aborted\) \{\s*setLoading\(false\);/s);

  const sessionMap = new Map([[TOKEN_KEY, "valid-strictmode-jwt"]]);
  globalThis.sessionStorage = {
    getItem: (k) => (sessionMap.has(k) ? sessionMap.get(k) : null),
    setItem: (k, v) => sessionMap.set(k, String(v)),
    removeItem: (k) => sessionMap.delete(k),
  };

  const origFetch = globalThis.fetch;
  globalThis.fetch = (_url, opts) =>
    new Promise((_resolve, reject) => {
      opts.signal.addEventListener(
        "abort",
        () => reject(opts.signal.reason || new DOMException("Aborted", "AbortError")),
        { once: true }
      );
    });

  try {
    const ctrl = new AbortController();
    const pending = adminApi.me(ctrl.signal);
    ctrl.abort(new DOMException("StrictMode unmount cleanup", "AbortError"));
    await assert.rejects(() => pending, (err) => isAbortError(err));
    assert.equal(getStoredToken(), "valid-strictmode-jwt");
  } finally {
    globalThis.fetch = origFetch;
  }
});

test("downloadWithAuth defers URL.revokeObjectURL and reads truncation metadata (L-01)", () => {
  const clientSrc = fs.readFileSync(path.join(SRC_ROOT, "api", "client.js"), "utf8");
  assert.match(clientSrc, /setTimeout\(\(\)\s*=>\s*URL\.revokeObjectURL\(url\),\s*1000\)/);
  assert.match(clientSrc, /X-Export-Truncated/);
  assert.match(clientSrc, /X-Total-Count/);
});
