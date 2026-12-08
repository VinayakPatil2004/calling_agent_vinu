export const TOKEN_KEY = "citylinc_admin_token";
export const REQUEST_TIMEOUT_MS = 15000;

export class ApiError extends Error {
  constructor(status, message) {
    super(message);
    this.name = "ApiError";
    this.status = status;
  }
}

export function isAbortError(err) {
  return Boolean(err && typeof err === "object" && err.name === "AbortError");
}

export function getApiOrigin() {
  try {
    const configured =
      typeof import.meta !== "undefined" && import.meta.env
        ? import.meta.env.VITE_API_BASE_URL
        : "";
    return typeof configured === "string" ? configured.trim().replace(/\/+$/, "") : "";
  } catch {
    return "";
  }
}

export function assetUrl(relativePath) {
  const clean = String(relativePath || "").replace(/^\/+/, "");
  try {
    const base =
      typeof import.meta !== "undefined" && import.meta.env && import.meta.env.BASE_URL
        ? import.meta.env.BASE_URL
        : "/admin/";
    return `${base.replace(/\/+$/, "")}/${clean}`;
  } catch {
    return `/admin/${clean}`;
  }
}

let memoryTokenFallback = null;

function _safeStorage(name) {
  try {
    return typeof globalThis !== "undefined" && globalThis[name] ? globalThis[name] : null;
  } catch {
    return null;
  }
}

export function getStoredToken() {
  const sessionStore = _safeStorage("sessionStorage");
  const localStore = _safeStorage("localStorage");
  if (sessionStore) {
    try {
      const sessToken = sessionStore.getItem(TOKEN_KEY);
      if (sessToken) return sessToken;
      // Seamless one-time migration from legacy persistent localStorage to tab-scoped sessionStorage
      if (localStore) {
        const legacyPersisted = localStore.getItem(TOKEN_KEY);
        if (legacyPersisted) {
          sessionStore.setItem(TOKEN_KEY, legacyPersisted);
          localStore.removeItem(TOKEN_KEY);
          return legacyPersisted;
        }
      }
      return null;
    } catch {
      // fall through
    }
  }
  if (localStore) {
    try {
      return localStore.getItem(TOKEN_KEY);
    } catch {
      // fall through
    }
  }
  return memoryTokenFallback;
}

export function setStoredToken(token) {
  memoryTokenFallback = token ? String(token) : null;
  const sessionStore = _safeStorage("sessionStorage");
  const localStore = _safeStorage("localStorage");
  if (sessionStore) {
    try {
      if (token) {
        sessionStore.setItem(TOKEN_KEY, token);
      } else {
        sessionStore.removeItem(TOKEN_KEY);
      }
      if (localStore) {
        localStore.removeItem(TOKEN_KEY);
      }
      return;
    } catch {
      // fall through
    }
  }
  if (localStore) {
    try {
      if (token) {
        localStore.setItem(TOKEN_KEY, token);
      } else {
        localStore.removeItem(TOKEN_KEY);
      }
    } catch {
      // ignore storage errors
    }
  }
}

// Clear any legacy bypass keys from pre-hardening builds safely
export function purgeLegacyAuthKeys() {
  const legacyKeys = [
    "citylink_access_token",
    "callingAgentAdminName",
    "callingAgentAdminRole",
    "callingAgentAdminId",
  ];
  for (const storeName of ["localStorage", "sessionStorage"]) {
    const store = _safeStorage(storeName);
    if (!store) continue;
    try {
      for (const key of legacyKeys) {
        store.removeItem(key);
      }
    } catch {
      // ignore storage errors
    }
  }
}

let onUnauthorizedHandler = null;
export function registerUnauthorizedHandler(fn) {
  onUnauthorizedHandler = fn;
}

export function buildQuery(params) {
  if (!params) return "";
  const sp = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) {
    if (v !== undefined && v !== null && v !== "") {
      sp.set(k, String(v));
    }
  }
  const qs = sp.toString();
  return qs ? `?${qs}` : "";
}

function mergeSignals(externalSignal, timeoutMs) {
  const controller = new AbortController();
  const timer = setTimeout(() => {
    controller.abort(new DOMException("Request timed out", "AbortError"));
  }, timeoutMs);

  let onExternalAbort = null;
  if (externalSignal) {
    if (externalSignal.aborted) {
      clearTimeout(timer);
      controller.abort(externalSignal.reason);
    } else {
      onExternalAbort = () => controller.abort(externalSignal.reason);
      externalSignal.addEventListener("abort", onExternalAbort, { once: true });
    }
  }

  return {
    signal: controller.signal,
    cleanup: () => {
      clearTimeout(timer);
      if (externalSignal && onExternalAbort) {
        externalSignal.removeEventListener("abort", onExternalAbort);
      }
    },
  };
}

async function rawRequest(fullPath, init = {}) {
  const token = getStoredToken();
  const headers = new Headers(init.headers || {});
  if (!headers.has("Content-Type") && init.body && typeof init.body === "string") {
    headers.set("Content-Type", "application/json");
  }
  if (token) {
    headers.set("Authorization", `Bearer ${token}`);
  }

  const timeoutMs = typeof init.timeoutMs === "number" ? init.timeoutMs : REQUEST_TIMEOUT_MS;
  const { signal, cleanup } = mergeSignals(init.signal, timeoutMs);
  const url = `${getApiOrigin()}${fullPath}`;

  try {
    const resp = await fetch(url, { ...init, headers, signal });
    if (resp.status === 401 && !fullPath.endsWith("/auth/login")) {
      setStoredToken(null);
      if (onUnauthorizedHandler) onUnauthorizedHandler();
    }
    if (!resp.ok) {
      let msg = `HTTP ${resp.status}`;
      try {
        const body = await resp.json();
        msg = body.detail || body.message || msg;
      } catch {
        // non-json error body
      }
      throw new ApiError(resp.status, msg);
    }
    return await resp.json();
  } finally {
    cleanup();
  }
}

export function request(path, init = {}) {
  return rawRequest(`/api/admin${path}`, init);
}

export async function downloadWithAuth(path, filename) {
  const token = getStoredToken();
  const headers = {};
  if (token) headers.Authorization = `Bearer ${token}`;

  const { signal, cleanup } = mergeSignals(undefined, REQUEST_TIMEOUT_MS);
  try {
    const resp = await fetch(`${getApiOrigin()}/api/admin${path}`, { headers, signal });
    if (resp.status === 401) {
      setStoredToken(null);
      if (onUnauthorizedHandler) onUnauthorizedHandler();
    }
    if (!resp.ok) {
      let msg = `Export failed (HTTP ${resp.status})`;
      try {
        const body = await resp.json();
        msg = body.detail || body.message || msg;
      } catch {
        // ignore
      }
      throw new ApiError(resp.status, msg);
    }
    const blob = await resp.blob();
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
    return {
      truncated: resp.headers.get("X-Export-Truncated") === "true",
      totalCount: resp.headers.get("X-Total-Count"),
    };
  } finally {
    cleanup();
  }
}

export const adminApi = {
  // Authentication & Session
  login: (username, password) =>
    request("/auth/login", {
      method: "POST",
      body: JSON.stringify({ username, password }),
    }),
  logout: () => request("/auth/logout", { method: "POST" }),
  me: (signal) => request("/auth/me", { signal }),
  changeOwnPassword: (payload) =>
    request("/auth/change-password", {
      method: "POST",
      body: JSON.stringify(payload),
    }),

  // System Settings & Provider Runtime Credentials
  getSystemRuntimeSettings: (signal) => request("/settings/runtime", { signal }),
  updateSarvamApiKey: (payload) =>
    request("/settings/sarvam-key", {
      method: "PUT",
      body: JSON.stringify(payload),
    }),

  // Users & RBAC
  listUsers: (params, signal) => request(`/users${buildQuery(params)}`, { signal }),
  getRolesCatalog: (signal) => request("/users/roles", { signal }),
  createUser: (payload) =>
    request("/users", { method: "POST", body: JSON.stringify(payload) }),
  updateUser: (userId, payload) =>
    request(`/users/${encodeURIComponent(userId)}`, {
      method: "PATCH",
      body: JSON.stringify(payload),
    }),

  // Audit Logs
  listAuditLogs: (params, signal) => request(`/audit-logs${buildQuery(params)}`, { signal }),
  exportAuditLogs: (params, format = "json") =>
    downloadWithAuth(
      `/audit-logs/export${buildQuery({ ...params, format })}`,
      `citylinc_audit_logs.${format}`
    ),

  // Overview & Analytics
  getOverview: (days = 7, signal) => request(`/overview?days=${days}`, { signal }),
  getAnalytics: (params, signal) => request(`/analytics${buildQuery(params)}`, { signal }),
  exportAnalytics: (params, format = "csv") =>
    downloadWithAuth(
      `/analytics/export${buildQuery({ ...params, format })}`,
      `citylinc_analytics.${format}`
    ),

  // Calls
  listCalls: (params, signal) => request(`/calls${buildQuery(params)}`, { signal }),
  getCallDetail: (callId, signal) =>
    request(`/calls/${encodeURIComponent(callId)}`, { signal }),

  // Complaints
  listComplaints: (params, signal) => request(`/complaints${buildQuery(params)}`, { signal }),
  getComplaintDetail: (id, signal) =>
    request(`/complaints/${encodeURIComponent(id)}`, { signal }),
  createComplaint: (payload) =>
    request("/complaints", { method: "POST", body: JSON.stringify(payload) }),
  transitionComplaint: (id, payload) =>
    request(`/complaints/${encodeURIComponent(id)}/transition`, {
      method: "PATCH",
      body: JSON.stringify(payload),
    }),
  assignComplaint: (id, payload) =>
    request(`/complaints/${encodeURIComponent(id)}/assign`, {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  addComplaintComment: (id, notes) =>
    request(`/complaints/${encodeURIComponent(id)}/comments`, {
      method: "POST",
      body: JSON.stringify({ notes }),
    }),
  exportComplaints: (params, format = "csv") =>
    downloadWithAuth(
      `/complaints/export${buildQuery({ ...params, format })}`,
      `citylinc_complaints.${format}`
    ),

  // Query Intelligence
  listQueryIntelligence: (params, signal) =>
    request(`/query-intelligence${buildQuery(params)}`, { signal }),
  syncQueryIntelligence: () =>
    request("/query-intelligence/sync", { method: "POST" }),
  reviewQueryIntelligence: (itemId, payload) =>
    request(`/query-intelligence/${encodeURIComponent(itemId)}/review`, {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  reloadQueryIntelligence: () =>
    request("/query-intelligence/reload", { method: "POST" }),

  // System Health
  getSystemHealth: (signal) => request("/health", { signal }),

  // Incidents
  listIncidents: (params, signal) => request(`/incidents${buildQuery(params)}`, { signal }),
  getIncidentDetail: (id, signal) =>
    request(`/incidents/${encodeURIComponent(id)}`, { signal }),
  createIncident: (payload) =>
    request("/incidents", { method: "POST", body: JSON.stringify(payload) }),
  updateIncident: (id, payload) =>
    request(`/incidents/${encodeURIComponent(id)}`, {
      method: "PATCH",
      body: JSON.stringify(payload),
    }),
  addIncidentUpdate: (id, note) =>
    request(`/incidents/${encodeURIComponent(id)}/updates`, {
      method: "POST",
      body: JSON.stringify({ note }),
    }),

  // Transit Knowledge (Read-Only)
  getKnowledgeSummary: (signal) => request("/knowledge/summary", { signal }),
  listKnowledgeRoutes: (params, signal) =>
    request(`/knowledge/routes${buildQuery(params)}`, { signal }),
  getKnowledgeRouteDetail: (routeId, signal) =>
    request(`/knowledge/routes/${encodeURIComponent(String(routeId))}`, { signal }),
  listKnowledgeStops: (params, signal) =>
    request(`/knowledge/stops${buildQuery(params)}`, { signal }),
  listKnowledgeTimetables: (params, signal) =>
    request(`/knowledge/timetables${buildQuery(params)}`, { signal }),
  listKnowledgePolicies: (params, signal) =>
    request(`/knowledge/policies${buildQuery(params)}`, { signal }),
  getKnowledgeFares: (signal) => request("/knowledge/fares", { signal }),

  // Public Geo/Location Routes (Read-only coordinates for route map display)
  getLocationRouteDetail: (routeId, signal) =>
    rawRequest(`/api/locations/routes/${encodeURIComponent(String(routeId))}`, { signal }),

  // Bus Pass Appointment Bookings, Centers & Slots
  listPassCenters: (params, signal) =>
    request(`/pass-centers${buildQuery(params)}`, { signal }),
  createPassCenter: (payload) =>
    request("/pass-centers", { method: "POST", body: JSON.stringify(payload) }),
  updatePassCenter: (centerId, payload) =>
    request(`/pass-centers/${encodeURIComponent(centerId)}`, {
      method: "PATCH",
      body: JSON.stringify(payload),
    }),

  listPassSlots: (params, signal) =>
    request(`/pass-slots${buildQuery(params)}`, { signal }),
  generatePassSlots: (payload) =>
    request("/pass-slots/generate", { method: "POST", body: JSON.stringify(payload) }),
  updatePassSlot: (slotId, payload) =>
    request(`/pass-slots/${encodeURIComponent(slotId)}`, {
      method: "PATCH",
      body: JSON.stringify(payload),
    }),

  listBookings: (params, signal) =>
    request(`/bookings${buildQuery(params)}`, { signal }),
  getBookingDetail: (bookingId, signal) =>
    request(`/bookings/${encodeURIComponent(bookingId)}`, { signal }),
  createBooking: (payload, idempotencyKey) =>
    request("/bookings", {
      method: "POST",
      headers: idempotencyKey ? { "Idempotency-Key": String(idempotencyKey) } : undefined,
      body: JSON.stringify(payload),
    }),
  cancelBooking: (bookingId, reason) =>
    request(`/bookings/${encodeURIComponent(bookingId)}/cancel`, {
      method: "POST",
      body: JSON.stringify({ reason: reason || undefined }),
    }),
  rescheduleBooking: (bookingId, payload) =>
    request(`/bookings/${encodeURIComponent(bookingId)}/reschedule`, {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  updateBookingStatus: (bookingId, payload) =>
    request(`/bookings/${encodeURIComponent(bookingId)}/status`, {
      method: "PATCH",
      body: JSON.stringify(payload),
    }),
  getBookingHistory: (bookingId, signal) =>
    request(`/bookings/${encodeURIComponent(bookingId)}/history`, { signal }),
  exportBookings: (params, format = "csv") =>
    downloadWithAuth(
      `/bookings/export${buildQuery({ ...params, format })}`,
      `citylinc_pass_bookings.${format}`
    ),
};

/**
 * Connects to authenticated SSE stream /api/admin/bookings/stream using Bearer header
 * (never placing JWT tokens in query strings). Invokes onEvent({ event, data }).
 */
export function subscribeBookingStream({ signal, onEvent, onStatusChange }) {
  const token = getStoredToken();
  if (!token) {
    onStatusChange?.("polling");
    return;
  }
  const url = `${getApiOrigin()}/api/admin/bookings/stream`;

  (async () => {
    try {
      const resp = await fetch(url, {
        method: "GET",
        headers: {
          Authorization: `Bearer ${token}`,
          Accept: "text/event-stream",
        },
        signal,
      });
      if (resp.status === 401) {
        setStoredToken(null);
        if (onUnauthorizedHandler) onUnauthorizedHandler();
        onStatusChange?.("error");
        return;
      }
      if (!resp.ok || !resp.body || typeof resp.body.getReader !== "function") {
        onStatusChange?.("polling");
        return;
      }
      onStatusChange?.("live");
      const reader = resp.body.getReader();
      const decoder = new TextDecoder("utf-8");
      let buffer = "";
      while (!signal?.aborted) {
        const { done, value } = await reader.read();
        if (done) break;
        buffer += decoder.decode(value, { stream: true });
        const blocks = buffer.split("\n\n");
        buffer = blocks.pop() || "";
        for (const block of blocks) {
          if (!block.trim() || block.startsWith(":")) continue;
          let evName = "message";
          let dataStr = "";
          for (const line of block.split("\n")) {
            if (line.startsWith("event:")) evName = line.slice(6).trim();
            else if (line.startsWith("data:")) dataStr += line.slice(5).trim();
          }
          if (dataStr) {
            try {
              onEvent?.({ event: evName, data: JSON.parse(dataStr) });
            } catch {
              onEvent?.({ event: evName, data: { raw: dataStr } });
            }
          }
        }
      }
      if (!signal?.aborted) onStatusChange?.("polling");
    } catch (err) {
      if (!isAbortError(err) && !signal?.aborted) {
        onStatusChange?.("polling");
      }
    }
  })();
}
