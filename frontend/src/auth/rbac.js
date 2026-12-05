import { createContext, useContext } from "react";

export const AuthContext = createContext(null);

export const ADMIN_ROLES = [
  "SUPER_ADMIN",
  "OPERATIONS_MANAGER",
  "COMPLAINT_OFFICER",
  "CALL_REVIEWER",
  "SYSTEM_OPERATOR",
  "AUDITOR_READ_ONLY",
];

export function hasUserPermission(user, perm) {
  if (!user || !perm) return false;
  const perms = user.permissions || user.role_info?.permissions || [];
  return Array.isArray(perms) && perms.includes(perm);
}

export function hasUserRole(user, ...roles) {
  if (!user) return false;
  return roles.includes(user.role);
}

export function useAuth() {
  const ctx = useContext(AuthContext);
  if (!ctx) throw new Error("useAuth must be used inside AuthProvider");
  return ctx;
}
