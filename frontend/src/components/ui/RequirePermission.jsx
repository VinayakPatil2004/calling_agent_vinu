import React from "react";
import { Navigate, useLocation } from "react-router-dom";
import { useAuth } from "../../auth/rbac";
import { ErrorBanner, LoadingState } from "./ConsolePrimitives";

export function RequirePermission({ permission = null, children }) {
  const { user, loading, hasPermission } = useAuth();
  const location = useLocation();

  if (loading) {
    return (
      <div className="p-4 sm:p-6">
        <LoadingState label="Verifying administrator session…" rows={4} />
      </div>
    );
  }

  if (!user) {
    return <Navigate to="/login" state={{ from: location.pathname }} replace />;
  }

  if (permission && !hasPermission(permission)) {
    return (
      <div className="p-4 sm:p-6 max-w-4xl mx-auto">
        <ErrorBanner
          message={`Access Denied: Your role (${user.role || "UNKNOWN"}) does not include ${permission} permission.`}
        />
      </div>
    );
  }

  return children;
}

export default RequirePermission;
