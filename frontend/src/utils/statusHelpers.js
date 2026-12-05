export function normalizeStatusUpper(status) {
  return String(status || "").trim().toUpperCase();
}

export function getHealthCardTone(subsystem, status) {
  const s = normalizeStatusUpper(status);
  if (subsystem === "database") {
    return ["HEALTHY", "OK"].includes(s) ? "accent" : "danger";
  }
  if (subsystem === "redis") {
    if (["HEALTHY", "CONNECTED"].includes(s)) return "success";
    if (s === "STANDALONE") return "neutral";
    if (["DEGRADED", "UNAVAILABLE", "ERROR"].includes(s)) return "warning";
    return "neutral";
  }
  if (["HEALTHY", "OK"].includes(s)) return "success";
  if (["UNAVAILABLE", "ERROR"].includes(s)) return "danger";
  return "warning";
}

export function countQueryIntelligenceStatuses(items = []) {
  let pendingCount = 0;
  let approvedCount = 0;
  for (const item of Array.isArray(items) ? items : []) {
    const s = normalizeStatusUpper(item?.status);
    if (s.startsWith("PENDING")) pendingCount += 1;
    if (["APPROVED", "PROMOTED"].includes(s)) approvedCount += 1;
  }
  return { pendingCount, approvedCount };
}
