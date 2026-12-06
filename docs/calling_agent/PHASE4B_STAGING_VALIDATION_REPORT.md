# Phase 4B — Staging Validation Report (Atomic Session CAS | Redis 7.4.12 | 4-Worker Stack)

**Validation Timestamp:** `2026-12-06T15:30:38+05:30` (Asia/Kolkata)  
**Target Environment:** Isolated Local Docker Staging (`phase4b_staging`: `citylinc-phase4b-backend` on `127.0.0.1:18000` + `citylinc-phase4b-redis` Redis `7.4.12` AOF)  
**Code Baseline:** `c2ff205` (`fix(session): enforce atomic cross-worker CAS`) + authorized 1-token startup fix in [`backend/app/services/hybrid_policy_engine.py`](../../backend/app/services/hybrid_policy_engine.py#L27) (`Iterable` import)  

## Final Verdict

**STAGING VALIDATION PASSED WITH LIMITATIONS**

All live Redis `7.4.12` Lua `_LUA_SAVE_CAS` checks, multi-process concurrency races, route conflict/outage error contracts (`409` / `503` / `SESSION_CONFLICT` / `SESSION_STORE_UNAVAILABLE`), WebRTC reconnect/cleanup/ABA guards, VoiceLink cross-process pre-warming, and Phase 1–4B unit regression suites passed cleanly against the isolated 4-worker staging stack. The verdict is qualified with limitations because local container startup required an authorized scratch Dockerfile/Compose override plus the uncommitted `Iterable` typing import, outage injection used a real local TCP proxy rather than stopping the Redis container, 2 host-exposed-Redis E2E tests were skipped by environment isolation, and remote VPS/production configuration remains unverified.

---

## 1. Environment & Stack Evidence

| Component | Observed State | Evidence |
|---|---|---|
| **Compose Project** | `phase4b_staging` | Isolated bridge `phase4b_staging_citylinc-network`, volume `phase4b_staging_redis_staging_data` |
| **Redis Container** | `citylinc-phase4b-redis` (`07bfc2cb518c`) | `redis:7-alpine`, **`redis_version: 7.4.12`**, `redis_mode: standalone`, `aof_enabled: 1`, `aof_last_write_status: ok`, `maxmemory_policy: noeviction`, `Health: healthy`, zero host ports (`6379/tcp` internal) |
| **Backend Container** | `citylinc-phase4b-backend` (`cf9ceedaf409`) | Running on `0.0.0.0:18000->8000/tcp`, `ENVIRONMENT=staging`, `SESSION_STORE_BACKEND=redis`, `RestartCount: 0` |
| **Uvicorn Workers** | **4 active workers** | Master `PID 1` + worker PIDs `8`, `9`, `10`, `31` (`worker_8`, `worker_9`, `worker_10`, `worker_31` converged on `citylinc:policy:reload` gen `1`) |
| **Isolation Preservation** | Verified intact | `citylinc-staging-redis` (`c82fa0ffa090`), `citylinc-staging-backend` (`6a6c15689016`), `calling_agent_vinu_citylinc-network`, `calling_agent_vinu_redis_staging_data`, `task-20270` (PID `18464` on `127.0.0.1:8000`), `task-20011` (`cloudflared`), and host `data/call_records.db` (`SHA256: 59C3368AA58D750673BF9072B1043C55846FFCF02B04826B245AA85F0131B0AB`) untouched |

---

## 2. Phase 2 — Live Redis `7.4.12` Lua `_LUA_SAVE_CAS` Results

Executed directly inside `citylinc-phase4b-backend` against live `citylinc-phase4b-redis` (`7.4.12`, zero `FakeLuaRedisClient` substitution; `exit code = 0`, `duration = 6.26s`):

| Test Area | Result | Observed Evidence |
|---|---|---|
| **Create-if-absent & Duplicate Create** | **PASS** | Initial `save_cas(..., v=0, gen=G1)` returned `v=1`; duplicate create with `v=0` raised `SessionConflictError` (`CONFLICT_EXISTS`) |
| **Correct vs Stale `state_version`** | **PASS** | `v=1 -> v=2` committed; re-using `expected_version=1` raised `SessionConflictError` (`CONFLICT_STALE`) leaving Redis at `v=2` |
| **Incorrect `generation_id`** | **PASS** | Matching `v=2` with wrong `expected_generation` raised `SessionConflictError` (`CONFLICT_STALE`) |
| **Concurrent Raw CAS Writers (8 threads)** | **PASS** | Barrier-synchronized 8 threads on `expected_version=2`: exactly **1 win** and **7 `CONFLICT_STALE` conflicts** (zero silent overwrites) |
| **Concurrent Multi-Process `mutate_and_save` (6 OS processes)** | **PASS** | Independent child PIDs `[70, 71, 72, 73, 74, 75]` executed `mutate_and_save` on same key -> `final_version=7`, all **6 distinct messages preserved** |
| **Missing Key & Delete/Recreate ABA Protection** | **PASS** | Update on deleted key raised `CONFLICT_MISSING` (not recreated); recreate (`new_gen != old_gen`) caused both direct `save_cas` (`CONFLICT_STALE`) and `ConversationManager.mutate_and_save` (`recreated with a new generation`) to reject stale handle |
| **Malformed JSON & Legacy Unversioned Records** | **PASS** | `"{not-valid-json"` and `"123"` returned safe Lua `CONFLICT_CORRUPT` (`SessionConflictError`); legacy JSON without `state_version`/`generation_id` loaded at `v=0, gen=""` and atomically upgraded to `v=1` |
| **TTL Refresh & Natural Expiry** | **PASS** | `ttl_seconds=2`: mid-window `get()` refreshed TTL (`>=1s`); after `2.4s` Redis naturally expired key (`get() -> None`), next update raised `CONFLICT_MISSING` |
| **Redis Outage & Recovery (Live TCP Proxy -> Redis 7.4.12)** | **PASS** | Stopping proxy raised `SessionStoreUnavailableError` + `is_degraded=True` (`health_check` -> `unhealthy`); restoring proxy recovered `health_check` -> `healthy`, `is_degraded=False`, `save_cas` -> `v=2` |

---

## 3. Phases 3 & 4 — Multi-Process Concurrency, Routes & Conflict Validation

### 3.1 Live 4-Worker Stack Probes (`http://127.0.0.1:18000` & `ws://127.0.0.1:18000`)
Executed directly against the running 4-worker `citylinc-phase4b-backend` container (`exit code = 0`, `duration = 6.45s`):
- **Worker Distribution (`/api/policies/status` x24):** Observed multiple distinct OS worker IDs (`worker_9_a3e83d8f`, `worker_10_43b2afe2`, `worker_31_e0546088`) returning `HTTP 200` with convergent policy generation.
- **Sequential Multi-Turn `POST /api/chat`:** 2 turns on same `session_id` persisted atomically in live Redis (`state_version=5`, `turn_id=2`, `history_len=4`).
- **Concurrent 4-Request `POST /api/chat` Burst on Same `session_id`:**
  - Returned **`http_statuses = [409, 409, 409, 200]`** and persisted **`state_version=13`, `turn_id=6`, `history_len=9`** (`4` user turns added + `1` winning latest assistant reply).
  - Superseded in-flight turns (`turn 3, 4, 5`) detected `turn_id != current_turn_id` and returned **HTTP `409 Conflict`**, proving stale workers cannot append/deliver obsolete assistant responses.
- **Live WebSocket `/ws/conversation`:** Received `ready` + `pong` frames cleanly (`interrupt` persisted and clean disconnect removed session key).

### 3.2 Multi-Process Route Contention, Outage & Lifecycle Harness (Against Live Redis `7.4.12`)
Executed inside `citylinc-phase4b-backend` using independent OS child processes and proxied live Redis `7.4.12` (`exit code = 0`, `duration = 13.87s`):
- **A. Multi-Process REST `/api/chat` Contention (`PIDs 219, 220`):** Both `HTTP 200`, `final_version=5`, consistent `generation_id`.
- **B. WebSocket Mid-Session Interrupt Persistence & Conflict Frames:**
  - Mid-session `interrupt` committed `is_interrupted=True` (`v=3`) into Redis before disconnect; clean close deleted session key.
  - Conflict paths emitted exact structured JSON `{"type": "error", "code": "SESSION_CONFLICT", "message": "Session state conflict; please retry."}`.
- **C. Live TCP Proxy Outage During Concurrent Routes & Forced 409/503 Contracts:**
  - During Redis TCP drop: `POST /api/chat` -> **`HTTP 503`**, `POST /api/webrtc/offer` -> **`HTTP 503`**, WebSocket `/ws/conversation` -> **`{"type": "error", "code": "SESSION_STORE_UNAVAILABLE", "message": "Session temporarily unavailable"}`**.
  - On proxy restore: `POST /api/chat` immediately recovered to **`HTTP 200`**.
  - On CAS retry exhaustion: `POST /api/chat` -> **`HTTP 409`**, `POST /api/webrtc/offer` -> **`HTTP 409`**.
- **D. WebRTC Reconnect Ownership, Delayed Cleanup Race, Stale Output Suppression & ABA (`PID 237` takeover):**
  - After Worker 2 committed `conn_B` over Worker 1's `conn_A`, delayed `_cleanup_webrtc_session` logged skip (`superseded by newer connection/generation`) leaving `conn_B` & `v` intact; stale `conn_A` turn suppressed (`0` assistant frames emitted); delete/recreate (`G1 -> G2`) rejected `G1` write with `SessionConflictError`.
- **E. VoiceLink Prewarm & Stream Inheritance Across Independent Processes (`PID 238 -> PID 240`):**
  - `POST /api/telephony/exotel/incoming` (`HTTP 200`, `prewarmed_v=2`) persisted `caller_phone` + `generation_id` to Redis; separate `/api/telephony/exotel/stream` process inherited identical `caller_phone` & `generation_id` before clean teardown.

*(Cleanup verified afterwards: `FINAL_REDIS_DBSIZE=0`, `PING=True`.)*

---

## 4. Phase 5 — Health Endpoints & Operational Configuration Audit

1. **`/health`, `/health/live`, `/health/ready`, `/health/dependencies` (`127.0.0.1:18000`):** All returned `HTTP 200`.
2. **`/health/dependencies` Audit ([`backend/app/main.py`](../../backend/app/main.py#L296-L350)):**
   - **Finding Confirmed:** `health_dependencies()` queries **`context_engine.get_health_status()` only** for `checks.redis` and `dependencies.redis`. It does **not** invoke `session_store.health_check()` ([`backend/app/services/session_store.py`](../../backend/app/services/session_store.py#L722)) or inspect `session_store.is_degraded`. Consequently, if `RedisSessionStore` degrades independently of `ContextEngine`, `/health/dependencies` still reports `"redis": "healthy"`.
3. **Production Memory & Eviction Policy Risk ([`docker-compose.prod.yml`](../../docker-compose.prod.yml#L9-L10)):**
   - Staging `citylinc-phase4b-redis` runs `maxmemory=0`, `maxmemory-policy=noeviction`.
   - Production [`docker-compose.prod.yml`](../../docker-compose.prod.yml#L9-L10) configures `--maxmemory 256mb --maxmemory-policy allkeys-lru`. Under 256 MB pressure, `allkeys-lru` can evict active `citylinc:unified_session:*` keys mid-session, inducing unexpected `CONFLICT_MISSING` (`SessionConflictError`) failures and sudden conversation loss.

---

## 5. Phase 6 — Regression Suite Results

| Batch | Suites Included | Results | Duration | Exit Code | Failure/Skip Classification |
|---|---|---|---|---|---|
| **Batch 1** | `test_phase4b_concurrency_cas.py`, `test_phase4a_cross_worker_persistence.py`, `test_webrtc_session_persistence.py`, `test_session_store_reliability.py`, `test_phase4_session_lifecycle.py`, `test_phase1_p0_call_lifecycle.py`, `test_phase2_redis_config_and_preflight.py`, `test_phase3_resilience.py` | **122 passed**, 0 failed, 0 skipped | `13.11s` | `0` | None |
| **Batch 2** | `test_multi_process_cluster.py`, `test_real_redis_cluster_e2e.py`, `test_redis_multi_worker_broadcast.py`, `test_webrtc_pipeline.py`, `test_voicelink_telephony_suite.py`, `test_hybrid_policy_rag_architecture.py`, `test_production_load_and_concurrency.py` | **65 passed**, 0 failed, **2 skipped** | `41.23s` | `0` | **Environment-dependent skips (2):** `test_real_redis_cluster_e2e.py` skips when host port `6379` is not published (`citylinc-phase4b-redis` kept internal-only per security policy) |
| **Combined** | 15 regression suites | **187 passed**, 0 failed, **2 skipped** | `54.34s` | `0` | 0 new/pre-existing/infra failures |

---

## 6. Remaining Production Blockers

Production deployment **MUST REMAIN BLOCKED** until the following items are resolved:

1. **`docker-compose.prod.yml` Redis Eviction Policy & Sizing (`HIGH`):** Review `--maxmemory 256mb --maxmemory-policy allkeys-lru` vs `volatile-lru` / `noeviction` + memory sizing so active `citylinc:unified_session:*` keys are never silently evicted under memory pressure.
2. **`/health/dependencies` Session Store Blind Spot (`HIGH`):** Include `session_store.health_check()` / `session_store.is_degraded` in [`backend/app/main.py`](../../backend/app/main.py#L296-L350) so Redis session outages surface accurately in dependency readiness probes.
3. **Repository Container/Packaging & Startup Alignment (`MEDIUM/HIGH`):**
   - Commit the authorized `Iterable` import fix in [`backend/app/services/hybrid_policy_engine.py`](../../backend/app/services/hybrid_policy_engine.py#L27) (currently modified in working tree, uncommitted).
   - Align staging [`Dockerfile`](../../Dockerfile#L17) to copy `requirements-audio-fallbacks.txt` (already present in [`Dockerfile.prod`](../../Dockerfile.prod#L29)), update [`.dockerignore`](../../.dockerignore#L7) from `*.db` to `**/*.db` so host dev SQLite DBs never enter container build contexts, and ensure [`docker-compose.staging.yml`](../../docker-compose.staging.yml) receives `ADMIN_JWT_SECRET` and `ALLOWED_HOSTS`.
   - Note cold-start observation: initial worker `[11]` hit `sqlite3.OperationalError: database is locked` on simultaneous 4-worker first-time SQLite DB creation when `DATABASE_URL`/`psycopg` were absent (auto-recovered via Uvicorn respawn `[31]`, mitigated in prod when PostgreSQL `DATABASE_URL` is configured, though [`requirements-prod.txt`](../../requirements-prod.txt) uses `psycopg2-binary` while storage logs missing `psycopg`).
4. **Remote VPS & Production Edge (`NOT VERIFIED`):** VPS runtime, `.env.production`, SSL/proxy configuration for `callingagent.sarafoodsnsk.com`, and live Redis in production remain unverified.
