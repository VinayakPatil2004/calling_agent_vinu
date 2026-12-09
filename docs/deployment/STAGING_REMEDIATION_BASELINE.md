# CityLinc — Staging Remediation Baseline (Phase 0)

> Generated cleanly in isolated remediation worktree `C:\Users\wakad\.codex\worktrees\citylinc-staging-remediation` (`staging/remediation-d01d623`).
> **Scope:** Repository & local configuration baseline prior to Phase 1–8 staging readiness fixes. No deployment, no Production access, no secrets printed.

---

## 1. Source Baseline & Workspace Isolation

| Property | Value |
|---|---|
| Repository | `calling_agent_vinu` (`https://github.com/VinayakPatil2004/calling_agent_vinu.git`) |
| Baseline Branch | `checkpoint/pre-postgres-migration` |
| Baseline Commit SHA | `d01d6236e2728442052b34bf61ab7787b8c33314` |
| Clean Release Worktree | `C:\Users\wakad\.codex\worktrees\citylinc-release\calling_agent_vinu` (clean at `d01d6236e2728442052b34bf61ab7787b8c33314`, untouched) |
| Remediation Worktree | `C:\Users\wakad\.codex\worktrees\citylinc-staging-remediation` |
| Remediation Branch | `staging/remediation-d01d623` |

---

## 2. Current Deployment Architecture Summary

- **Application Entrypoint:** `backend.app.main:app` (FastAPI via `uvicorn backend.app.main:app --host 0.0.0.0 --port 8000`)
- **Admin SPA Serving Mechanism:**
  - `Dockerfile.prod` multi-stage build runs `npm ci && npm run build` inside `frontend/` (`node:20-alpine`) and copies built static assets to `/app/backend/app/static/admin` (`backend/app/main.py` mounts `/admin/assets` and serves `/admin` + `/admin/{full_path:path}`).
  - Legacy `Dockerfile` (currently referenced by `docker-compose.staging.yml`) is single-stage Python without the React Admin SPA build stage, without `ffmpeg`, without `HEALTHCHECK`, and hardcodes `--workers 4`.
- **Worker Configuration:**
  - `Dockerfile.prod`: `UVICORN_WORKERS=${UVICORN_WORKERS:-4}` with `--proxy-headers --forwarded-allow-ips "${FORWARDED_ALLOW_IPS:-127.0.0.1}"`.
  - **Concurrency / SSE Constraint:** `BookingEventBroker` in `backend/app/services/pass_booking_service.py` is process-local (in-memory `asyncio.Queue` fan-out). Multi-worker Uvicorn (`>1`) cannot broadcast SSE booking events across workers. Initial Staging requires `UVICORN_WORKERS=1`.
- **Health Endpoints (`backend/app/main.py`):**
  - `GET /health` (shallow status + GTFS route/timetable counts — used by `Dockerfile.prod` `HEALTHCHECK`)
  - `GET /health/live` (liveness probe)
  - `GET /health/ready` (GTFS readiness probe)
  - `GET /health/dependencies` (Redis, SQLite, optional Postgres checks)
  - `GET /metrics` (Prometheus text scrape — currently returns static `0` stubs for `citylinc_active_calls`, `citylinc_call_turns_total`, `citylinc_turnaround_duration_ms`, alongside live gauges for `citylinc_redis_connected`, `citylinc_knowledge_routes_count`, `citylinc_knowledge_timetables_count`)
- **SQLite Operational Storage (`backend/app/core/config.py`, `backend/app/database/call_storage.py`):**
  - Container runtime path: `/app/data/sqlite/call_records.db` (mounted via `sqlite_prod_data:/app/data/sqlite` in `docker-compose.prod.yml`).
  - WAL mode, foreign keys (`PRAGMA foreign_keys = ON`), `busy_timeout = 30000`, retry loops, `SQLITE_REQUIRE_EXISTING_DB` guard, and Pass Booking schema tables (`pass_centers`, `pass_slots`, `pass_bookings`, `pass_booking_history`).
  - Optional Postgres replication hooks in `call_storage.py` activate when `DATABASE_URL` contains `"postgres"`; Staging SQLite mode requires `DATABASE_URL=""`.
- **Redis & Session Architecture (`backend/app/services/conversation_context.py`, `backend/app/services/session_store.py`):**
  - `SESSION_STORE_BACKEND=redis` required (fail-closed) in `production` and `staging`.
  - `SessionDistributedLock` provides strict Redis-backed locking across call turns and post-turn booking commits.
  - `policy_broadcast_service` validates Redis Pub/Sub readiness on startup when Redis is configured.
- **Reverse Proxy Configuration:**
  - Primary Nginx config: `deploy/nginx/citylinc.conf` (Apache examples under `deploy/apache/`).
  - Currently forwards `/api/telephony/exotel/stream` and `/ws/` with `proxy_buffering off` and `proxy_read_timeout 300s`, while `/api/admin/bookings/stream` falls through to `location /` (`proxy_read_timeout 60s`, default buffering enabled).

---

## 3. Environment Variables Referenced by Application

*(Values never printed; inventory grouped by function)*

- **Runtime & Workers:** `ENVIRONMENT`, `HOST`, `PORT`, `DEBUG`, `UVICORN_WORKERS`, `FORWARDED_ALLOW_IPS`, `CITYLINC_SKIP_DOTENV`
- **Database & Redis:** `CALL_RECORDS_DB_PATH`, `SQLITE_REQUIRE_EXISTING_DB`, `DATABASE_URL`, `POSTGRES_REQUIRED`, `SESSION_STORE_BACKEND`, `REDIS_URL`, `REDIS_PASSWORD`, `POLICY_BROADCAST_READY_TIMEOUT`
- **Admin Security & Proxy:** `ADMIN_JWT_SECRET`, `ADMIN_TOKEN_EXPIRE_MINUTES`, `POLICY_ADMIN_API_KEY`, `ADMIN_BOOTSTRAP_ENABLED`, `ADMIN_BOOTSTRAP_USERNAME`, `ADMIN_BOOTSTRAP_PASSWORD`, `ADMIN_BOOTSTRAP_EMAIL`, `ADMIN_BOOTSTRAP_FULL_NAME`, `ALLOWED_ORIGINS`, `ALLOWED_HOSTS`, `ADMIN_TRUSTED_PROXY_IPS`, `ADMIN_LOGIN_*`
- **Telephony & Webhook Auth:** `WEBHOOK_AUTH_REQUIRED`, `VOICELINK_AUTH_TOKEN`, `TELEPHONY_AUTH_TOKEN`, `WEBHOOK_QUERY_TOKEN_ENABLED`, `EXOTEL_VOICEBOT_BASIC_USER`, `EXOTEL_VOICEBOT_BASIC_PASS`, `EXOTEL_WSS_TICKET_SECRET`, `EXOTEL_WS_TICKET_TTL_SECONDS`, `EXOTEL_ALLOWED_IPS`, `VOICELINK_INBOUND_DID`, `EXOTEL_ACCOUNT_SID`, `EXOTEL_API_KEY`, `EXOTEL_API_TOKEN`, `EXOTEL_SUBDOMAIN`
- **AI Providers:** `SARVAM_API_KEY`, `SARVAM_BASE_URL`, `SARVAM_STT_MODEL`, `SARVAM_TTS_MODEL`, `SARVAM_TTS_SPEAKER`, `GEMINI_API_KEY`, `GEMINI_MODEL`, `OPENAI_API_KEY`, `GROQ_API_KEY`
- **Pilot & Governance:** `PILOT_MODE_ENABLED`, `PILOT_AUTHORIZED_TOKEN`, `PILOT_DID`, `PILOT_MAX_CONCURRENCY`, `PILOT_WHITELIST`, `MAX_CONNECTED_CALLS_PER_DAY`, `MAX_CALL_DURATION_SECONDS`
- **Missing Kill Switch Identified:** `PASS_BOOKING_ENABLED` (to be introduced, default `false`)

---

## 4. Findings Requiring Remediation

1. **Outdated `docker-compose.staging.yml`:** Builds legacy `Dockerfile` instead of `Dockerfile.prod`; exposes public `8000:8000` instead of loopback; runs 4 workers (`--workers 4`) breaking process-local SSE; missing `--proxy-headers` / `FORWARDED_ALLOW_IPS`; missing staging volumes for `tts_cache`, `audio_cache`, `app_logs`; missing resource limits and webhook auth variables.
2. **Staging Webhook Auth Gate Gap:** `Settings.WEBHOOK_AUTH_REQUIRED` defaults to `True` only when `ENVIRONMENT == "production"`, `_enforce_startup_security_gates()` in `backend/app/main.py` enforces webhook auth only for `"production"`, `_is_auth_required()` in `backend/app/api/voicelink_routes.py` forces auth only on `"production"` unless `WEBHOOK_AUTH_REQUIRED` is true, and `scripts/deployment_preflight.py` checks fail-closed webhook auth only for `"production"`. Staging must also default to & require fail-closed webhook authentication and Redis password protection.
3. **Missing Bus Pass Global Kill Switch (`PASS_BOOKING_ENABLED`):** Currently no server-side gate prevents new bookings, holds, voice bookings, or reschedules when bus pass booking should remain disabled prior to business approval.
4. **Nginx SSE Buffering & Timeout:** `deploy/nginx/citylinc.conf` has no dedicated `location = /api/admin/bookings/stream` disabling `proxy_buffering`, disabling `proxy_cache`, and setting `proxy_read_timeout 300s`.
5. **Outdated Backup Runbook Paths:** `docs/operations/runbooks/RUNBOOK_10_BACKUP_RESTORATION.md` and `docs/operations/backup_and_disaster_recovery.md` reference `call_storage.db` / `citylinc-voice` rather than `/app/data/sqlite/call_records.db` and the 4 `pass_*` tables.
6. **Metrics Stubs (`GET /metrics`):** `citylinc_active_calls`, `citylinc_call_turns_total`, and `citylinc_turnaround_duration_ms` currently emit static zeros instead of runtime instrumentation.

---

## 5. Findings That Cannot Be Verified Locally

- Dedicated Staging host identity, DNS records, and firewall rules.
- TLS certificates and live reverse-proxy request/SSE forwarding on Staging.
- Live Nginx `nginx -t` binary execution (no local Nginx binary or `nginx` Docker image available offline without pulling).
- Live Exotel webhook reachability, WSS media stream connectivity, and PSTN voice booking UAT.
- Live Redis persistence and SQLite volume survival across real staging container recreation.
