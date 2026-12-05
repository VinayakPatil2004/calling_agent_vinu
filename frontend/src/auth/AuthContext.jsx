import React, { useCallback, useEffect, useState } from "react";
import {
  adminApi,
  getStoredToken,
  isAbortError,
  purgeLegacyAuthKeys,
  registerUnauthorizedHandler,
  setStoredToken,
} from "../api/client";
import { AuthContext, hasUserPermission, hasUserRole } from "./rbac";

export function AuthProvider({ children }) {
  const [user, setUser] = useState(null);
  const [loading, setLoading] = useState(true);

  const handleUnauthorized = useCallback(() => {
    setStoredToken(null);
    setUser(null);
  }, []);

  useEffect(() => {
    purgeLegacyAuthKeys();
    registerUnauthorizedHandler(handleUnauthorized);
  }, [handleUnauthorized]);

  useEffect(() => {
    const token = getStoredToken();
    if (!token) {
      setLoading(false);
      return;
    }
    const ctrl = new AbortController();
    adminApi
      .me(ctrl.signal)
      .then((profile) => {
        if (!ctrl.signal.aborted) {
          setUser(profile);
        }
      })
      .catch((err) => {
        if (isAbortError(err) || ctrl.signal.aborted) return;
        setStoredToken(null);
        setUser(null);
      })
      .finally(() => {
        if (!ctrl.signal.aborted) {
          setLoading(false);
        }
      });
    return () => ctrl.abort();
  }, []);

  const login = useCallback(async (username, password) => {
    const res = await adminApi.login(username, password);
    if (!res?.access_token) {
      throw new Error("Authentication response missing access token");
    }
    setStoredToken(res.access_token);
    try {
      const me = await adminApi.me();
      setUser(me);
      return me;
    } catch (err) {
      setStoredToken(null);
      setUser(null);
      throw err;
    }
  }, []);

  const logout = useCallback(async () => {
    try {
      await adminApi.logout();
    } catch {
      // Clear local session regardless of network errors during logout
    }
    setStoredToken(null);
    setUser(null);
  }, []);

  const hasRole = useCallback((...roles) => hasUserRole(user, ...roles), [user]);
  const hasPermission = useCallback((perm) => hasUserPermission(user, perm), [user]);

  return (
    <AuthContext.Provider value={{ user, loading, login, logout, hasRole, hasPermission }}>
      {children}
    </AuthContext.Provider>
  );
}
