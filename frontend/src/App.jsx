import React, { Suspense, lazy, useEffect, useMemo, useRef, useState } from "react";
import {
  BrowserRouter,
  Navigate,
  NavLink,
  Route,
  Routes,
  useLocation,
  useNavigate,
} from "react-router-dom";
import { ArrowRight, LogOut, Menu, Search, X } from "lucide-react";
import { AuthProvider } from "./auth/AuthContext";
import { useAuth } from "./auth/rbac";
import { assetUrl } from "./api/client";
import { NAV_ITEMS, getRouteMetadata, getRoutePermission } from "./data/navConfig";
import { LoadingState } from "./components/ui/ConsolePrimitives";
import { ErrorBoundary } from "./components/ui/ErrorBoundary";
import { RequirePermission } from "./components/ui/RequirePermission";
import LoginPage from "./pages/LoginPage";
const DashboardContent = lazy(() => import("./pages/DashboardContent"));
const LiveCallsContent = lazy(() => import("./pages/LiveCallsContent"));
const CallHistoryContent = lazy(() => import("./pages/CallHistoryContent"));
const CallTranscriptsContent = lazy(() => import("./pages/CallTranscriptsContent"));
const ComplaintsPage = lazy(() => import("./pages/ComplaintsPage"));
const QueryIntelligencePage = lazy(() => import("./pages/QueryIntelligencePage"));
const VoiceAnalyticsContent = lazy(() => import("./pages/VoiceAnalyticsContent"));
const AdminLandmarks = lazy(() =>
  import("./components/AdminLandmarks").then((m) => ({ default: m.AdminLandmarks }))
);
const TimetableContent = lazy(() => import("./pages/TimetableContent"));
const SystemHealthPage = lazy(() => import("./pages/SystemHealthPage"));
const IncidentsPage = lazy(() => import("./pages/IncidentsPage"));
const UsersRolesContent = lazy(() => import("./pages/UsersRolesContent"));
const AuditLogsPage = lazy(() => import("./pages/AuditLogsPage"));
const SystemSettingsContent = lazy(() => import("./pages/SystemSettingsContent"));
const DigitalTicketsContent = lazy(() => import("./pages/DigitalTicketsContent"));
const PassBookingsPage = lazy(() => import("./pages/PassBookingsPage"));
const FollowUpsContent = lazy(() => import("./pages/FollowUpsContent"));
const CallScriptsContent = lazy(() => import("./pages/CallScriptsContent"));

const NAV_SECTIONS = [
  "Operations",
  "Intelligence",
  "Reliability",
  "Governance",
  "Unbacked Modules",
];

function getInitials(name, username) {
  const src = String(name || username || "A").trim();
  const parts = src.split(/\s+/).filter(Boolean);
  if (parts.length >= 2) {
    return `${parts[0][0]}${parts[1][0]}`.toUpperCase();
  }
  return src.slice(0, 2).toUpperCase();
}

function AdminShell() {
  const { user, logout, hasPermission } = useAuth();
  const [sidebarOpen, setSidebarOpen] = useState(false);
  const [globalSearch, setGlobalSearch] = useState("");
  const [searchFocused, setSearchFocused] = useState(false);
  const mainRef = useRef(null);
  const location = useLocation();
  const navigate = useNavigate();

  const visibleNavItems = useMemo(
    () =>
      NAV_ITEMS.filter((item) =>
        item.permission ? hasPermission(item.permission) : true
      ),
    [hasPermission]
  );

  const currentPath = location.pathname.replace(/\/+$/, "") || "/dashboard";
  const matchedNav = getRouteMetadata(currentPath);
  const activeItem =
    (matchedNav && visibleNavItems.find((item) => item.path === matchedNav.path)) ||
    matchedNav ||
    visibleNavItems[0] ||
    NAV_ITEMS[0];

  const filteredQuickItems = useMemo(() => {
    const q = globalSearch.trim().toLowerCase();
    if (!q) return visibleNavItems.slice(0, 6);
    return visibleNavItems.filter(
      (i) =>
        i.label.toLowerCase().includes(q) ||
        i.section.toLowerCase().includes(q) ||
        i.path.toLowerCase().includes(q)
    );
  }, [globalSearch, visibleNavItems]);

  useEffect(() => {
    mainRef.current?.scrollTo({ top: 0 });
    setSearchFocused(false);
    setSidebarOpen(false);
  }, [currentPath]);

  useEffect(() => {
    const onKeyDown = (e) => {
      if (e.key === "Escape") {
        setSearchFocused(false);
        setSidebarOpen(false);
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, []);

  const handleSignOut = async () => {
    await logout();
    navigate("/login", { replace: true });
  };

  return (
    <div
      className="h-screen w-full flex overflow-hidden"
      style={{
        background: "var(--color-surface)",
        color: "var(--color-text-primary)",
        fontFamily: "var(--font-sans)",
      }}
    >
      <a
        href="#main-content"
        className="sr-only focus:not-sr-only focus:fixed focus:top-2 focus:left-2 focus:z-50 focus:px-3 focus:py-2 focus:rounded-md focus:bg-white focus:text-sm focus:font-bold focus-ring"
      >
        Skip to main content
      </a>

      {sidebarOpen && (
        <button
          type="button"
          aria-label="Close navigation"
          className="fixed inset-0 z-20 bg-black/30 md:hidden"
          onClick={() => setSidebarOpen(false)}
        />
      )}

      {/* Sidebar */}
      <aside
        aria-label="Primary navigation"
        className={`fixed inset-y-0 left-0 z-30 flex h-screen w-64 shrink-0 flex-col transition-transform duration-200 md:static md:translate-x-0 ${
          sidebarOpen ? "translate-x-0" : "-translate-x-full"
        }`}
        style={{
          background: "var(--color-surface-sidebar)",
          borderRight: "1px solid var(--color-border-sidebar)",
        }}
      >
        <div
          className="flex h-16 items-center px-5 shrink-0"
          style={{ borderBottom: "1px solid var(--color-border-sidebar)" }}
        >
          <div className="flex items-center gap-3 min-w-0">
            <img
              src={assetUrl("citilinc-logo.png")}
              alt="Nashik Citilinc"
              className="size-9 shrink-0 rounded-full object-cover bg-white ring-1 ring-white/20"
            />
            <div className="min-w-0">
              <div className="text-[15px] font-bold tracking-tight text-white leading-tight truncate">
                CityLinc Admin
              </div>
              <div
                className="text-[11px] font-medium leading-tight truncate"
                style={{ color: "rgba(255,255,255,0.78)" }}
              >
                NMSCDCL Operations
              </div>
            </div>
          </div>
        </div>

        <nav className="flex-1 overflow-y-auto py-3 px-3 space-y-3">
          {NAV_SECTIONS.map((sectionName) => {
            const sectionItems = visibleNavItems.filter(
              (item) => item.section === sectionName
            );
            if (sectionItems.length === 0) return null;
            return (
              <div key={sectionName} className="space-y-0.5">
                <div
                  className="px-2.5 pt-1 pb-1 text-[10.5px] font-bold uppercase tracking-wider"
                  style={{ color: "rgba(255,255,255,0.74)" }}
                >
                  {sectionName}
                </div>
                {sectionItems.map((item) => {
                  const isActive =
                    activeItem.path === item.path && currentPath !== "/";
                  return (
                    <NavLink
                      key={item.path}
                      to={item.path}
                      className={`w-full flex items-center justify-between gap-2 px-3 py-2 rounded-md text-[13px] transition-theme relative ${
                        isActive ? "font-bold" : "font-medium"
                      }`}
                      style={{
                        background: isActive
                          ? "var(--color-surface-sidebar-active)"
                          : "transparent",
                        color: isActive
                          ? "var(--color-text-sidebar-active)"
                          : "var(--color-text-sidebar)",
                      }}
                      onClick={() => setSidebarOpen(false)}
                    >
                      {isActive && (
                        <span
                          className="absolute left-0 top-1/2 -translate-y-1/2 w-[3px] h-4 rounded-r-full"
                          style={{ background: "var(--color-coral)" }}
                        />
                      )}
                      <span className="flex items-center gap-2.5 min-w-0">
                        <item.icon
                          className="size-4 shrink-0"
                          style={{
                            opacity: isActive ? 1 : 0.72,
                            color: isActive ? "var(--color-coral)" : "inherit",
                          }}
                        />
                        <span className="truncate">{item.label}</span>
                      </span>
                      {item.statusTag && (
                        <span
                          className="text-[9px] font-mono px-1.5 py-0.5 rounded shrink-0"
                          style={{
                            background: "rgba(255,255,255,0.08)",
                            color: "rgba(255,255,255,0.68)",
                          }}
                        >
                          OFF
                        </span>
                      )}
                    </NavLink>
                  );
                })}
              </div>
            );
          })}
        </nav>

        <div
          className="p-3 shrink-0"
          style={{ borderTop: "1px solid var(--color-border-sidebar)" }}
        >
          <div
            className="rounded-md p-2.5 flex items-center justify-between"
            style={{
              background: "rgba(255,255,255,0.04)",
              border: "1px solid var(--color-border-sidebar)",
            }}
          >
            <div className="flex items-center gap-2">
              <span className="size-1.5 rounded-full bg-emerald-400" />
              <span
                className="text-[11px] font-medium"
                style={{ color: "var(--color-text-sidebar)" }}
              >
                0253-2570000
              </span>
            </div>
            <span
              className="text-[10px] font-mono px-1.5 py-0.5 rounded"
              style={{
                color: "rgba(255,255,255,0.78)",
                background: "rgba(255,255,255,0.06)",
              }}
            >
              RBAC
            </span>
          </div>
        </div>
      </aside>

      {/* Main Content */}
      <div className="flex h-screen min-w-0 flex-1 flex-col overflow-hidden relative">
        <header
          className="sticky top-0 z-20 flex h-16 shrink-0 items-center justify-between gap-4 px-4 sm:px-6"
          style={{
            background: "var(--color-surface-card)",
            borderBottom: "1px solid var(--color-border)",
          }}
        >
          <div className="flex min-w-0 items-center gap-3">
            <button
              type="button"
              aria-label="Open navigation"
              className="p-2 rounded-md md:hidden transition-theme focus-ring"
              style={{ color: "var(--color-text-secondary)" }}
              onClick={() => setSidebarOpen(true)}
            >
              <Menu className="size-5" />
            </button>
            <div className="flex items-baseline gap-2.5 min-w-0">
              <h1
                className="text-[17px] font-bold tracking-tight truncate"
                style={{ color: "var(--color-text-primary)" }}
              >
                {activeItem.label}
              </h1>
              <span
                className="hidden lg:inline-block text-[12px] font-medium truncate"
                style={{ color: "var(--color-text-muted)" }}
              >
                · Nashik CityLinc Helpline Operations
              </span>
            </div>
          </div>

          <div className="relative hidden md:block w-64 lg:w-80 z-30">
            <Search
              className="absolute left-3 top-1/2 -translate-y-1/2 size-4 pointer-events-none"
              style={{ color: "var(--color-text-muted)" }}
            />
            <input
              type="text"
              aria-label="Jump to console page"
              value={globalSearch}
              onFocus={() => setSearchFocused(true)}
              onChange={(e) => {
                setGlobalSearch(e.target.value);
                setSearchFocused(true);
              }}
              onKeyDown={(e) => {
                if (e.key === "Enter" && filteredQuickItems.length > 0) {
                  navigate(filteredQuickItems[0].path);
                  setGlobalSearch("");
                  setSearchFocused(false);
                }
              }}
              placeholder="Jump to page or module…"
              className="w-full pl-9 pr-8 py-2 rounded-lg text-[13px] font-medium placeholder:text-neutral-400 focus:outline-none focus-ring transition-theme"
              style={{
                border: "1px solid var(--color-border)",
                background: "var(--color-surface-inset)",
                color: "var(--color-text-primary)",
              }}
            />
            {globalSearch && (
              <button
                type="button"
                aria-label="Clear search"
                onClick={() => setGlobalSearch("")}
                className="absolute right-2.5 top-1/2 -translate-y-1/2 p-0.5 rounded hover:bg-neutral-200/60"
                style={{ color: "var(--color-text-muted)" }}
              >
                <X className="size-3.5" />
              </button>
            )}
            {searchFocused && (
              <div
                className="absolute left-0 right-0 mt-1.5 rounded-lg overflow-hidden py-1 z-40"
                style={{
                  background: "var(--color-surface-card)",
                  border: "1px solid var(--color-border)",
                  boxShadow: "0 12px 32px -6px rgba(15,23,42,0.14)",
                }}
              >
                <div
                  className="px-3 py-1.5 text-[11px] font-bold uppercase tracking-wider"
                  style={{ color: "var(--color-text-muted)" }}
                >
                  Quick Jump
                </div>
                {filteredQuickItems.length === 0 ? (
                  <div
                    className="px-3 py-3 text-[12px]"
                    style={{ color: "var(--color-text-muted)" }}
                  >
                    No matching sections found.
                  </div>
                ) : (
                  filteredQuickItems.map((item) => (
                    <button
                      key={item.path}
                      type="button"
                      onClick={() => {
                        navigate(item.path);
                        setGlobalSearch("");
                        setSearchFocused(false);
                      }}
                      className="w-full px-3 py-2 flex items-center justify-between gap-2 text-left table-row-hover transition-theme"
                    >
                      <div className="flex items-center gap-2.5 min-w-0">
                        <item.icon
                          className="size-4 shrink-0"
                          style={{ color: "var(--color-accent)" }}
                        />
                        <div className="min-w-0">
                          <div
                            className="text-[13px] font-semibold truncate"
                            style={{ color: "var(--color-text-primary)" }}
                          >
                            {item.label}
                          </div>
                          <div
                            className="text-[11px] truncate"
                            style={{ color: "var(--color-text-muted)" }}
                          >
                            {item.section}
                          </div>
                        </div>
                      </div>
                      <ArrowRight
                        className="size-3.5 shrink-0"
                        style={{ color: "var(--color-text-muted)" }}
                      />
                    </button>
                  ))
                )}
              </div>
            )}
          </div>

          <div className="flex shrink-0 items-center gap-2.5 relative z-30">
            <div
              className="flex items-center gap-2.5 pl-2.5 shrink-0"
              style={{ borderLeft: "1px solid var(--color-border)" }}
            >
              <div
                className="size-8 rounded-lg font-bold text-[12px] flex items-center justify-center shrink-0 text-white"
                style={{ background: "var(--color-text-primary)" }}
              >
                {getInitials(user?.full_name, user?.username)}
              </div>
              <div className="hidden sm:block text-left">
                <div
                  className="text-[13px] font-bold leading-tight"
                  style={{ color: "var(--color-text-primary)" }}
                >
                  {user?.full_name || user?.username}
                </div>
                <div
                  className="text-[11px] font-mono font-medium leading-tight"
                  style={{ color: "var(--color-text-muted)" }}
                >
                  {user?.role}
                </div>
              </div>
            </div>

            <button
              type="button"
              onClick={handleSignOut}
              title="Sign Out"
              className="flex items-center gap-1.5 rounded-lg px-3 py-2 text-[12px] font-semibold transition-theme btn-press focus-ring whitespace-nowrap shrink-0 hover:bg-neutral-50"
              style={{
                border: "1px solid var(--color-border)",
                color: "var(--color-text-secondary)",
              }}
            >
              <LogOut className="size-3.5" />
              <span className="hidden sm:inline">Sign Out</span>
            </button>
          </div>
        </header>

        {searchFocused && (
          <div
            className="fixed inset-0 z-10"
            onClick={() => setSearchFocused(false)}
          />
        )}

        <main
          id="main-content"
          ref={mainRef}
          className="relative min-w-0 flex-1 overflow-y-auto"
          style={{ background: "var(--color-surface)" }}
        >
          <ErrorBoundary
            resetKey={currentPath}
            onNavigateHome={() => navigate("/dashboard", { replace: true })}
          >
            <Suspense fallback={<div className="p-6"><LoadingState label="Loading console module…" rows={6} /></div>}>
            <Routes>
            <Route path="/" element={<Navigate to="/dashboard" replace />} />
            <Route path="/dashboard" element={<RequirePermission permission={getRoutePermission("/dashboard")}><DashboardContent /></RequirePermission>} />
            <Route path="/live-calls" element={<RequirePermission permission={getRoutePermission("/live-calls")}><LiveCallsContent /></RequirePermission>} />
            <Route path="/calling-agent" element={<Navigate to="/live-calls" replace />} />
            <Route path="/calls" element={<RequirePermission permission={getRoutePermission("/calls")}><CallHistoryContent /></RequirePermission>} />
            <Route path="/call-history" element={<RequirePermission permission={getRoutePermission("/call-history")}><CallHistoryContent /></RequirePermission>} />
            <Route path="/user-queries" element={<Navigate to="/call-history" replace />} />
            <Route path="/call-transcripts" element={<RequirePermission permission={getRoutePermission("/call-transcripts")}><CallTranscriptsContent /></RequirePermission>} />
            <Route path="/voice-logs" element={<Navigate to="/call-transcripts" replace />} />
            <Route path="/complaints" element={<RequirePermission permission={getRoutePermission("/complaints")}><ComplaintsPage /></RequirePermission>} />
            <Route path="/query-intelligence" element={<RequirePermission permission={getRoutePermission("/query-intelligence")}><QueryIntelligencePage /></RequirePermission>} />
            <Route path="/voice-analytics" element={<RequirePermission permission={getRoutePermission("/voice-analytics")}><VoiceAnalyticsContent /></RequirePermission>} />
            <Route path="/analytics" element={<RequirePermission permission={getRoutePermission("/analytics")}><VoiceAnalyticsContent /></RequirePermission>} />
            <Route path="/transit-map-admin" element={<RequirePermission permission={getRoutePermission("/transit-map-admin")}><AdminLandmarks /></RequirePermission>} />
            <Route path="/knowledge" element={<RequirePermission permission={getRoutePermission("/knowledge")}><AdminLandmarks /></RequirePermission>} />
            <Route path="/bus-routes" element={<Navigate to="/transit-map-admin" replace />} />
            <Route path="/timetable" element={<RequirePermission permission={getRoutePermission("/timetable")}><TimetableContent /></RequirePermission>} />
            <Route path="/schedules" element={<Navigate to="/timetable" replace />} />
            <Route path="/health" element={<RequirePermission permission={getRoutePermission("/health")}><SystemHealthPage /></RequirePermission>} />
            <Route path="/incidents" element={<RequirePermission permission={getRoutePermission("/incidents")}><IncidentsPage /></RequirePermission>} />
            <Route path="/users-roles" element={<RequirePermission permission={getRoutePermission("/users-roles")}><UsersRolesContent /></RequirePermission>} />
            <Route path="/users" element={<RequirePermission permission={getRoutePermission("/users")}><UsersRolesContent /></RequirePermission>} />
            <Route path="/audit-logs" element={<RequirePermission permission={getRoutePermission("/audit-logs")}><AuditLogsPage /></RequirePermission>} />
            <Route path="/system-settings" element={<RequirePermission permission={getRoutePermission("/system-settings")}><SystemSettingsContent /></RequirePermission>} />
            <Route path="/settings" element={<RequirePermission permission={getRoutePermission("/settings")}><SystemSettingsContent /></RequirePermission>} />
            <Route path="/digital-tickets" element={<RequirePermission permission={getRoutePermission("/digital-tickets")}><DigitalTicketsContent /></RequirePermission>} />
            <Route path="/ticket-pass" element={<RequirePermission permission={getRoutePermission("/ticket-pass")}><PassBookingsPage /></RequirePermission>} />
            <Route path="/pass-bookings" element={<Navigate to="/ticket-pass" replace />} />
            <Route path="/follow-ups" element={<RequirePermission permission={getRoutePermission("/follow-ups")}><FollowUpsContent /></RequirePermission>} />
            <Route path="/call-scripts" element={<RequirePermission permission={getRoutePermission("/call-scripts")}><CallScriptsContent /></RequirePermission>} />
            <Route path="*" element={<Navigate to="/dashboard" replace />} />
            </Routes>
            </Suspense>
          </ErrorBoundary>
        </main>
      </div>
    </div>
  );
}

function ProtectedRoutes() {
  const { user, loading } = useAuth();
  const location = useLocation();

  if (loading) {
    return (
      <div className="min-h-screen flex items-center justify-center p-6" style={{ background: "var(--color-surface)" }}>
        <div className="w-full max-w-lg">
          <LoadingState label="Verifying administrator session…" rows={4} />
        </div>
      </div>
    );
  }

  if (!user) {
    return <Navigate to="/login" state={{ from: location.pathname }} replace />;
  }

  return <AdminShell />;
}

export default function App() {
  return (
    <ErrorBoundary
      fallbackTitle="Admin Console encountered an unexpected error"
      fallbackMessage="Please retry or refresh the page to restore your session safely."
    >
      <AuthProvider>
        <BrowserRouter basename="/admin">
          <Routes>
            <Route path="/login" element={<LoginPage />} />
            <Route path="/*" element={<ProtectedRoutes />} />
          </Routes>
        </BrowserRouter>
      </AuthProvider>
    </ErrorBoundary>
  );
}
