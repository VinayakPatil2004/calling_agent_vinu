/**
 * Contract helper for GET /api/admin/users/roles ({ roles, matrix, current_role }).
 */

export function normalizeRolesCatalog(rolesRes) {
  if (!rolesRes || typeof rolesRes !== "object" || Array.isArray(rolesRes)) {
    return {};
  }
  if (rolesRes.matrix && typeof rolesRes.matrix === "object" && !Array.isArray(rolesRes.matrix)) {
    return rolesRes.matrix;
  }
  if (Array.isArray(rolesRes.roles)) {
    const map = {};
    for (const entry of rolesRes.roles) {
      if (entry && typeof entry === "object" && typeof entry.role === "string" && entry.role.trim()) {
        map[entry.role.trim()] = entry;
      }
    }
    return map;
  }
  return {};
}

export function getOrderedRoleKeys(rolesCatalog, fallbackRoles = []) {
  if (!rolesCatalog || typeof rolesCatalog !== "object" || Array.isArray(rolesCatalog)) {
    return fallbackRoles;
  }
  const keys = Object.keys(rolesCatalog);
  if (keys.length === 0) return fallbackRoles;
  const preferred = fallbackRoles.filter((r) => keys.includes(r));
  const extra = keys.filter((k) => !preferred.includes(k));
  return [...preferred, ...extra];
}
