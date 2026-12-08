import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

import { hasUserPermission } from "../auth/rbac.js";
import {
  NAV_ITEMS,
  getRouteMetadata,
  getRoutePermission,
  resolveCanonicalRoutePath,
} from "../data/navConfig.js";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const SRC_DIR = path.resolve(__dirname, "..");

const ROLE_PERMISSIONS_FROM_CATALOG = {
  SUPER_ADMIN: [
    "overview:read", "calls:read", "complaints:read", "complaints:write",
    "bookings:read", "bookings:write",
    "query_intelligence:read", "query_intelligence:write", "analytics:read",
    "health:read", "health:write", "incidents:read", "incidents:write",
    "knowledge:read", "users:read", "users:write", "audit_logs:read",
  ],
  OPERATIONS_MANAGER: [
    "overview:read", "calls:read", "complaints:read", "complaints:write",
    "bookings:read", "bookings:write",
    "query_intelligence:read", "query_intelligence:write", "analytics:read",
    "health:read", "incidents:read", "incidents:write",
    "knowledge:read", "users:read", "audit_logs:read",
  ],
  COMPLAINT_OFFICER: [
    "overview:read", "calls:read", "complaints:read", "complaints:write",
    "analytics:read", "knowledge:read",
  ],
  CALL_REVIEWER: [
    "overview:read", "calls:read", "query_intelligence:read",
    "query_intelligence:write", "analytics:read", "knowledge:read",
  ],
  SYSTEM_OPERATOR: [
    "overview:read", "analytics:read", "health:read", "health:write",
    "incidents:read", "incidents:write", "knowledge:read",
  ],
  AUDITOR_READ_ONLY: [
    "overview:read", "calls:read", "complaints:read", "bookings:read",
    "query_intelligence:read", "analytics:read", "health:read",
    "incidents:read", "knowledge:read", "users:read", "audit_logs:read",
  ],
};

test("Route permissions derive directly from NAV_ITEMS and fix SYSTEM_OPERATOR /live-calls 403 bug (H-06)", () => {
  assert.equal(getRoutePermission("/live-calls"), "calls:read");
  assert.equal(getRoutePermission("/calling-agent"), "calls:read");
  assert.equal(getRoutePermission("/calls"), "calls:read");
  assert.equal(getRoutePermission("/call-transcripts"), "calls:read");
  assert.equal(getRoutePermission("/analytics"), "analytics:read");
  assert.equal(getRoutePermission("/knowledge"), "knowledge:read");
  assert.equal(getRoutePermission("/timetable"), "knowledge:read");
  assert.equal(getRoutePermission("/users"), "users:read");
  assert.equal(getRoutePermission("/audit-logs"), "audit_logs:read");
  assert.equal(getRoutePermission("/settings"), null);
  assert.equal(resolveCanonicalRoutePath("/users/"), "/users-roles");
  assert.equal(getRoutePermission("/ticket-pass"), "bookings:read");
  assert.equal(getRoutePermission("/pass-bookings"), "bookings:read");
  assert.equal(getRouteMetadata("/knowledge")?.label, "Bus Routes & Map");
  assert.equal(getRouteMetadata("/ticket-pass")?.section, "Operations");
  assert.equal(getRouteMetadata("/ticket-pass")?.label, "Pass Bookings");

  // Every permissioned nav item matches an exact authoritative permission in ROLE_CATALOG
  const allCatalogPerms = new Set(Object.values(ROLE_PERMISSIONS_FROM_CATALOG).flat());
  for (const item of NAV_ITEMS) {
    if (item.permission) {
      assert.ok(allCatalogPerms.has(item.permission), `Unknown permission ${item.permission}`);
    }
  }
});

test("Six-role RBAC route-access matrix stays consistent across navigation and direct URLs (H-06)", () => {
  const routes = NAV_ITEMS.map((item) => item.path);
  assert.equal(routes.length, 18);

  const checkAccess = (role, routePath) => {
    const user = { role, permissions: ROLE_PERMISSIONS_FROM_CATALOG[role] };
    const perm = getRoutePermission(routePath);
    return perm ? hasUserPermission(user, perm) : Boolean(user);
  };

  // SYSTEM_OPERATOR must NOT see or access call routes including /live-calls
  assert.equal(checkAccess("SYSTEM_OPERATOR", "/live-calls"), false);
  assert.equal(checkAccess("SYSTEM_OPERATOR", "/call-history"), false);
  assert.equal(checkAccess("SYSTEM_OPERATOR", "/call-transcripts"), false);
  assert.equal(checkAccess("SYSTEM_OPERATOR", "/complaints"), false);
  assert.equal(checkAccess("SYSTEM_OPERATOR", "/query-intelligence"), false);
  assert.equal(checkAccess("SYSTEM_OPERATOR", "/users-roles"), false);
  assert.equal(checkAccess("SYSTEM_OPERATOR", "/audit-logs"), false);
  assert.equal(checkAccess("SYSTEM_OPERATOR", "/health"), true);
  assert.equal(checkAccess("SYSTEM_OPERATOR", "/incidents"), true);

  // COMPLAINT_OFFICER
  assert.equal(checkAccess("COMPLAINT_OFFICER", "/complaints"), true);
  assert.equal(checkAccess("COMPLAINT_OFFICER", "/live-calls"), true);
  assert.equal(checkAccess("COMPLAINT_OFFICER", "/query-intelligence"), false);
  assert.equal(checkAccess("COMPLAINT_OFFICER", "/incidents"), false);
  assert.equal(checkAccess("COMPLAINT_OFFICER", "/health"), false);
  assert.equal(checkAccess("COMPLAINT_OFFICER", "/users-roles"), false);
  assert.equal(checkAccess("COMPLAINT_OFFICER", "/audit-logs"), false);

  // CALL_REVIEWER
  assert.equal(checkAccess("CALL_REVIEWER", "/query-intelligence"), true);
  assert.equal(checkAccess("CALL_REVIEWER", "/live-calls"), true);
  assert.equal(checkAccess("CALL_REVIEWER", "/complaints"), false);
  assert.equal(checkAccess("CALL_REVIEWER", "/incidents"), false);
  assert.equal(checkAccess("CALL_REVIEWER", "/health"), false);
  assert.equal(checkAccess("CALL_REVIEWER", "/users-roles"), false);

  // AUDITOR_READ_ONLY, OPERATIONS_MANAGER, SUPER_ADMIN can view all 18 routes (read-only/role-scoped)
  for (const fullViewer of ["SUPER_ADMIN", "OPERATIONS_MANAGER", "AUDITOR_READ_ONLY"]) {
    for (const r of routes) {
      assert.equal(checkAccess(fullViewer, r), true, `${fullViewer} denied ${r}`);
    }
  }
});

test("App.jsx wraps routes with RequirePermission and all 8 affected pages enforce in-page guards (H-06)", () => {
  const appSrc = fs.readFileSync(path.join(SRC_DIR, "App.jsx"), "utf8");
  assert.match(appSrc, /RequirePermission/);
  assert.match(appSrc, /getRoutePermission\("\/live-calls"\)/);
  assert.match(appSrc, /getRoutePermission\("\/dashboard"\)/);
  assert.match(appSrc, /getRoutePermission\("\/voice-analytics"\)/);

  const reqPermSrc = fs.readFileSync(path.join(SRC_DIR, "components", "ui", "RequirePermission.jsx"), "utf8");
  assert.match(reqPermSrc, /if \(loading\)/);
  assert.match(reqPermSrc, /if \(!user\) return <Navigate to="\/login"|if \(!user\) \{/);
  assert.match(reqPermSrc, /Access Denied/);

  const eightPages = [
    ["pages/DashboardContent.jsx", 'hasPermission("overview:read")'],
    ["pages/LiveCallsContent.jsx", 'hasPermission("calls:read")'],
    ["pages/CallHistoryContent.jsx", 'hasPermission("calls:read")'],
    ["pages/CallTranscriptsContent.jsx", 'hasPermission("calls:read")'],
    ["pages/VoiceAnalyticsContent.jsx", 'hasPermission("analytics:read")'],
    ["components/AdminLandmarks.jsx", 'hasPermission("knowledge:read")'],
    ["pages/TimetableContent.jsx", 'hasPermission("knowledge:read")'],
    ["pages/SystemSettingsContent.jsx", "if (!user)"],
  ];
  for (const [relPath, expectedGuard] of eightPages) {
    const content = fs.readFileSync(path.join(SRC_DIR, relPath), "utf8");
    assert.ok(content.includes(expectedGuard), `${relPath} missing ${expectedGuard}`);
  }

  // M-02: QueryIntelligencePage reload must require query_intelligence:write, not health:read
  const qiSrc = fs.readFileSync(path.join(SRC_DIR, "pages", "QueryIntelligencePage.jsx"), "utf8");
  assert.ok(!qiSrc.includes('hasPermission("health:read")'), "QueryIntelligencePage must not grant reload via health:read");
  assert.match(qiSrc, /canReloadCache\s*=\s*canWrite/);
});
