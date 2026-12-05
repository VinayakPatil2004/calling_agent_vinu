# CityLinc AI — Admin Console API Specification

**Base Prefix:** `/api/admin`  
**Authentication:** `Authorization: Bearer <HS256 JWT>` (all endpoints except `POST /api/admin/auth/login`)  
**Implementation Status:** Implemented & Verified  

---

## 1. Module 9 — Authentication & Users

| Method | Path | Permitted Roles | Description |
|:---|:---|:---|:---|
| `POST` | `/api/admin/auth/login` | Public | Validates credentials (`scrypt`), creates `admin_sessions`, returns HS256 JWT + sanitized profile. |
| `POST` | `/api/admin/auth/logout` | Any authenticated role | Revokes active session (`revoked=1`) and writes `LOGOUT` audit log. |
| `GET` | `/api/admin/auth/me` | Any authenticated role | Returns current sanitized user profile + `role_info`. |
| `GET` | `/api/admin/users/roles` | Any authenticated role | Returns the 6 RBAC roles and permission matrix. |
| `GET` | `/api/admin/users` | `SUPER_ADMIN`, `OPERATIONS_MANAGER`, `AUDITOR_READ_ONLY` | Lists admin users (filters: `role`, `is_active`, `q`, `limit`, `offset`), excluding `password_hash`. |
| `POST` | `/api/admin/users` | `SUPER_ADMIN` | Provisions new admin user; rejects invalid role (`400`) or duplicates (`409`). |
| `PATCH` | `/api/admin/users/{user_id}` | `SUPER_ADMIN` | Updates profile/role/status/password; revokes existing sessions if role/password/active changed; blocks self-lockout or demoting last active `SUPER_ADMIN`. |

---

## 2. Module 10 — Append-Only Admin Audit Logs

| Method | Path | Permitted Roles | Description |
|:---|:---|:---|:---|
| `GET` | `/api/admin/audit-logs` | `SUPER_ADMIN`, `OPERATIONS_MANAGER`, `AUDITOR_READ_ONLY` | Queries immutable audit logs (`actor`, `action`, `resource_type`, `date_from`, `date_to`, `limit`, `offset`). |
| `GET` | `/api/admin/audit-logs/export` | `SUPER_ADMIN`, `OPERATIONS_MANAGER`, `AUDITOR_READ_ONLY` | Exports filtered audit logs as JSON or CSV (`format=json|csv`). |

*Note: Zero POST/PUT/PATCH/DELETE endpoints exist on `/audit-logs*`.*

---

## 3. Module 1 — Operations Overview

- `GET /api/admin/overview?days=7` (All 6 roles)  
  Returns real SQLite KPIs (`total_calls`, `total_calls_today`, `active_calls`, `completed_calls`, `failed_calls`, `avg_duration_seconds`, `total_complaints`, `open_complaints`, `resolved_complaints`, `sla_breached_complaints`, `open_incidents`, `pending_query_intelligence`, `active_sessions_count`), `volume_chart`, `language_distribution`, `intent_distribution`, `recent_calls` (masked), `priority_complaints`, and `health_summary`.

---

## 4. Module 2 — Call Management

- `GET /api/admin/calls` (`SUPER_ADMIN`, `OPERATIONS_MANAGER`, `COMPLAINT_OFFICER`, `CALL_REVIEWER`, `AUDITOR_READ_ONLY`)  
  Query params: `status`, `language`, `intent`, `outcome`, `ist_date`, `date_from`, `date_to`, `q`, `sort_by`, `sort_order`, `limit`, `offset`. All caller identifiers and text are PII-masked; `caller_hash` omitted.
- `GET /api/admin/calls/{call_id}` (same roles)  
  Returns `call` (masked), ordered `transcripts` (PII/token scrubbed), `evaluation`, linked `complaints`, and records `CALL_TRANSCRIPT_VIEWED` audit log.

---

## 5. Module 3 — Complaint Management

- `GET /api/admin/complaints` (`SUPER_ADMIN`, `OPERATIONS_MANAGER`, `COMPLAINT_OFFICER`, `AUDITOR_READ_ONLY`) — Filters: `status`, `category`, `priority`, `assigned_to_user_id`, `sla_breached`, `q`, `date_from`, `date_to`, `limit`, `offset`.
- `GET /api/admin/complaints/export` — Exports JSON/CSV with audit log.
- `POST /api/admin/complaints` (`SUPER_ADMIN`, `OPERATIONS_MANAGER`, `COMPLAINT_OFFICER`) — Creates complaint in `NEW` state with ticket number, computed SLA due timestamp, masked `caller_masked`, and initial `complaint_history` row.
- `GET /api/admin/complaints/{complaint_id}` — Returns `complaint` and chronological `history`.
- `PATCH /api/admin/complaints/{complaint_id}/transition` (`SUPER_ADMIN`, `OPERATIONS_MANAGER`, `COMPLAINT_OFFICER`) — Enforces strict linear stages: `NEW -> UNDER_REVIEW -> ASSIGNED -> IN_PROGRESS -> RESOLVED -> CLOSED`. Rejects skipping/backwards transitions with HTTP `400`.
- `POST /api/admin/complaints/{complaint_id}/assign` — Verifies assignee exists (`admin_users`), updates assignment, appends `complaint_history`.
- `POST /api/admin/complaints/{complaint_id}/comments` — Appends comment entry to `complaint_history`.

---

## 6. Module 4 — Query Intelligence

- `GET /api/admin/query-intelligence` (`SUPER_ADMIN`, `OPERATIONS_MANAGER`, `CALL_REVIEWER`, `AUDITOR_READ_ONLY`) — Unifies `semantic_corrections_cache` and `query_intelligence_items`.
- `POST /api/admin/query-intelligence/sync` (`SUPER_ADMIN`, `OPERATIONS_MANAGER`, `CALL_REVIEWER`) — Idempotently ingests OOD/ambiguous/general transcript turns and evaluation breakdowns into `query_intelligence_items`.
- `POST /api/admin/query-intelligence/{item_id}/review` (`SUPER_ADMIN`, `OPERATIONS_MANAGER`, `CALL_REVIEWER`) — Applies `APPROVE`/`PROMOTE`/`REJECT`/`DISMISS`. Approvals promote to `semantic_corrections_cache` with `status='approved'` and call `context_engine.reload_semantic_corrections()`.
- `POST /api/admin/query-intelligence/reload` (`SUPER_ADMIN`, `OPERATIONS_MANAGER`, `CALL_REVIEWER`, `SYSTEM_OPERATOR`) — Reloads approved corrections cache.

---

## 7. Module 5 — Analytics

- `GET /api/admin/analytics?days=30&date_from=&date_to=` (All 6 roles) — Validates date format/order (`400` on inverted/malformed dates or `days < 1`), returns `daily_trends`, `completion_rate`, `fallback_rate`, `avg_duration_seconds`, `min_duration_seconds`, `max_duration_seconds`, `language_distribution`, `intent_distribution`, `complaint_metrics`, `sla_compliance_rate`, `quality_metrics`.
- `GET /api/admin/analytics/export?format=json|csv` — Downloads analytics report and records audit log.

---

## 8. Module 6 — System Health

- `GET /api/admin/health` (`SUPER_ADMIN`, `OPERATIONS_MANAGER`, `SYSTEM_OPERATOR`, `AUDITOR_READ_ONLY`) — Probes SQLite WAL, Redis/Standalone store, Telephony (`pilot_mode_enabled=False`, `main_helpline_pbx="0253-2570000"`), STT/TTS/LLM circuit breakers (`CLOSED`/`OPEN`), and worker counts. Gracefully returns HTTP `200` with `"degraded"`/`"unavailable"` when external dependencies are offline without leaking secrets.

---

## 9. Module 7 — Incident Management

- `GET /api/admin/incidents` (`SUPER_ADMIN`, `OPERATIONS_MANAGER`, `SYSTEM_OPERATOR`, `AUDITOR_READ_ONLY`) — Filters: `status`, `severity`, `subsystem`, `q`, `limit`, `offset`.
- `POST /api/admin/incidents` (`SUPER_ADMIN`, `OPERATIONS_MANAGER`, `SYSTEM_OPERATOR`) — Severity validated (`SEV-1`..`SEV-4`), initializes `OPEN` incident + update entry.
- `GET /api/admin/incidents/{incident_id}` — Returns `incident` + `updates` timeline.
- `PATCH /api/admin/incidents/{incident_id}` — Enforces strict stages `OPEN -> INVESTIGATING -> MITIGATED -> RESOLVED -> CLOSED`, severity updates, assignment, resolution summary.
- `POST /api/admin/incidents/{incident_id}/updates` — Appends non-empty note to `incident_updates`.

---

## 10. Module 8 — Transit Knowledge (Strictly Read-Only)

All endpoints accept `GET` only across all 6 roles (mutations rejected `405`):
- `GET /api/admin/knowledge/summary`
- `GET /api/admin/knowledge/routes`
- `GET /api/admin/knowledge/routes/{route_id}`
- `GET /api/admin/knowledge/stops`
- `GET /api/admin/knowledge/timetables`
- `GET /api/admin/knowledge/policies`
- `GET /api/admin/knowledge/fares`
