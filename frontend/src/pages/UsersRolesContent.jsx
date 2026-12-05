import React, { useCallback, useEffect, useState } from "react";
import { Edit3, Plus, Shield, UserCheck, UserX } from "lucide-react";
import { adminApi, isAbortError } from "../api/client";
import { ADMIN_ROLES, useAuth } from "../auth/rbac";
import { useLatestRequest } from "../hooks/useLatestRequest";
import { getOrderedRoleKeys, normalizeRolesCatalog } from "../utils/rolesContracts";
import { KpiCard } from "../components/ui/KpiCard";
import { AccessibleModal } from "../components/ui/Modal";
import { ConfirmDialog } from "../components/ui/ConfirmDialog";
import {
  EmptyState,
  ErrorBanner,
  LoadingState,
  PageHeader,
  StatusBadge,
} from "../components/ui/ConsolePrimitives";

const EMPTY_CREATE_FORM = {
  username: "",
  full_name: "",
  email: "",
  role: "COMPLAINT_OFFICER",
  password: "",
  is_active: true,
};

export function UsersRolesContent() {
  const { user: currentUser, hasPermission } = useAuth();
  const canRead = hasPermission("users:read");
  const canWrite = hasPermission("users:write");
  const { next, isLatest } = useLatestRequest();

  const [users, setUsers] = useState([]);
  const [rolesCatalog, setRolesCatalog] = useState({});
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [actionMsg, setActionMsg] = useState("");

  const [createOpen, setCreateOpen] = useState(false);
  const [createForm, setCreateForm] = useState(EMPTY_CREATE_FORM);
  const [createBusy, setCreateBusy] = useState(false);
  const [createError, setCreateError] = useState("");

  const [editingUser, setEditingUser] = useState(null);
  const [editForm, setEditForm] = useState({
    full_name: "",
    email: "",
    role: "COMPLAINT_OFFICER",
    is_active: true,
    password: "",
  });
  const [editBusy, setEditBusy] = useState(false);
  const [editError, setEditError] = useState("");

  const [confirmToggleUser, setConfirmToggleUser] = useState(null);
  const [toggleBusy, setToggleBusy] = useState(false);

  const load = useCallback(async () => {
    if (!canRead) {
      setLoading(false);
      return;
    }
    const { seq, signal } = next();
    setLoading(true);
    setError("");
    try {
      const [usersRes, rolesRes] = await Promise.all([
        adminApi.listUsers({}, signal),
        adminApi.getRolesCatalog(signal).catch(() => ({})),
      ]);
      if (!isLatest(seq)) return;
      setUsers(Array.isArray(usersRes?.items) ? usersRes.items : []);
      setRolesCatalog(normalizeRolesCatalog(rolesRes));
    } catch (err) {
      if (isAbortError(err) || !isLatest(seq)) return;
      setError(err instanceof Error ? err.message : "Failed to load admin users and roles");
    } finally {
      if (isLatest(seq)) setLoading(false);
    }
  }, [canRead, next, isLatest]);

  useEffect(() => {
    load();
  }, [load]);

  const handleCreate = async (e) => {
    e.preventDefault();
    setCreateError("");
    if (createForm.username.trim().length < 3) {
      setCreateError("Username must be at least 3 characters.");
      return;
    }
    if (createForm.password.length < 8) {
      setCreateError("Password must be at least 8 characters.");
      return;
    }
    setCreateBusy(true);
    try {
      await adminApi.createUser({
        username: createForm.username.trim(),
        full_name: createForm.full_name.trim(),
        email: createForm.email.trim() || null,
        role: createForm.role,
        password: createForm.password,
        is_active: Boolean(createForm.is_active),
      });
      setCreateOpen(false);
      setCreateForm(EMPTY_CREATE_FORM);
      setActionMsg(`Created admin account "${createForm.username.trim()}".`);
      load();
    } catch (err) {
      setCreateError(err instanceof Error ? err.message : "Failed to create admin user");
    } finally {
      setCreateBusy(false);
    }
  };

  const openEdit = (u) => {
    setEditingUser(u);
    setEditError("");
    setEditForm({
      full_name: u.full_name || "",
      email: u.email || "",
      role: u.role || "COMPLAINT_OFFICER",
      is_active: Boolean(u.is_active),
      password: "",
    });
  };

  const handleEditSubmit = async (e) => {
    e.preventDefault();
    if (!editingUser) return;
    setEditError("");
    if (editForm.password && editForm.password.length < 8) {
      setEditError("New password must be at least 8 characters.");
      return;
    }
    setEditBusy(true);
    try {
      const payload = {
        full_name: editForm.full_name.trim(),
        email: editForm.email.trim() || null,
        role: editForm.role,
        is_active: Boolean(editForm.is_active),
      };
      if (editForm.password) {
        payload.password = editForm.password;
      }
      await adminApi.updateUser(editingUser.user_id, payload);
      setActionMsg(`Updated user "${editingUser.username}".`);
      setEditingUser(null);
      load();
    } catch (err) {
      setEditError(err instanceof Error ? err.message : "Failed to update admin user");
    } finally {
      setEditBusy(false);
    }
  };

  const executeToggleActive = async () => {
    if (!confirmToggleUser) return;
    setToggleBusy(true);
    setError("");
    try {
      const nextState = !confirmToggleUser.is_active;
      await adminApi.updateUser(confirmToggleUser.user_id, { is_active: nextState });
      setActionMsg(
        `${nextState ? "Activated" : "Deactivated"} account "${confirmToggleUser.username}".`
      );
      setConfirmToggleUser(null);
      load();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to update user active state");
      setConfirmToggleUser(null);
    } finally {
      setToggleBusy(false);
    }
  };

  if (!canRead) {
    return (
      <div className="p-4 sm:p-6">
        <ErrorBanner message="Access Denied: Your role does not include users:read permission." />
      </div>
    );
  }

  const activeCount = users.filter((u) => u.is_active).length;
  const inactiveCount = users.length - activeCount;
  const roleKeys = getOrderedRoleKeys(rolesCatalog, ADMIN_ROLES);

  return (
    <div className="p-4 sm:p-6 space-y-5 max-w-[1440px] mx-auto">
      <PageHeader
        title="Users & Role-Based Access"
        subtitle="Real admin accounts and 6-role permission boundaries enforced by /api/admin/users."
        actions={
          canWrite && (
            <button
              type="button"
              onClick={() => {
                setCreateError("");
                setCreateForm(EMPTY_CREATE_FORM);
                setCreateOpen(true);
              }}
              className="inline-flex items-center gap-2 px-4 py-2 rounded-lg text-[13px] font-semibold text-white focus-ring btn-press"
              style={{ background: "var(--color-accent)" }}
            >
              <Plus className="size-4" />
              Create Admin User
            </button>
          )
        }
      />

      {actionMsg && (
        <div
          role="status"
          className="p-3 rounded-lg text-[13px] font-medium flex items-center justify-between gap-3"
          style={{
            background: "var(--color-success-subtle)",
            color: "var(--color-success)",
            border: "1px solid rgba(30, 122, 86, 0.25)",
          }}
        >
          <span>{actionMsg}</span>
          <button
            type="button"
            onClick={() => setActionMsg("")}
            className="text-[12px] underline focus-ring"
          >
            Dismiss
          </button>
        </div>
      )}

      <ErrorBanner message={error} onRetry={load} />

      <div className="grid grid-cols-1 sm:grid-cols-3 gap-4">
        <KpiCard label="Total Admin Accounts" value={users.length} icon={Shield} tone="accent" />
        <KpiCard label="Active Accounts" value={activeCount} icon={UserCheck} tone="success" />
        <KpiCard
          label="Disabled Accounts"
          value={inactiveCount}
          icon={UserX}
          tone={inactiveCount > 0 ? "warning" : "neutral"}
        />
      </div>

      {loading ? (
        <LoadingState label="Loading admin users…" rows={5} />
      ) : users.length === 0 ? (
        <EmptyState
          title="No admin users found"
          description="No admin operator accounts were returned by /api/admin/users."
        />
      ) : (
        <div className="card p-0 overflow-hidden">
          <div className="px-4 py-3 border-b flex items-center justify-between" style={{ borderColor: "var(--color-border)" }}>
            <h3 className="text-[14px] font-bold" style={{ color: "var(--color-text-primary)" }}>
              Operator Directory ({users.length})
            </h3>
            <span className="text-[12px]" style={{ color: "var(--color-text-muted)" }}>
              {canWrite ? "SUPER_ADMIN write access active" : "Read-only view"}
            </span>
          </div>
          <div className="table-scroll">
            <table className="data-table">
              <thead>
                <tr>
                  <th scope="col">Username</th>
                  <th scope="col">Full Name</th>
                  <th scope="col">Email</th>
                  <th scope="col">Role</th>
                  <th scope="col">Status</th>
                  <th scope="col">Last Login</th>
                  {canWrite && <th scope="col">Actions</th>}
                </tr>
              </thead>
              <tbody>
                {users.map((u) => {
                  const isSelf = currentUser?.user_id === u.user_id;
                  return (
                    <tr key={u.user_id}>
                      <td className="font-mono text-[12.5px] font-semibold">
                        {u.username}
                        {isSelf && (
                          <span className="ml-2 text-[10px] px-1.5 py-0.5 rounded bg-slate-100 text-slate-700">
                            YOU
                          </span>
                        )}
                      </td>
                      <td>{u.full_name}</td>
                      <td className="text-[12.5px]" style={{ color: "var(--color-text-secondary)" }}>
                        {u.email || "—"}
                      </td>
                      <td>
                        <StatusBadge value={u.role} />
                      </td>
                      <td>
                        <StatusBadge value={u.is_active ? "ACTIVE" : "INACTIVE"} />
                      </td>
                      <td className="font-mono text-[12px]" style={{ color: "var(--color-text-muted)" }}>
                        {u.last_login_at ? new Date(u.last_login_at).toLocaleString() : "Never"}
                      </td>
                      {canWrite && (
                        <td>
                          <div className="flex items-center gap-2">
                            <button
                              type="button"
                              onClick={() => openEdit(u)}
                              className="inline-flex items-center gap-1 px-2.5 py-1 rounded border text-[12px] font-semibold bg-white focus-ring"
                              style={{ borderColor: "var(--color-border-strong)" }}
                            >
                              <Edit3 className="size-3.5" />
                              Edit
                            </button>
                            <button
                              type="button"
                              disabled={isSelf && u.is_active}
                              title={isSelf && u.is_active ? "Cannot deactivate your own active session" : undefined}
                              onClick={() => setConfirmToggleUser(u)}
                              className="px-2.5 py-1 rounded border text-[12px] font-semibold bg-white focus-ring disabled:opacity-45"
                              style={{
                                borderColor: u.is_active ? "rgba(200,75,75,0.35)" : "rgba(30,122,86,0.35)",
                                color: u.is_active ? "var(--color-danger)" : "var(--color-success)",
                              }}
                            >
                              {u.is_active ? "Deactivate" : "Reactivate"}
                            </button>
                          </div>
                        </td>
                      )}
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        </div>
      )}

      {/* 6-Role Permission Matrix */}
      <div className="card p-0 overflow-hidden">
        <div className="px-4 py-3 border-b" style={{ borderColor: "var(--color-border)" }}>
          <h3 className="text-[14px] font-bold" style={{ color: "var(--color-text-primary)" }}>
            Six-Role RBAC Matrix (Live Server Catalog)
          </h3>
        </div>
        <div className="p-4 grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-3">
          {roleKeys.map((roleKey) => {
            const info = rolesCatalog[roleKey];
            const perms = Array.isArray(info?.permissions) ? info.permissions : [];
            return (
              <div
                key={roleKey}
                className="p-3.5 rounded-lg border"
                style={{ borderColor: "var(--color-border)", background: "var(--color-surface-subtle)" }}
              >
                <div className="flex items-center justify-between gap-2 mb-1">
                  <span className="font-mono text-[12.5px] font-bold" style={{ color: "var(--color-accent)" }}>
                    {roleKey}
                  </span>
                  {info?.label && (
                    <span className="text-[11px] font-medium" style={{ color: "var(--color-text-muted)" }}>
                      {info.label}
                    </span>
                  )}
                </div>
                <p className="text-[12px] mb-2" style={{ color: "var(--color-text-secondary)" }}>
                  {info?.description || "Backend-enforced role scope."}
                </p>
                {perms.length > 0 && (
                  <div className="flex flex-wrap gap-1">
                    {perms.map((p) => (
                      <span
                        key={p}
                        className="font-mono text-[10.5px] px-1.5 py-0.5 rounded bg-white border"
                        style={{ borderColor: "var(--color-border)" }}
                      >
                        {p}
                      </span>
                    ))}
                  </div>
                )}
              </div>
            );
          })}
        </div>
      </div>

      {/* Create User Modal */}
      <AccessibleModal
        open={createOpen}
        onClose={() => setCreateOpen(false)}
        title="Create Admin Operator"
        subtitle="Creates a backend-authenticated operator account."
        busy={createBusy}
        hasUnsavedChanges={Boolean(createForm.username || createForm.full_name || createForm.password)}
        footer={
          <>
            <button
              type="button"
              disabled={createBusy}
              onClick={() => setCreateOpen(false)}
              className="px-3.5 py-2 rounded-md text-[13px] font-semibold border bg-white focus-ring"
              style={{ borderColor: "var(--color-border-strong)" }}
            >
              Cancel
            </button>
            <button
              type="submit"
              form="create-user-form"
              disabled={createBusy}
              className="px-4 py-2 rounded-md text-[13px] font-semibold text-white focus-ring disabled:opacity-60"
              style={{ background: "var(--color-accent)" }}
            >
              {createBusy ? "Creating…" : "Create User"}
            </button>
          </>
        }
      >
        <form id="create-user-form" onSubmit={handleCreate} className="space-y-3.5">
          {createError && <ErrorBanner message={createError} />}
          <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
            <div>
              <label htmlFor="cu-username" className="block text-[12px] font-semibold mb-1">
                Username *
              </label>
              <input
                id="cu-username"
                required
                minLength={3}
                maxLength={64}
                value={createForm.username}
                onChange={(e) => setCreateForm((s) => ({ ...s, username: e.target.value }))}
                className="w-full px-3 py-2 rounded-md border text-[13px] focus-ring"
                style={{ borderColor: "var(--color-border-strong)" }}
              />
            </div>
            <div>
              <label htmlFor="cu-fullname" className="block text-[12px] font-semibold mb-1">
                Full Name *
              </label>
              <input
                id="cu-fullname"
                required
                minLength={2}
                value={createForm.full_name}
                onChange={(e) => setCreateForm((s) => ({ ...s, full_name: e.target.value }))}
                className="w-full px-3 py-2 rounded-md border text-[13px] focus-ring"
                style={{ borderColor: "var(--color-border-strong)" }}
              />
            </div>
          </div>
          <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
            <div>
              <label htmlFor="cu-email" className="block text-[12px] font-semibold mb-1">
                Email
              </label>
              <input
                id="cu-email"
                type="email"
                value={createForm.email}
                onChange={(e) => setCreateForm((s) => ({ ...s, email: e.target.value }))}
                className="w-full px-3 py-2 rounded-md border text-[13px] focus-ring"
                style={{ borderColor: "var(--color-border-strong)" }}
              />
            </div>
            <div>
              <label htmlFor="cu-role" className="block text-[12px] font-semibold mb-1">
                Role *
              </label>
              <select
                id="cu-role"
                value={createForm.role}
                onChange={(e) => setCreateForm((s) => ({ ...s, role: e.target.value }))}
                className="w-full px-3 py-2 rounded-md border text-[13px] bg-white focus-ring"
                style={{ borderColor: "var(--color-border-strong)" }}
              >
                {ADMIN_ROLES.map((r) => (
                  <option key={r} value={r}>
                    {r}
                  </option>
                ))}
              </select>
            </div>
          </div>
          <div>
            <label htmlFor="cu-password" className="block text-[12px] font-semibold mb-1">
              Initial Password (min 8 characters) *
            </label>
            <input
              id="cu-password"
              type="password"
              required
              minLength={8}
              value={createForm.password}
              onChange={(e) => setCreateForm((s) => ({ ...s, password: e.target.value }))}
              className="w-full px-3 py-2 rounded-md border text-[13px] focus-ring"
              style={{ borderColor: "var(--color-border-strong)" }}
            />
          </div>
        </form>
      </AccessibleModal>

      {/* Edit User Modal */}
      <AccessibleModal
        open={Boolean(editingUser)}
        onClose={() => setEditingUser(null)}
        title={editingUser ? `Edit User: ${editingUser.username}` : "Edit User"}
        busy={editBusy}
        footer={
          <>
            <button
              type="button"
              disabled={editBusy}
              onClick={() => setEditingUser(null)}
              className="px-3.5 py-2 rounded-md text-[13px] font-semibold border bg-white focus-ring"
              style={{ borderColor: "var(--color-border-strong)" }}
            >
              Cancel
            </button>
            <button
              type="submit"
              form="edit-user-form"
              disabled={editBusy}
              className="px-4 py-2 rounded-md text-[13px] font-semibold text-white focus-ring disabled:opacity-60"
              style={{ background: "var(--color-accent)" }}
            >
              {editBusy ? "Saving…" : "Save Changes"}
            </button>
          </>
        }
      >
        <form id="edit-user-form" onSubmit={handleEditSubmit} className="space-y-3.5">
          {editError && <ErrorBanner message={editError} />}
          <div>
            <label htmlFor="eu-fullname" className="block text-[12px] font-semibold mb-1">
              Full Name *
            </label>
            <input
              id="eu-fullname"
              required
              value={editForm.full_name}
              onChange={(e) => setEditForm((s) => ({ ...s, full_name: e.target.value }))}
              className="w-full px-3 py-2 rounded-md border text-[13px] focus-ring"
              style={{ borderColor: "var(--color-border-strong)" }}
            />
          </div>
          <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
            <div>
              <label htmlFor="eu-email" className="block text-[12px] font-semibold mb-1">
                Email
              </label>
              <input
                id="eu-email"
                type="email"
                value={editForm.email}
                onChange={(e) => setEditForm((s) => ({ ...s, email: e.target.value }))}
                className="w-full px-3 py-2 rounded-md border text-[13px] focus-ring"
                style={{ borderColor: "var(--color-border-strong)" }}
              />
            </div>
            <div>
              <label htmlFor="eu-role" className="block text-[12px] font-semibold mb-1">
                Role *
              </label>
              <select
                id="eu-role"
                value={editForm.role}
                onChange={(e) => setEditForm((s) => ({ ...s, role: e.target.value }))}
                className="w-full px-3 py-2 rounded-md border text-[13px] bg-white focus-ring"
                style={{ borderColor: "var(--color-border-strong)" }}
              >
                {ADMIN_ROLES.map((r) => (
                  <option key={r} value={r}>
                    {r}
                  </option>
                ))}
              </select>
            </div>
          </div>
          <div>
            <label htmlFor="eu-password" className="block text-[12px] font-semibold mb-1">
              Reset Password (leave blank to keep unchanged)
            </label>
            <input
              id="eu-password"
              type="password"
              minLength={8}
              value={editForm.password}
              onChange={(e) => setEditForm((s) => ({ ...s, password: e.target.value }))}
              className="w-full px-3 py-2 rounded-md border text-[13px] focus-ring"
              style={{ borderColor: "var(--color-border-strong)" }}
            />
          </div>
          <label className="flex items-center gap-2 text-[13px]">
            <input
              type="checkbox"
              checked={editForm.is_active}
              onChange={(e) => setEditForm((s) => ({ ...s, is_active: e.target.checked }))}
            />
            Account active
          </label>
        </form>
      </AccessibleModal>

      <ConfirmDialog
        open={Boolean(confirmToggleUser)}
        title={confirmToggleUser?.is_active ? "Deactivate Admin User" : "Reactivate Admin User"}
        message={
          confirmToggleUser?.is_active
            ? `Deactivate "${confirmToggleUser.username}"? Active API tokens and login access for this operator will stop.`
            : `Reactivate "${confirmToggleUser?.username}" and restore login access under role ${confirmToggleUser?.role}?`
        }
        confirmLabel={confirmToggleUser?.is_active ? "Deactivate" : "Reactivate"}
        danger={Boolean(confirmToggleUser?.is_active)}
        busy={toggleBusy}
        onConfirm={executeToggleActive}
        onCancel={() => setConfirmToggleUser(null)}
      />
    </div>
  );
}
export default UsersRolesContent;
