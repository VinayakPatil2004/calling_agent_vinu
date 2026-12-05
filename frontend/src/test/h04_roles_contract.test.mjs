import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

import { ADMIN_ROLES } from "../auth/rbac.js";
import { getOrderedRoleKeys, normalizeRolesCatalog } from "../utils/rolesContracts.js";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const USERS_ROLES_PATH = path.resolve(__dirname, "..", "pages", "UsersRolesContent.jsx");

test("normalizeRolesCatalog consumes backend rolesRes.matrix dictionary and avoids numeric array keys (H-04)", () => {
  const sampleBackendResponse = {
    roles: [
      { role: "SUPER_ADMIN", label: "Super Administrator", permissions: ["overview:read", "users:write"] },
      { role: "OPERATIONS_MANAGER", label: "Operations Manager", permissions: ["overview:read", "users:read"] },
      { role: "COMPLAINT_OFFICER", label: "Complaint Officer", permissions: ["complaints:write"] },
      { role: "CALL_REVIEWER", label: "Call & Query Reviewer", permissions: ["query_intelligence:write"] },
      { role: "SYSTEM_OPERATOR", label: "System Operator", permissions: ["incidents:write"] },
      { role: "AUDITOR_READ_ONLY", label: "Auditor (Read-Only)", permissions: ["audit_logs:read"] },
    ],
    matrix: {
      SUPER_ADMIN: { role: "SUPER_ADMIN", label: "Super Administrator", permissions: ["overview:read", "users:write"] },
      OPERATIONS_MANAGER: { role: "OPERATIONS_MANAGER", label: "Operations Manager", permissions: ["overview:read", "users:read"] },
      COMPLAINT_OFFICER: { role: "COMPLAINT_OFFICER", label: "Complaint Officer", permissions: ["complaints:write"] },
      CALL_REVIEWER: { role: "CALL_REVIEWER", label: "Call & Query Reviewer", permissions: ["query_intelligence:write"] },
      SYSTEM_OPERATOR: { role: "SYSTEM_OPERATOR", label: "System Operator", permissions: ["incidents:write"] },
      AUDITOR_READ_ONLY: { role: "AUDITOR_READ_ONLY", label: "Auditor (Read-Only)", permissions: ["audit_logs:read"] },
    },
    current_role: "AUDITOR_READ_ONLY",
  };

  const catalog = normalizeRolesCatalog(sampleBackendResponse);
  const keys = getOrderedRoleKeys(catalog, ADMIN_ROLES);
  assert.deepEqual(keys, ADMIN_ROLES);
  assert.equal(keys.includes("0"), false);
  assert.deepEqual(catalog.SUPER_ADMIN.permissions, ["overview:read", "users:write"]);
  assert.equal(catalog.AUDITOR_READ_ONLY.label, "Auditor (Read-Only)");

  // Fallback array normalization (no numeric keys) if matrix omitted
  const arrayOnly = normalizeRolesCatalog({
    roles: [
      { role: "SUPER_ADMIN", permissions: ["users:write"] },
      { role: "AUDITOR_READ_ONLY", permissions: ["audit_logs:read"] },
    ],
  });
  assert.deepEqual(Object.keys(arrayOnly), ["SUPER_ADMIN", "AUDITOR_READ_ONLY"]);
  assert.deepEqual(normalizeRolesCatalog(null), {});
  assert.deepEqual(getOrderedRoleKeys({}, ADMIN_ROLES), ADMIN_ROLES);
});

test("UsersRolesContent.jsx uses normalizeRolesCatalog and enforces users:read / users:write checks (H-04)", () => {
  const src = fs.readFileSync(USERS_ROLES_PATH, "utf8");
  assert.match(src, /normalizeRolesCatalog\(rolesRes\)/);
  assert.match(src, /getOrderedRoleKeys\(rolesCatalog, ADMIN_ROLES\)/);
  assert.match(src, /hasPermission\("users:read"\)/);
  assert.match(src, /hasPermission\("users:write"\)/);
});
