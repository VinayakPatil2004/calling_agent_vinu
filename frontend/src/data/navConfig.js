import {
  Activity,
  AlertTriangle,
  BarChart3,
  Bot,
  Bus,
  CheckCircle2,
  Clock,
  CreditCard,
  FileText,
  Home,
  MessageSquare,
  Mic,
  RefreshCw,
  ScrollText,
  Settings,
  Shield,
  Ticket,
  Volume2,
} from "lucide-react";

export const NAV_ITEMS = [
  // Operations
  { label: "Dashboard", path: "/dashboard", section: "Operations", icon: Home, permission: "overview:read" },
  { label: "Calling Agent", path: "/live-calls", section: "Operations", icon: Mic, permission: "calls:read" },
  { label: "Calls & Queries", path: "/call-history", section: "Operations", icon: MessageSquare, permission: "calls:read" },
  { label: "Voice Logs", path: "/call-transcripts", section: "Operations", icon: Volume2, permission: "calls:read" },
  { label: "Complaints", path: "/complaints", section: "Operations", icon: CheckCircle2, permission: "complaints:read" },
  { label: "Pass Bookings", path: "/ticket-pass", section: "Operations", icon: CreditCard, permission: "bookings:read" },

  // Intelligence & Transit
  { label: "Query Intelligence", path: "/query-intelligence", section: "Intelligence", icon: Bot, permission: "query_intelligence:read" },
  { label: "Analytics", path: "/voice-analytics", section: "Intelligence", icon: BarChart3, permission: "analytics:read" },
  { label: "Bus Routes & Map", path: "/transit-map-admin", section: "Intelligence", icon: Bus, permission: "knowledge:read" },
  { label: "Timetable", path: "/timetable", section: "Intelligence", icon: Clock, permission: "knowledge:read" },

  // Reliability & Governance
  { label: "System Health", path: "/health", section: "Reliability", icon: Activity, permission: "health:read" },
  { label: "Incidents", path: "/incidents", section: "Reliability", icon: AlertTriangle, permission: "incidents:read" },
  { label: "Users & Roles", path: "/users-roles", section: "Governance", icon: Shield, permission: "users:read" },
  { label: "Audit Logs", path: "/audit-logs", section: "Governance", icon: ScrollText, permission: "audit_logs:read" },
  { label: "System Settings", path: "/system-settings", section: "Governance", icon: Settings },

  // Explicitly Unbacked / Not Integrated Modules from supplied template
  { label: "Digital Tickets", path: "/digital-tickets", section: "Unbacked Modules", icon: Ticket, statusTag: "NOT INTEGRATED" },
  { label: "Follow-ups", path: "/follow-ups", section: "Unbacked Modules", icon: RefreshCw, statusTag: "NOT INTEGRATED" },
  { label: "Call Scripts", path: "/call-scripts", section: "Unbacked Modules", icon: FileText, statusTag: "NOT INTEGRATED" },
];

export const ROUTE_ALIASES = Object.freeze({
  "/": "/dashboard",
  "/calling-agent": "/live-calls",
  "/calls": "/call-history",
  "/user-queries": "/call-history",
  "/voice-logs": "/call-transcripts",
  "/analytics": "/voice-analytics",
  "/knowledge": "/transit-map-admin",
  "/bus-routes": "/transit-map-admin",
  "/schedules": "/timetable",
  "/users": "/users-roles",
  "/settings": "/system-settings",
  "/pass-bookings": "/ticket-pass",
});

export function resolveCanonicalRoutePath(pathname) {
  const clean = String(pathname || "").replace(/\/+$/, "") || "/dashboard";
  return ROUTE_ALIASES[clean] || clean;
}

export function getRouteMetadata(pathname) {
  const canonical = resolveCanonicalRoutePath(pathname);
  return NAV_ITEMS.find((item) => item.path === canonical) || null;
}

export function getRoutePermission(pathname) {
  const meta = getRouteMetadata(pathname);
  return meta?.permission || null;
}
