/**
 * Contract helpers for wrapped Complaints ({ complaint, history }) and
 * Incidents ({ incident, updates }) Admin API responses.
 */

export const COMPLAINT_NEXT_STAGE = Object.freeze({
  NEW: "UNDER_REVIEW",
  UNDER_REVIEW: "ASSIGNED",
  ASSIGNED: "IN_PROGRESS",
  IN_PROGRESS: "RESOLVED",
  RESOLVED: "CLOSED",
});

export const INCIDENT_NEXT_STAGE = Object.freeze({
  OPEN: "INVESTIGATING",
  INVESTIGATING: "MITIGATED",
  MITIGATED: "RESOLVED",
  RESOLVED: "CLOSED",
});

function unwrapCaseEnvelope(payload, entityKey, timelineKey, idKey, label) {
  if (!payload || typeof payload !== "object" || Array.isArray(payload)) {
    throw new Error(`Invalid ${label} response from server.`);
  }
  const hasWrapper = Object.prototype.hasOwnProperty.call(payload, entityKey);
  const entity = hasWrapper ? payload[entityKey] : payload;
  if (!entity || typeof entity !== "object" || Array.isArray(entity)) {
    throw new Error(`Invalid ${label} response: missing ${entityKey} details.`);
  }
  if (!entity[idKey]) {
    throw new Error(`Invalid ${label} response: missing ${idKey}.`);
  }
  const rawTimeline = Object.prototype.hasOwnProperty.call(payload, timelineKey)
    ? payload[timelineKey]
    : entity[timelineKey];
  return {
    ...entity,
    [timelineKey]: Array.isArray(rawTimeline) ? rawTimeline : [],
  };
}

export function unwrapComplaintResponse(payload) {
  return unwrapCaseEnvelope(payload, "complaint", "history", "complaint_id", "complaint");
}

export function unwrapIncidentResponse(payload) {
  return unwrapCaseEnvelope(payload, "incident", "updates", "incident_id", "incident");
}

export function getNextComplaintStage(status) {
  if (!status) return null;
  return COMPLAINT_NEXT_STAGE[String(status).trim().toUpperCase()] || null;
}

export function getNextIncidentStage(status) {
  if (!status) return null;
  return INCIDENT_NEXT_STAGE[String(status).trim().toUpperCase()] || null;
}

export function mergeCaseListItem(items, updatedEntity, idKey) {
  if (!Array.isArray(items) || !updatedEntity || !updatedEntity[idKey]) {
    return Array.isArray(items) ? items : [];
  }
  const copy = { ...updatedEntity };
  delete copy.history;
  delete copy.updates;
  return items.map((row) =>
    row && row[idKey] === updatedEntity[idKey] ? { ...row, ...copy } : row
  );
}

export function buildComplaintTransitionPayload(
  toStatus,
  { notes = "", resolutionNotes = "", assignedToUserId = "" } = {}
) {
  const cleanNotes = typeof notes === "string" ? notes.trim() : "";
  const cleanRes = typeof resolutionNotes === "string" ? resolutionNotes.trim() : "";
  const cleanAssignee = typeof assignedToUserId === "string" ? assignedToUserId.trim() : "";
  return {
    to_status: toStatus,
    notes: cleanNotes || undefined,
    resolution_notes: cleanRes || undefined,
    assigned_to_user_id: cleanAssignee || undefined,
  };
}

export function buildIncidentUpdatePayload({
  status,
  severity,
  assignedToUserId,
  resolutionSummary,
  note,
} = {}) {
  const payload = {};
  if (typeof status === "string" && status.trim()) {
    payload.status = status.trim();
  }
  if (typeof severity === "string" && severity.trim()) {
    payload.severity = severity.trim();
  }
  if (assignedToUserId !== undefined) {
    payload.assigned_to_user_id = typeof assignedToUserId === "string" ? assignedToUserId : "";
  }
  if (typeof resolutionSummary === "string" && resolutionSummary.trim()) {
    payload.resolution_summary = resolutionSummary.trim();
  }
  if (typeof note === "string" && note.trim()) {
    payload.note = note.trim();
  }
  return payload;
}
