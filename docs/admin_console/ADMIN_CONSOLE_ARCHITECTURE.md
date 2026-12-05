# CityLinc AI — Admin Operations Console Architecture

**Project:** CityLinc AI — Call Operations & Complaint Management Console  
**Municipality:** Nashik Municipal Smart City Development Corporation Limited (NMSCDCL) / CityLinc  
**Baseline Git Commit:** `bfd940861aedc47e81b2d2e74b1421bc0be207ad`  
**Implementation Status:** Implemented & Verified  

---

## 1. Architectural Overview & System Boundaries

The **CityLinc AI Admin Operations & Complaint Management Console** extends the existing CityLinc Multilingual Calling Agent without altering its real-time voice pipeline, telephony routing, STT/TTS providers, or fail-closed governance defaults.

### Strict Existing System Protection
- **Untouched Voice Core:** `/api/telephony/exotel/incoming`, `/stream`, `/api/webrtc/*`, `/ws/conversation`, `voicelink_routes.py`, and `conversation_context.py` continue to run independently with zero blocking dependencies on admin endpoints.
- **Preserved Root Surface:** `/` and `/static/*` remain dedicated to the calling agent web interface.
- **SPA Separation:** The React Admin Operations Console builds to `backend/app/static/admin/` and is served at `/admin` and `/admin/{path:path}`.
- **Fail-Closed Governance:** `PILOT_MODE_ENABLED=False` default remains intact; main helpline `0253-2570000` remains undisturbed on physical PBX hardware.

---

## 2. Layered Component Architecture

```mermaid
flowchart TD
    subgraph Client["React 19 + TypeScript SPA (/admin)"]
        AuthCtx["AuthContext (JWT Bearer Token)"]
        AppShell["AppShell + Light SaaS Design System"]
        ModPages["10 Operational Pages + Governance Settings"]
    end

    subgraph Edge["FastAPI Application (backend/app/main.py)"]
        SPAServer["GET /admin & /admin/{path:path}\n+ StaticFiles /admin/assets"]
        AdminRouter["admin_router (/api/admin/*)"]
        VoiceRouter["Existing Telephony / WebRTC / Voice Routes (Untouched)"]
    end

    subgraph Security["Auth, RBAC & Audit (backend/app/core/admin_auth.py)"]
        JWTAuth["HS256 JWT + admin_sessions Validation"]
        RBAC["6-Role require_roles(...) Dependency"]
        PIIMask["Server-Side PII & Secret Masking Engine"]
        AuditWriter["Append-Only admin_audit_logs Logger"]
    end

    subgraph Services["Existing Singletons (Read/Supervised Integration)"]
        Knowledge["CityLincKnowledgeService (315 Routes, 1187 Stops, 3547 Trips)"]
        Policies["HybridPolicyEngine (19 Curated Policies)"]
        Fares["CityLincFareService (32 Tariff Slabs)"]
        CtxEngine["ContextEngine (Semantic Cache Reload)"]
        Breakers["Sarvam / Groq / OpenAI Circuit Breakers"]
    end

    subgraph Storage["SQLite WAL Engine (backend/app/database/call_storage.py)"]
        LegacyTbls["Existing 7 Tables (call_records, call_transcripts, call_evaluations, ...)"]
        AdminTbls["Additive 8 Admin Tables (admin_users, complaints, incidents, admin_audit_logs, ...)"]
    end

    Client -->|HTTPS + Bearer JWT| AdminRouter
    Edge -->|GET /admin*| SPAServer
    AdminRouter --> JWTAuth
    JWTAuth --> RBAC
    RBAC --> PIIMask
    AdminRouter --> AuditWriter
    AdminRouter --> Services
    AdminRouter --> Storage
```

---

## 3. Code Organization

### Backend
- `backend/app/core/admin_auth.py` — `hashlib.scrypt` password hashing, HS256 JWT generation/verification (`python-jose`), session revocation check, 6-role RBAC enforcement, PII phone/email/secret masking, append-only audit logger, and bootstrap admin seeding.
- `backend/app/database/call_storage.py` — Unified SQLite WAL (`PRAGMA foreign_keys=ON`) storage engine adding 8 additive admin tables and aggregation/CRUD methods while keeping all legacy schemas untouched.
- `backend/app/api/admin/__init__.py` — Mounts domain routers under `/api/admin`.
- `backend/app/api/admin/auth_users_routes.py` — Module 9 (`/auth/*`, `/users/*`) & Module 10 (`/audit-logs*`).
- `backend/app/api/admin/operations_routes.py` — Modules 1, 2, 4, 5, 6, 8 (`/overview`, `/calls*`, `/query-intelligence*`, `/analytics*`, `/health`, `/knowledge/*`).
- `backend/app/api/admin/complaints_incidents_routes.py` — Modules 3 & 7 (`/complaints*`, `/incidents*`).
- `backend/app/main.py` — Registers `admin_router`, enforces fail-closed JWT secret validation in production/staging, configures CORS with `PATCH`, and serves `/admin` SPA.

### Frontend
- `frontend/` — Vite 6 + React 19 + TypeScript SPA with zero external CDN dependencies (offline-capable for municipal deployments and headless Chrome CDP testing).
- Build output: `backend/app/static/admin/`.

---

## 4. Implementation Status Matrix

| Module | Backend API | React UI | Status |
|:---|:---|:---|:---|
| 1. Operations Overview | `GET /api/admin/overview` | `OverviewPage.tsx` | **Implemented & Tested** |
| 2. Call Management | `GET /api/admin/calls*` | `CallsPage.tsx` | **Implemented & Tested** |
| 3. Complaint Management | `/api/admin/complaints*` | `ComplaintsPage.tsx` | **Implemented & Tested** |
| 4. Query Intelligence | `/api/admin/query-intelligence*` | `QueryIntelligencePage.tsx` | **Implemented & Tested** |
| 5. Analytics | `GET /api/admin/analytics*` | `AnalyticsPage.tsx` | **Implemented & Tested** |
| 6. System Health | `GET /api/admin/health` | `HealthPage.tsx` | **Implemented & Tested** |
| 7. Incident Management | `/api/admin/incidents*` | `IncidentsPage.tsx` | **Implemented & Tested** |
| 8. Transit Knowledge | `GET /api/admin/knowledge/*` | `KnowledgePage.tsx` | **Implemented & Tested** |
| 9. Admin Users & RBAC | `/api/admin/auth/*`, `/users*` | `UsersPage.tsx` | **Implemented & Tested** |
| 10. Admin Audit Logs | `GET /api/admin/audit-logs*` | `AuditLogsPage.tsx` | **Implemented & Tested** |
