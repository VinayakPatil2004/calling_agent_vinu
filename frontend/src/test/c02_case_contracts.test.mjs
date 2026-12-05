import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

import { ApiError, TOKEN_KEY, adminApi } from "../api/client.js";
import {
  buildComplaintTransitionPayload,
  buildIncidentUpdatePayload,
  getNextComplaintStage,
  getNextIncidentStage,
  mergeCaseListItem,
  unwrapComplaintResponse,
  unwrapIncidentResponse,
} from "../utils/caseContracts.js";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const PAGES_DIR = path.resolve(__dirname, "..", "pages");

function installTokenStorage(token = "c02-test-jwt") {
  const store = new Map(token ? [[TOKEN_KEY, token]] : []);
  globalThis.localStorage = {
    getItem: (k) => (store.has(k) ? store.get(k) : null),
    setItem: (k, v) => store.set(k, String(v)),
    removeItem: (k) => store.delete(k),
  };
}

test("unwrapComplaintResponse unwraps { complaint, history } and preserves all fields", () => {
  const wrapped = {
    complaint: {
      complaint_id: "cmp-101",
      ticket_number: "CL-CMP-0101",
      status: "NEW",
      priority: "HIGH",
      category: "bus_delay",
      title: "Late Bus on Route 101",
      description: "Delayed by 35 minutes at CBS",
      sla_breached: false,
      assigned_to_user_id: "usr-7",
      resolution_notes: null,
    },
    history: [
      {
        history_id: "h-1",
        action: "CREATED",
        from_status: null,
        to_status: "NEW",
        notes: "Created via console",
        actor_username: "officer1",
        created_at: "2026-12-04T10:00:00Z",
      },
    ],
  };

  const out = unwrapComplaintResponse(wrapped);
  assert.equal(out.complaint_id, "cmp-101");
  assert.equal(out.ticket_number, "CL-CMP-0101");
  assert.equal(out.status, "NEW");
  assert.equal(out.title, "Late Bus on Route 101");
  assert.equal(out.description, "Delayed by 35 minutes at CBS");
  assert.equal(out.assigned_to_user_id, "usr-7");
  assert.equal(out.history.length, 1);
  assert.equal(out.history[0].history_id, "h-1");

  const emptyHist = unwrapComplaintResponse({
    complaint: { complaint_id: "cmp-102", status: "UNDER_REVIEW", ticket_number: "CL-CMP-0102" },
    history: null,
  });
  assert.deepEqual(emptyHist.history, []);
});

test("unwrapIncidentResponse unwraps { incident, updates } and preserves all fields", () => {
  const wrapped = {
    incident: {
      incident_id: "inc-201",
      incident_number: "CL-INC-0201",
      status: "OPEN",
      severity: "SEV-2",
      subsystem: "stt",
      title: "Sarvam STT latency spike",
      description: "P95 exceeded 1.8s",
      assigned_to_user_id: "usr-ops",
      resolution_summary: "",
    },
    updates: [
      {
        update_id: "u-1",
        from_status: null,
        to_status: "OPEN",
        severity: "SEV-2",
        note: "Declared incident",
        actor_username: "sysop1",
        created_at: "2026-12-04T10:05:00Z",
      },
    ],
  };

  const out = unwrapIncidentResponse(wrapped);
  assert.equal(out.incident_id, "inc-201");
  assert.equal(out.incident_number, "CL-INC-0201");
  assert.equal(out.status, "OPEN");
  assert.equal(out.severity, "SEV-2");
  assert.equal(out.subsystem, "stt");
  assert.equal(out.title, "Sarvam STT latency spike");
  assert.equal(out.updates.length, 1);
  assert.equal(out.updates[0].update_id, "u-1");

  const emptyUpdates = unwrapIncidentResponse({
    incident: { incident_id: "inc-202", status: "INVESTIGATING", incident_number: "CL-INC-0202" },
  });
  assert.deepEqual(emptyUpdates.updates, []);
});

test("Malformed or missing case responses fail cleanly with explicit errors", () => {
  for (const bad of [null, undefined, [], "string", {}, { complaint: null }, { complaint: { status: "NEW" } }]) {
    assert.throws(() => unwrapComplaintResponse(bad), /Invalid complaint response/);
  }
  for (const bad of [null, undefined, [], 42, {}, { incident: null }, { incident: { status: "OPEN" } }]) {
    assert.throws(() => unwrapIncidentResponse(bad), /Invalid incident response/);
  }
});

test("Workflow nextStage mappers match exact backend 6-stage and 5-stage lifecycles", () => {
  assert.equal(getNextComplaintStage("NEW"), "UNDER_REVIEW");
  assert.equal(getNextComplaintStage("UNDER_REVIEW"), "ASSIGNED");
  assert.equal(getNextComplaintStage("ASSIGNED"), "IN_PROGRESS");
  assert.equal(getNextComplaintStage("IN_PROGRESS"), "RESOLVED");
  assert.equal(getNextComplaintStage("RESOLVED"), "CLOSED");
  assert.equal(getNextComplaintStage("CLOSED"), null);
  assert.equal(getNextComplaintStage("UNKNOWN_STAGE"), null);
  assert.equal(getNextComplaintStage(undefined), null);

  assert.equal(getNextIncidentStage("OPEN"), "INVESTIGATING");
  assert.equal(getNextIncidentStage("INVESTIGATING"), "MITIGATED");
  assert.equal(getNextIncidentStage("MITIGATED"), "RESOLVED");
  assert.equal(getNextIncidentStage("RESOLVED"), "CLOSED");
  assert.equal(getNextIncidentStage("CLOSED"), null);
  assert.equal(getNextIncidentStage("INVALID"), null);
});

test("Payload builders and list state merger match backend schemas without stale nested arrays", () => {
  const cPayload = buildComplaintTransitionPayload("RESOLVED", {
    notes: "  Checked GPS logs  ",
    resolutionNotes: "  Confirmed extra bus dispatched ",
    assignedToUserId: "usr-9",
  });
  assert.deepEqual(cPayload, {
    to_status: "RESOLVED",
    notes: "Checked GPS logs",
    resolution_notes: "Confirmed extra bus dispatched",
    assigned_to_user_id: "usr-9",
  });

  const iPayload = buildIncidentUpdatePayload({
    status: "MITIGATED",
    severity: "SEV-3",
    assignedToUserId: "",
    resolutionSummary: "  Switched fallback STT ",
    note: " Latency stabilized ",
  });
  assert.deepEqual(iPayload, {
    status: "MITIGATED",
    severity: "SEV-3",
    assigned_to_user_id: "",
    resolution_summary: "Switched fallback STT",
    note: "Latency stabilized",
  });

  const merged = mergeCaseListItem(
    [
      { complaint_id: "cmp-1", status: "NEW", title: "Issue A" },
      { complaint_id: "cmp-2", status: "NEW", title: "Issue B" },
    ],
    { complaint_id: "cmp-1", status: "UNDER_REVIEW", title: "Issue A", history: [{ history_id: "h-1" }] },
    "complaint_id"
  );
  assert.equal(merged[0].status, "UNDER_REVIEW");
  assert.equal("history" in merged[0], false);
  assert.equal(merged[1].status, "NEW");
});

test("adminApi wrapped flows handle valid transitions, invalid 400s, unauthorized 403s, and malformed responses", async () => {
  installTokenStorage("jwt-valid");
  const origFetch = globalThis.fetch;

  globalThis.fetch = async (url, opts) => {
    if (url.endsWith("/api/admin/complaints/cmp-1")) {
      return new Response(
        JSON.stringify({
          complaint: { complaint_id: "cmp-1", ticket_number: "CL-CMP-1", status: "NEW" },
          history: [{ history_id: "h-1", action: "CREATED", to_status: "NEW" }],
        }),
        { status: 200, headers: { "content-type": "application/json" } }
      );
    }
    if (url.endsWith("/api/admin/complaints/cmp-1/transition")) {
      const body = JSON.parse(opts.body);
      if (body.to_status === "CLOSED") {
        return new Response(
          JSON.stringify({ detail: "Invalid complaint status transition 'NEW' -> 'CLOSED'." }),
          { status: 400, headers: { "content-type": "application/json" } }
        );
      }
      return new Response(
        JSON.stringify({
          complaint: { complaint_id: "cmp-1", ticket_number: "CL-CMP-1", status: body.to_status },
          history: [
            { history_id: "h-1", action: "CREATED", to_status: "NEW" },
            { history_id: "h-2", action: "STATUS_TRANSITION", from_status: "NEW", to_status: body.to_status },
          ],
        }),
        { status: 200, headers: { "content-type": "application/json" } }
      );
    }
    if (url.endsWith("/api/admin/incidents/inc-1") && (!opts.method || opts.method === "GET")) {
      return new Response(JSON.stringify({ unexpected: true }), {
        status: 200,
        headers: { "content-type": "application/json" },
      });
    }
    if (url.endsWith("/api/admin/incidents/inc-1") && opts.method === "PATCH") {
      return new Response(
        JSON.stringify({ detail: "Role 'COMPLAINT_OFFICER' is not authorized for this resource." }),
        { status: 403, headers: { "content-type": "application/json" } }
      );
    }
    return new Response("Internal Error", { status: 500 });
  };

  try {
    const detail = unwrapComplaintResponse(await adminApi.getComplaintDetail("cmp-1"));
    assert.equal(detail.status, "NEW");
    assert.equal(getNextComplaintStage(detail.status), "UNDER_REVIEW");
    assert.equal(detail.history.length, 1);

    const transitioned = unwrapComplaintResponse(
      await adminApi.transitionComplaint(
        detail.complaint_id,
        buildComplaintTransitionPayload(getNextComplaintStage(detail.status), { notes: "Triage started" })
      )
    );
    assert.equal(transitioned.status, "UNDER_REVIEW");
    assert.equal(transitioned.history.length, 2);
    assert.equal(getNextComplaintStage(transitioned.status), "ASSIGNED");

    await assert.rejects(
      () => adminApi.transitionComplaint("cmp-1", { to_status: "CLOSED" }),
      (err) => err instanceof ApiError && err.status === 400 && /Invalid complaint status transition/.test(err.message)
    );

    const malformedInc = await adminApi.getIncidentDetail("inc-1");
    assert.throws(() => unwrapIncidentResponse(malformedInc), /Invalid incident response/);

    await assert.rejects(
      () => adminApi.updateIncident("inc-1", { status: "INVESTIGATING" }),
      (err) => err instanceof ApiError && err.status === 403
    );
  } finally {
    globalThis.fetch = origFetch;
  }
});

test("ComplaintsPage.jsx and IncidentsPage.jsx wire C-02 unwrapping, single-flight guards, and modal errors", () => {
  const complaintsSrc = fs.readFileSync(path.join(PAGES_DIR, "ComplaintsPage.jsx"), "utf8");
  const incidentsSrc = fs.readFileSync(path.join(PAGES_DIR, "IncidentsPage.jsx"), "utf8");

  assert.match(complaintsSrc, /unwrapComplaintResponse/);
  assert.match(complaintsSrc, /getNextComplaintStage\(selected\.status\)/);
  assert.match(complaintsSrc, /mutatingRef\.current/);
  assert.match(complaintsSrc, /<ErrorBanner message=\{detailError\}/);
  assert.match(complaintsSrc, /mergeCaseListItem\(prev, updated, "complaint_id"\)/);

  assert.match(incidentsSrc, /unwrapIncidentResponse/);
  assert.match(incidentsSrc, /getNextIncidentStage\(selected\.status\)/);
  assert.match(incidentsSrc, /mutatingRef\.current/);
  assert.match(incidentsSrc, /<ErrorBanner message=\{detailError\}/);
  assert.match(incidentsSrc, /mergeCaseListItem\(prev, updated, "incident_id"\)/);
});
