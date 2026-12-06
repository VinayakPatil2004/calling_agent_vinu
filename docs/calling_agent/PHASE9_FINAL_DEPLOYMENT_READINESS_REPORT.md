# Phase 9 — Final Independent Review & Deployment Readiness Gate

**Review Timestamp:** `2026-12-06T15:54:00+05:30` (Asia/Kolkata)  
**Git Baseline:** `c2ff205` (`fix(session): enforce atomic cross-worker CAS`) + uncommitted Phase 7/8 workspace changes  
**Target Production Domain:** `callingagent.sarafoodsnsk.com` *(remote VPS state `NOT VERIFIED`)*  

## Final Verdict

**NOT APPROVED FOR DEPLOYMENT**

Core Phase 4B atomic Redis CAS concurrency, Phase 7 `noeviction` + `512mb` memory hardening, `/health/dependencies` `SessionStore` outage visibility, recursive `.dockerignore` secret/SQLite exclusions, SQLAlchemy 2.1/PostgreSQL driver resolution, and 4-worker SQLite first-start locking all passed fresh local Docker staging verification in Phase 8 (`115 passed`, `exit 0`, zero startup errors).  

However, production VPS deployment is **not approved right now** because the independent review identified concrete pre-cutover blockers: (1) `docker-compose.prod.yml` does **not** persist `/app/data/call_records.db` on a Docker volume even though `CallStorageEngine` reads operational tables from SQLite, meaning container recreate would wipe runtime SQLite state; (2) `9` modified tracked files and new Phase 7 tests remain **uncommitted** on top of `c2ff205`; (3) `Dockerfile.prod` / `docker-compose.prod.yml` has not been built cleanly post-Phase 7; and (4) live VPS state, `.env.production`, Apache/cPanel reverse proxy WebSocket config, and SSL for `callingagent.sarafoodsnsk.com` remain `NOT VERIFIED`.

---

## 1. Git Audit (Strictly Read-Only)

- **Branch & HEAD:** `main` @ `c2ff205 fix(session): enforce atomic cross-worker CAS`
- **Previous Milestones in History:** `afc2022` (Phase 4A cross-worker persistence), `76b1cc6` (Phase 3 WebRTC persistence), `7a16dc4` (Phase 2 Redis fail-closed config), `edb7980` (Phase 1 session store reliability)
- **Diff Hygiene (`git diff --check`):** `exit 0` (`306 insertions(+), 51 deletions(-)` across `9` tracked files)
- **Tracked Modifications (`M`):**
  1. `.dockerignore` (recursive `**/*.db*`, `**/.env*`, `**/__pycache__` exclusions)
  2. `.env.staging.example` (`ADMIN_JWT_SECRET` & `ALLOWED_HOSTS` documentation placeholders)
  3. `Dockerfile` (`requirements-audio-fallbacks.txt` added to `COPY`)
  4. `backend/app/database/call_storage.py` (`_resolve_sqlalchemy_postgres_url()`, `PRAGMA busy_timeout=30000`, `WAL` check, `.init.lock` `fcntl.flock` + bounded lock retries)
  5. `backend/app/main.py` (`/health/dependencies` `active_store.health_check()` + `is_degraded` propagation & secret sanitization)
  6. `backend/app/services/hybrid_policy_engine.py` (added missing `Iterable` typing import)
  7. `backend/app/services/session_store.py` (`health_check()` on interface/memory/SQLite stores; SQLite `busy_timeout=30000` & checked `WAL` retry)
  8. `docker-compose.prod.yml` (`--maxmemory 512mb --maxmemory-policy noeviction`)
  9. `docker-compose.staging.yml` (`--maxmemory 512mb --maxmemory-policy noeviction`, `ALLOWED_HOSTS`, `ADMIN_JWT_SECRET`)
- **Untracked Files (`??`):**
  - `tests/test_phase7_production_readiness.py`
  - `docs/calling_agent/PHASE4B_STAGING_VALIDATION_PLAN.md`
  - `docs/calling_agent/PHASE4B_STAGING_VALIDATION_REPORT.md`
  - `docs/calling_agent/PHASE7_PRODUCTION_READINESS_REPORT.md`
  - `docs/calling_agent/PHASE8_FINAL_DOCKER_STAGING_REPORT.md`
- **Secret & Artifact Hygiene:** Verified zero `.env*` secrets, zero local `.db`/`.sqlite` binaries, zero real API keys/JWTs, and zero unrelated user changes in tracked diffs or untracked files. Nothing staged or committed.

---

## 2. Independent Code Review & Findings

### 2.1 Component Review Summary
- **Redis CAS & Session Persistence ([`session_store.py`](../../backend/app/services/session_store.py), [`conversation_manager.py`](../../backend/app/orchestrator/conversation_manager.py)):** Verified atomic Lua `_LUA_SAVE_CAS` (`KEYS[1]`, `SETEX`, `cjson.decode`, `CONFLICT_EXISTS`/`CONFLICT_STALE`/`CONFLICT_MISSING`/`CONFLICT_CORRUPT`) and bounded CAS retry loop (`mutate_and_save`) with generation IDs defending against delete/recreate ABA races and worker-local stale cache evictions.
- **Redis `noeviction` & Sizing ([`docker-compose.prod.yml`](../../docker-compose.prod.yml), [`docker-compose.staging.yml`](../../docker-compose.staging.yml)):** Confirmed all `citylinc:unified_session:*` (900s), `ContextEngine` (1800s), and rate-limit keys carry TTLs while `policy_broadcast` keys do not; `--maxmemory 512mb --maxmemory-policy noeviction` prevents silent session eviction (~2.5x headroom above 10,000 sessions at ~20 KB worst-case) and fails closed cleanly (`SessionStoreUnavailableError` -> HTTP `503` / WS `SESSION_STORE_UNAVAILABLE`).
- **Session Store Health Monitoring ([`main.py`](../../backend/app/main.py)):** `/health/dependencies` actively probes `active_store.health_check(timeout_seconds=1.5)`, checks `is_degraded`, exposes `checks.session_store` & `dependencies.session_store`, propagates Redis session unavailability/degradation into `checks.redis` and top-level `status`, and strips raw exceptions.
- **SQLite Multi-Worker Init & PostgreSQL Driver ([`call_storage.py`](../../backend/app/database/call_storage.py)):** `_resolve_sqlalchemy_postgres_url()` cleanly bridges SQLAlchemy 2.1+ (`psycopg` v3 default) with installed `psycopg2-binary`; POSIX `fcntl.flock` + `busy_timeout=30000` + WAL check + retries eliminated first-boot worker `database is locked` failures in Phase 8.
- **Container & Compose ([`Dockerfile`](../../Dockerfile), [`Dockerfile.prod`](../../Dockerfile.prod), [`.dockerignore`](../../.dockerignore)):** Staging `Dockerfile` and recursive `.dockerignore` passed Phase 8 build inspection with zero leaked `.env` or `.db` files; `Dockerfile.prod` builds React SPA, runs as non-root `appuser` (`UID 1000`), and starts 4 Uvicorn workers with `--proxy-headers`.
- **Routes, Security, & Error Recovery (`rest_routes.py`, `websocket_routes.py`, `webrtc_routes.py`, `voicelink_routes.py`):** Verified fail-closed HTTP `409` / `503`, WS `SESSION_CONFLICT` / `SESSION_STORE_UNAVAILABLE`, WebRTC ownership + cleanup serialization + ContextEngine reset ordering, VoiceLink prewarm inheritance, `TrustedHostMiddleware`, strict prod/staging CORS, and HS256 JWT secrets.

### 2.2 Categorized Findings

| Severity | Finding | Evidence / Impact |
|---|---|---|
| **CRITICAL** | None found in codebase CAS, auth, or session lifecycle paths | All Phase 4B–8 CAS, outage, conflict, and secret hygiene checks passed |
| **HIGH** | **`docker-compose.prod.yml` does not mount a persistent volume for `/app/data/call_records.db`** | [`call_storage.py`](../../backend/app/database/call_storage.py#L692-L704) reads `daily_call_counters`, `call_records`, `admin_users`, `admin_sessions`, `complaints`, and `admin_audit_logs` from SQLite (`_sync_to_postgres` is write-side replication only), while [`docker-compose.prod.yml`](../../docker-compose.prod.yml#L40-L43) only mounts `tts_cache_data`, `audio_cache_data`, and `app_logs`. Recreating `citylinc-prod-backend` wipes container-local `/app/data/call_records.db` |
| **HIGH** | **Uncommitted changes + untested `Dockerfile.prod` post-Phase 7 + unverified VPS/Apache edge** | Working tree has `9` modified tracked files; Phase 8 verified `Dockerfile` (staging) rather than `Dockerfile.prod`; live VPS `.env.production`, Apache/cPanel reverse proxy, and SSL for `callingagent.sarafoodsnsk.com` are `NOT VERIFIED` |
| **MEDIUM** | **Repo contains Nginx deployment config only (`deploy/nginx/citylinc.conf`), not Apache/cPanel vhost config** | Repo assumes Nginx (`deploy/ALMALINUX_8_PRODUCTION_GUIDE.md`); deploying behind Apache/cPanel on `callingagent.sarafoodsnsk.com` requires explicit `mod_proxy_wstunnel` + `ProxyPreserveHost On` + HTTPS header forwarding |
| **MEDIUM** | **Fail-open default when `VOICELINK_AUTH_TOKEN` is unset** | [`voicelink_routes.py`](../../backend/app/api/voicelink_routes.py#L178-L181) permits unauthenticated `/incoming` webhooks if `VOICELINK_AUTH_TOKEN` / `TELEPHONY_AUTH_TOKEN` is blank; production `.env.production` must configure a strong token |
| **LOW** | **`.dockerignore` omits `**/node_modules`** | Causes larger `Dockerfile.prod` build context transfer if local `frontend/node_modules` exists (Stage 1 runs `npm ci` cleanly regardless) |
| **LOW** | **Pre-existing host-env sensitivity in 2 security tests (`test_c01`, `test_m03`) & Compose `version` warning** | `load_environment_files()` loads developer `backend/.env` during clean-env tests; `docker-compose.staging.yml` retains legacy `version: '3.8'` header |

---

## 3. Production Deployment Preflight Checklist

### 3.1 Required Production Environment Variable Names (Values Never Printed)
From [`.env.production.example`](../../.env.production.example) & [`config.py`](../../backend/app/core/config.py):
- **Core Runtime:** `ENVIRONMENT` (`production`), `SESSION_STORE_BACKEND` (`redis`), `HOST` (`0.0.0.0`), `PORT` (`8000`), `DEBUG` (`false`), `DEFAULT_LANGUAGE` (`mr-IN`), `UVICORN_WORKERS` (`4`)
- **Domain & Proxy Security (Fail-Closed):** `ALLOWED_ORIGINS` (`https://callingagent.sarafoodsnsk.com`), `ALLOWED_HOSTS` (`callingagent.sarafoodsnsk.com,127.0.0.1,localhost`), `ADMIN_TRUSTED_PROXY_IPS` (`127.0.0.1,172.16.0.0/12`)
- **Cryptographic Secrets:** `ADMIN_JWT_SECRET` (`>= 32` chars, `>= 8` unique chars), `POLICY_ADMIN_API_KEY` (`>= 16` chars), `REDIS_PASSWORD` (URL-safe unreserved chars `[A-Za-z0-9._~-]+`, `>= 12` chars)
- **Admin Bootstrap:** `ADMIN_BOOTSTRAP_ENABLED` (`true` for initial boot only -> flip `false` immediately after seeding/login), `ADMIN_BOOTSTRAP_USERNAME`, `ADMIN_BOOTSTRAP_PASSWORD` (`>= 12` non-default chars), `ADMIN_BOOTSTRAP_EMAIL`, `ADMIN_TOKEN_EXPIRE_MINUTES`
- **Database:** `DATABASE_URL` (PostgreSQL URL; normalized to `postgresql+psycopg2://` if needed)
- **AI & Telephony:** `SARVAM_API_KEY`, `SARVAM_BASE_URL`, `SARVAM_STT_MODEL`, `SARVAM_TTS_MODEL`, `SARVAM_TTS_SPEAKER`, `GEMINI_API_KEY` / `GROQ_API_KEY` / `OPENAI_API_KEY`, `TELEPHONY_AUTH_TOKEN`, `VOICELINK_AUTH_TOKEN`, `VOICELINK_INBOUND_DID`, `EXOTEL_ACCOUNT_SID`, `EXOTEL_API_KEY`, `EXOTEL_API_TOKEN`, `EXOTEL_SUBDOMAIN`, `MAX_CONNECTED_CALLS_PER_DAY`, `MAX_CALL_DURATION_SECONDS`, `CALL_LIMIT_RESET_TIMEZONE`, `PILOT_MODE_ENABLED`

### 3.2 Required Docker Images & Services ([`docker-compose.prod.yml`](../../docker-compose.prod.yml), [`Dockerfile.prod`](../../Dockerfile.prod))
- **`citylinc-redis` (`citylinc-prod-redis`):** `redis:7-alpine`, bridge-only (`citylinc-prod-net`, zero host port exposure), persistent volume `redis_prod_data:/data`, `--requirepass`, `--appendonly yes`, `--maxmemory 512mb --maxmemory-policy noeviction`.
- **`citylinc-backend` (`citylinc-prod-backend`):** Built from multi-stage `Dockerfile.prod` (Node `20-alpine` admin build + Python `3.11-slim` non-root `appuser` UID `1000`, `ffmpeg`, `requirements-prod.txt`), bound to loopback `127.0.0.1:8000:8000`, `UVICORN_WORKERS=4` with `--proxy-headers`, depends on `citylinc-redis` (`service_healthy`). *(Note High Finding #1: mount dedicated persistent volume for `/app/data/call_records.db` or verify DB storage strategy before cutover.)*

### 3.3 Redis Persistence & Memory Operational Thresholds
- `--appendonly yes`, `--maxmemory 512mb`, `--maxmemory-policy noeviction`.
- Monitor Redis `INFO memory`, `INFO persistence`, `INFO clients`: alert `WARN` at `>= 75%` (`384 MB`), `CRITICAL` at `>= 90%` (`460 MB`) or `rejected_connections > 0`, `PAGE` on `evicted_keys > 0` or `aof_last_write_status != ok`.

### 3.4 Apache / cPanel Reverse Proxy Requirements (`callingagent.sarafoodsnsk.com` — `NOT VERIFIED`)
Because the VPS target uses **Apache/cPanel** (whereas repo [`deploy/nginx/citylinc.conf`](../../deploy/nginx/citylinc.conf) targets Nginx):
- Enable Apache modules: `mod_proxy`, `mod_proxy_http`, `mod_proxy_wstunnel`, `mod_rewrite`, `mod_headers`, `mod_ssl`.
- On AlmaLinux/RHEL with SELinux Enforcing, verify `setsebool -P httpd_can_network_connect 1`.
- Preserve upstream host and client scheme headers inside the HTTPS VirtualHost (`127.0.0.1:8000` target):
  - `ProxyPreserveHost On` *(required for FastAPI `TrustedHostMiddleware`)*
  - `RequestHeader set X-Forwarded-Proto "https"`
- Configure WebSocket upgrade routing **before** general HTTP `/` proxy rules for `/api/telephony/exotel/stream` and `/ws/`:
  - `RewriteEngine On` / `RewriteCond %{HTTP:Upgrade} websocket [NC]` / `RewriteCond %{HTTP:Connection} upgrade [NC]` -> `ws://127.0.0.1:8000%{REQUEST_URI}` (`P,L`) + extended proxy timeout (`ProxyTimeout 300`, `TimeOut 300`) to prevent mid-call Exotel drops.
- Standard HTTP `ProxyPass / http://127.0.0.1:8000/` and `ProxyPassReverse / http://127.0.0.1:8000/`.
- Limit upload size (`LimitRequestBody` >= 15 MB matching Nginx `client_max_body_size 15M`).

### 3.5 Domain & SSL Verification Checklist (`callingagent.sarafoodsnsk.com` — `NOT VERIFIED`)
- [ ] DNS `A`/`AAAA` resolves `callingagent.sarafoodsnsk.com` to target VPS IP.
- [ ] Valid TLS certificate chain (`openssl s_client -connect callingagent.sarafoodsnsk.com:443 -servername callingagent.sarafoodsnsk.com` / AutoSSL/Certbot) with HTTP->HTTPS redirect.
- [ ] WebSocket WSS handshake succeeds on `wss://callingagent.sarafoodsnsk.com/ws/conversation` and `wss://callingagent.sarafoodsnsk.com/api/telephony/exotel/stream`.
- [ ] `Host: callingagent.sarafoodsnsk.com` returns `200` on `/health`, while spoofed `Host` headers return `400`.

### 3.6 Backup & Rollback Procedure
- Follow [`docs/operations/rollback_procedure.md`](../operations/rollback_procedure.md) (**SOP-RB-01**, RTO `< 60s` SIP diversion / `< 5m` container revert) and [`docs/operations/backup_and_disaster_recovery.md`](../operations/backup_and_disaster_recovery.md) (**SOP-BDR-01**):
  1. Take pre-deploy snapshots: SQLite online backup (`VACUUM INTO`), Redis `BGSAVE` / `appendonly.aof` volume snapshot, and PostgreSQL dump.
  2. Keep Exotel emergency PSTN diversion ready (`/api/telephony/exotel/emergency-diversion` with `X-Admin-Key`).
  3. Tag known-good release commit in git before deploying (`docker compose -f docker-compose.prod.yml up -d --force-recreate citylinc-backend` to revert).
  4. Verify Redis `INFO persistence` (`aof_enabled:1`, `aof_last_write_status:ok`) before clearing any corrupted keyspace.

### 3.7 Health Checks & Post-Deployment Smoke Tests
1. Run `python scripts/deployment_preflight.py` against production env before container start.
2. Verify all 4 probes return `HTTP 200` over `127.0.0.1:8000` and `https://callingagent.sarafoodsnsk.com`:
   - `/health`, `/health/live`, `/health/ready`, `/health/dependencies` (`checks.redis == "healthy"`, `checks.session_store == "healthy"`, `checks.gtfs_dataset == "healthy"`).
3. Run controlled smoke validation (`scripts/run_staging_concurrency_validation.py` adapted cleanly with `BACKEND_URL=https://callingagent.sarafoodsnsk.com`, verifying 4-worker convergence on `/api/policies/status`, Admin Console `/admin/` login, and `ADMIN_BOOTSTRAP_ENABLED=false` lockdown).

---

## 4. Remaining Blockers Before VPS Deployment Approval

1. **Resolve HIGH Finding — Persist `/app/data/call_records.db` in `docker-compose.prod.yml`:** Mount a persistent Docker volume at `/app/data` (or refactor `CallStorageEngine` reads to authoritative PostgreSQL) so container recreates do not erase SQLite operational tables (`admin_users`, `daily_call_counters`, `call_records`, `complaints`, `admin_audit_logs`).
2. **Commit & Tag Approved Phase 7/8 Changes:** Review, stage, commit, and tag clean repo state (eliminating uncommitted working-tree state).
3. **Verify `Dockerfile.prod` Build & Preflight:** Build `Dockerfile.prod` cleanly against `.dockerignore` and pass `scripts/deployment_preflight.py` on the target `.env.production`.
4. **Verify Live VPS Environment:** Inspect `.env.production` (including non-empty `VOICELINK_AUTH_TOKEN`, `ADMIN_TRUSTED_PROXY_IPS`, `ALLOWED_HOSTS`), Apache/cPanel WebSocket proxy config, SELinux `httpd_can_network_connect`, and TLS certificate on `callingagent.sarafoodsnsk.com`.
