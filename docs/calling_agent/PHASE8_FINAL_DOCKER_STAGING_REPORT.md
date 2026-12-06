# Phase 8 — Final Docker Staging Verification Report

**Timestamp:** `2026-12-06T15:47:01+05:30` (Asia/Kolkata)  
**Isolated Project:** `phase8_staging` (`citylinc-phase8-backend` on `127.0.0.1:28000` + `citylinc-phase8-redis` Redis `7.4.12`)  
**Code Under Test:** `c2ff205` + uncommitted Phase 7 changes (`Dockerfile`, `.dockerignore`, `docker-compose.staging.yml`, `.env.staging.example`, `backend/app/main.py`, `backend/app/services/session_store.py`, `backend/app/database/call_storage.py`, `backend/app/services/hybrid_policy_engine.py`, `docker-compose.prod.yml`)

## Final Verdict

**FINAL STAGING VERIFIED WITH LIMITATIONS**

Every fresh-image build, recursive `.dockerignore` exclusion, 4-worker Uvicorn cold-start, SQLite concurrent boot, Redis `7.4.12` (`512mb`, `noeviction`, AOF) CAS race, `/health/dependencies` session-store outage detection & recovery, live `:28000` REST/WebSocket/WebRTC/VoiceLink route smoke check, and targeted Phase 2–7 pytest regression suite passed with **`exit code 0`**. Limitations reflect clean local scope boundaries: isolated port/container naming via a scratch Compose override + in-memory `ADMIN_JWT_SECRET`, `pytest` executed from host rather than inside the stripped production runtime image (`No module named pytest`), uncommitted local workspace state pending commit approval, and remote VPS/production (`callingagent.sarafoodsnsk.com`) unverified (`NOT VERIFIED`).

---

## 1. Fresh Build, Compose Config & Image Isolation

| Check | Command (Redacted) | Exit Code | Duration | Verified Outcome |
|---|---|---|---|---|
| **Compose Config** | `docker compose -p phase8_staging --project-directory . --env-file .env.staging -f docker-compose.staging.yml -f <scratch/docker-compose.phase8.override.yml> config --format json` | `0` | `<2s` | Resolved `phase8_staging`, `phase8_staging_citylinc-network`, `phase8_staging_redis_staging_data`, `Dockerfile`, `28000:8000`, `--maxmemory 512mb --maxmemory-policy noeviction`, `ADMIN_JWT_SECRET`, `ALLOWED_HOSTS=localhost,127.0.0.1,citylinc-phase8-backend` |
| **Fresh Image Build & Start** | `docker compose -p phase8_staging ... up -d --build` (via Python `subprocess.run` with in-memory `ADMIN_JWT_SECRET`) | `0` | `143.23s` | Built `phase8_staging-citylinc-backend:latest` directly from repo `Dockerfile` + `.dockerignore` (`1.90MB` build context), started `citylinc-phase8-redis` (healthy) and `citylinc-phase8-backend` |
| **Recursive `.dockerignore` Audit** | `docker run --rm --entrypoint sh phase8_staging-citylinc-backend:latest -c "... find /app ..."` | `0` | `<2s` | **Verified clean image:** `[env_files]` contained only `/app/.env.example`, `/app/.env.production.example`, `/app/.env.staging.example`, `/app/backend/.env.example` (zero `.env` / `backend/.env` / `.env.staging`); `[db_files]` empty (zero `*.db*` / `*.sqlite*`); `[pycache_or_pyc_count]` = `0` |

---

## 2. Runtime Health, Workers, Redis `7.4.12` & Cold-Start Behavior

- **Containers Running:**
  - `51a09aab7b2b` | `citylinc-phase8-backend` | `Up 2 minutes` | `0.0.0.0:28000->8000/tcp`, `[::]:28000->8000/tcp` (`RestartCount: 0`)
  - `06f3373f6e51` | `citylinc-phase8-redis` | `Up 2 minutes (healthy)` | `6379/tcp` internal only (`RestartCount: 0`, zero host port exposure)
- **Uvicorn Worker PIDs (`/proc` inside `citylinc-phase8-backend`):**
  - Master `PID 1` (`python -m uvicorn backend.app.main:app --host 0.0.0.0 --port 8000 --workers 4`)
  - Resource tracker `PID 7`
  - **4 active worker processes:** `PID 8`, `PID 9`, `PID 10`, `PID 11` (`worker_8_9af51e55`, `worker_9_4fdce2db`, `worker_10_da834be9`, `worker_11_1df8c36b`)
- **Cold-Start Log Verification:**
  - **4/4 workers** logged `[Startup Verified]` and `Application startup complete.` on first boot.
  - **0** `Child process [...] died`, **0** `database is locked`, **0** `NameError`, **0** `No module named 'psycopg'`, **0** `default bootstrap credential` errors.
- **Redis `7.4.12` State & Policy:**
  - `PING: true`, `redis_version: 7.4.12`, `aof_enabled: 1`, `aof_last_write_status: ok`, `maxmemory: 536870912` (`512mb`), `maxmemory_policy: noeviction`, `FINAL_REDIS_DBSIZE: 0`.
- **Health Endpoints (`http://127.0.0.1:28000`, all `HTTP 200`):**
  - `/health`, `/health/live`, `/health/ready`, and `/health/dependencies` (`checks.redis == "healthy"`, `checks.session_store == "healthy"`, `dependencies.session_store.backend == "redis"`, `max_connections: 50`).

---

## 3. Verification Suite Results (Phase 8 Execution)

### 3.1 Container-Native CAS, Outage `/health/dependencies` & POSIX SQLite Boot (`exit 0`, `3.54s`)
Executed inside `citylinc-phase8-backend` against live `citylinc-phase8-redis` (`7.4.12`):
- **Multi-Process Redis CAS:** 6 independent OS child processes (`PIDs 79..84`) executed `ConversationManager.mutate_and_save` concurrently -> `cas_final_version: 7`, all 6 turns preserved.
- **Real TCP Proxy Redis Outage & Live `/health/dependencies` Detection:**
  - Healthy -> `checks.redis == "healthy"`, `checks.session_store == "healthy"`.
  - TCP Proxy Stopped (`save_cas` raised `SessionStoreUnavailableError`, `is_degraded=True`) -> `/health/dependencies` reported **`checks.redis == "unavailable"`, `checks.session_store == "unavailable"`, `status == "degraded"`, `connected == false`** even with `ContextEngine` healthy.
  - TCP Proxy Restored -> `/health/dependencies` automatically recovered to `checks.redis == "healthy"`, `checks.session_store == "healthy"`, `status == "healthy"`.
- **POSIX 4-Process Concurrent SQLite Initialization:** 4 simultaneous worker processes initialized `/tmp/.../p8_race.db` (`CallStorageEngine` + `SharedSQLiteSessionStore` + `save_cas`) -> exit codes **`[0, 0, 0, 0]`**.

### 3.2 Live 4-Worker Route Smoke Tests (`http://127.0.0.1:28000`, `exit 0`, `9.63s`)
- **`TrustedHostMiddleware` Rejection:** `GET /health/live` with `Host: evil.attacker.example` -> **`HTTP 400`**.
- **Cluster Worker Convergence:** 32 requests to `/api/policies/status` hit distinct workers (`worker_8_9af51e55`, `worker_9_4fdce2db`, `worker_11_1df8c36b`, `HTTP 200`).
- **REST `POST /api/chat` Sequential + 4-Request Burst:** Burst returned **`[409, 409, 200, 409]`** with `state_version: 11` committed in Redis.
- **WebSocket `/ws/conversation`:** `ready`, `ping -> pong`, mid-session `interrupt` (`v=3`, `is_interrupted=True` in Redis), clean close cleanup.
- **WebRTC `/api/webrtc/status`, `/offer`, `/close`:** `has_aiortc=true`, real `aiortc` SDP offer -> **`HTTP 200`**, `active_connection_id` persisted in Redis -> `/close` returned `closed`.
- **VoiceLink `/api/telephony/exotel/incoming` -> `/stream`:** Pre-warmed `v=2` (`caller_phone=+919823456789`) inherited across `/stream` WebSocket start event with matching `generation_id`.

### 3.3 Targeted Phase 2–7 Pytest Regression Suite (`exit 0`, `11.84s`)
Executed `python -m pytest tests/test_phase7_production_readiness.py tests/test_phase4b_concurrency_cas.py tests/test_phase4a_cross_worker_persistence.py tests/test_webrtc_session_persistence.py tests/test_session_store_reliability.py tests/test_phase4_session_lifecycle.py tests/test_phase2_redis_config_and_preflight.py -v --tb=short`:
- **Result:** **`115 passed, 0 failed, 0 skipped`** (`exit 0`).

---

## 4. Preservation & Limitations

- **Untouched Environment Confirmation:** Existing `citylinc-staging-*`, `citylinc-phase4b-*` (`18000`), `redis-local`, `n8n`, `task-20270` (`PID 18464`, port `8000`), `task-20011` (`cloudflared`), host `data/call_records.db` (`SHA256: 59C3368AA58D750673BF9072B1043C55846FFCF02B04826B245AA85F0131B0AB`), `.env*`, and source files were all preserved unchanged during Phase 8.
- **Limitations:**
  1. `pytest` is intentionally absent from the runtime image (`requirements-prod.txt`), so `115 passed` unit/integration tests ran on host while live container probes & `:28000` route smoke tests exercised the rebuilt image directly.
  2. Port/container-name isolation used scratch override `docker-compose.phase8.override.yml` + in-memory `ADMIN_JWT_SECRET` so running containers remained untouched.
  3. Phase 7 + Phase 8 working-tree edits await explicit commit approval; VPS / `.env.production` / `callingagent.sarafoodsnsk.com` remain `NOT VERIFIED`.
