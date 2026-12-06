# Phase 4B — Staging Validation Plan (Atomic Session CAS | Redis 7 | Multi-Worker Concurrency)

**Repository:** `calling_agent_vinu`  
**Branch:** `main`  
**Validated Code Baseline:** `c2ff205` (`fix(session): enforce atomic cross-worker CAS`)  
**Scope:** Verification-first staging validation plan covering live Redis 7 Lua CAS execution, 4-worker Uvicorn concurrency, route-level persistence, health/operational configuration checks, failure/recovery drills, and production readiness blockers.  
**Status:** Phase 0 (Baseline Verification) and Phase 1 (Local Staging Environment Audit & Plan) complete. **Execution of Phases 2–7 is GATED on explicit user approval.**

---

## 1. Environment Inventory

### 1.1 Locally Verified Repository & Host Facts

| Component | Verified Value / Config | Source |
|---|---|---|
| Git branch & HEAD | `main` @ `c2ff205` (`fix(session): enforce atomic cross-worker CAS`), clean tree | Local `git` CLI |
| Local Python runtime | `Python 3.14.7` | Local `python --version` |
| Container Python runtime | `python:3.11-slim` (`appuser`, UID `1000`) | [`Dockerfile`](../../Dockerfile), [`Dockerfile.prod`](../../Dockerfile.prod) |
| Docker CLI | Installed locally at `C:\Users\wakad\AppData\Local\Programs\DockerDesktop\resources\bin\docker.exe` | Local PATH check |
| Staging Compose file | [`docker-compose.staging.yml`](../../docker-compose.staging.yml) | Committed repo config |
| Staging Redis service | `citylinc-redis` (container name `citylinc-staging-redis`), `image: redis:7-alpine`, `--requirepass "${REDIS_PASSWORD:?...}" --appendonly yes`, bridge network `citylinc-network`, no host port binding, volume `redis_staging_data:/data` | [`docker-compose.staging.yml`](../../docker-compose.staging.yml) |
| Staging Backend service | `citylinc-backend` (container name `citylinc-staging-backend`), built from `Dockerfile`, port `8000:8000`, `ENVIRONMENT=staging`, `SESSION_STORE_BACKEND=redis`, `REDIS_URL=redis://:${REDIS_PASSWORD}@citylinc-redis:6379/0`, `--workers 4` | [`docker-compose.staging.yml`](../../docker-compose.staging.yml), [`Dockerfile`](../../Dockerfile) |
| Production Compose file | [`docker-compose.prod.yml`](../../docker-compose.prod.yml) | Committed repo config |
| Production Redis config | `citylinc-redis` (`image: redis:7-alpine`), `--requirepass ... --appendonly yes --maxmemory 256mb --maxmemory-policy allkeys-lru` | [`docker-compose.prod.yml`](../../docker-compose.prod.yml) |
| Production Backend config | `citylinc-backend`, built from `Dockerfile.prod`, `env_file: .env.production`, `ENVIRONMENT=production`, `SESSION_STORE_BACKEND=redis`, `UVICORN_WORKERS=${UVICORN_WORKERS:-4}`, bound `127.0.0.1:8000:8000`, `--proxy-headers` | [`docker-compose.prod.yml`](../../docker-compose.prod.yml), [`Dockerfile.prod`](../../Dockerfile.prod) |
| Env file presence (local) | `.env.staging`: **present** (contents not inspected); `.env.production`: **absent**; templates `.env.staging.example` & `.env.production.example` present | Local `Test-Path` check |
| Session keyspace & TTL | `UnifiedSession` JSON stored under `citylinc:unified_session:<session_id>`, default `SESSION_TTL_SECONDS=900`, `state_version` + `generation_id` CAS metadata | [`backend/app/services/session_store.py`](../../backend/app/services/session_store.py), [`backend/app/core/config.py`](../../backend/app/core/config.py) |
| Pool & Lua CAS config | `RedisSessionStore`: `max_connections=50`, `socket_timeout=2.0`, `socket_connect_timeout=2.0`, `health_check_interval=30`, atomic `_LUA_SAVE_CAS` via `EVAL` + `cjson.decode` + `SETEX` | [`backend/app/services/session_store.py`](../../backend/app/services/session_store.py) |

### 1.2 Explicitly Unverified Remote / Runtime Items (`NOT VERIFIED`)

- **Local Docker daemon running state & image cache:** `NOT VERIFIED` (no Docker daemon/container inspection commands executed in Phase 1).
- **Local port `8000` availability vs existing dev processes:** `NOT VERIFIED` for live staging readiness prior to execution.
- **VPS host state (`callingagent.sarafoodsnsk.com`), SSH reachability, running staging/prod containers, live Redis server version (`redis_version`), live `.env.staging` / `.env.production` values on VPS, and Apache/reverse-proxy configuration:** `NOT VERIFIED` (VPS access prohibited without explicit approval).
- **Live Redis 7 Lua `_LUA_SAVE_CAS` runtime compatibility & real multi-process Uvicorn CAS behavior:** `NOT VERIFIED` (all Phase 4B tests to date ran with `FakeLuaRedisClient` / in-memory doubles, not a real Redis 7 process).

---

## 2. Prerequisites (Before Phase 2+ Execution)

1. **Explicit User Approval Gate:** Do not start Docker services, build images, access any VPS, or run `docker compose` / live Redis commands without explicit authorization for Phases 2–7.
2. **Working Tree Integrity:** Keep `git status --short` free of uncommitted edits to application source code, existing tests, `.env*`, and Compose files. Any temporary validation script or scratch fixture must reside outside tracked app code (or be strictly read-only/cleaned up).
3. **Environment & Secrets Validation:**
   - Ensure required non-default staging secrets exist in `.env.staging` (`REDIS_PASSWORD`, `POLICY_ADMIN_API_KEY` >= 16 chars, `ADMIN_JWT_SECRET` meeting `ADMIN_JWT_MIN_LENGTH`, `ALLOWED_ORIGINS`, `ALLOWED_HOSTS`). Never print or log secret values.
   - Confirm `SESSION_STORE_BACKEND=redis` and `ENVIRONMENT=staging` when bringing up the staging validation target.
4. **Preflight Gate:** Validate `python scripts/deployment_preflight.py` readiness (note: `deployment_preflight.py` checks git cleanliness, disk space, port availability, secret gates, Redis config, and GTFS/policy datasets).
5. **Isolated Runtime Target:** Ensure port `8000` is free of stale local dev processes before starting the 4-worker staging stack, or target an explicitly approved isolated host/staging instance.
6. **Non-Root Execution Parity:** Staging backend container (`Dockerfile`) runs as `appuser` (UID `1000`) with `--workers 4`.

---

## 3. Test Cases

### 3.1 Phase 2 — Live Redis 7 Lua `_LUA_SAVE_CAS` Verification (Cases A–F + TTL/Outage)

Objective: Prove `_LUA_SAVE_CAS` (`KEYS[1]`, `ARGV[1..4]`: TTL, expected_ver, expected_gen, JSON payload) works verbatim against a real `redis:7-alpine` server using its embedded Lua 5.1 + `cjson` runtime.

| ID | Scenario | Inputs / Preconditions | Expected Behavior on Real Redis 7 |
|---|---|---|---|
| **CAS-A** | Initial session creation | Key absent; `UnifiedSession` with `state_version=0`, non-empty `generation_id` | Lua returns `'OK'`; `save_cas` returns `1`; `session.state_version == 1`; key `citylinc:unified_session:<id>` exists with TTL ~ `900s` |
| **CAS-B** | Sequential CAS updates | Existing session committed at `v=1 -> v=2 -> v=3` with same `generation_id` | Each `save_cas` returns `'OK'` -> `2`, `3`; persisted payload reflects latest history/language/turn fields |
| **CAS-C** | Duplicate create rejection | Key already exists at `v>=1`; another writer calls `save_cas(..., expected_version=0, expected_generation=new_gen)` | Lua returns `'CONFLICT_EXISTS'`; `RedisSessionStore.save_cas` raises `SessionConflictError`; existing Redis JSON untouched |
| **CAS-D** | Stale version / generation rejection | Key at `v=2, gen=G1`; stale caller passes `expected_version=1, expected_generation=G1` (or wrong `gen=G2`) | Lua returns `'CONFLICT_STALE'`; `save_cas` raises `SessionConflictError`; Redis retains `v=2, gen=G1` |
| **CAS-E** | Missing / deleted key on update | Key deleted (`DEL`) or expired in Redis; writer calls `save_cas(..., expected_version=1, expected_generation=G1)` | Lua returns `'CONFLICT_MISSING'`; `save_cas` raises `SessionConflictError`; key is NOT recreated |
| **CAS-F** | Corrupt JSON payload in Redis | Raw value set in Redis to invalid JSON (`"{corrupt"`) or non-table (`"123"`) | `pcall(cjson.decode, current_raw)` catches safely and returns `'CONFLICT_CORRUPT'`; `save_cas` raises `SessionConflictError` (no unhandled Lua `ERR Error running script`) |
| **TTL-1** | Sliding TTL refresh & natural expiration | Low TTL store (e.g. `ttl_seconds=2`); `get()` at `t=1s`, then wait `>2s` | `get()` executes `EXPIRE` cleanly; after expiry window key returns `None` from real Redis |
| **OUT-1** | Redis outage & recovery | Temporarily stop/disconnect Redis or point to closed socket, then restore Redis | Read/write raises `SessionStoreUnavailableError` and sets `store.is_degraded == True`; subsequent successful `save_cas`/`health_check` resets `is_degraded == False` and clears `last_error` |

### 3.2 Phase 3 — Multi-Process / 4-Worker Concurrency Validation

Objective: Verify cross-worker visibility, contention retries, ABA protection, and backward compatibility across **4 separate OS Uvicorn worker processes** backed by real Redis 7.

| ID | Scenario | Procedure | Expected Outcome |
|---|---|---|---|
| **MP-1** | Cross-worker create & read visibility | Create session via Worker A; read via Workers B, C, D (verified via worker PIDs in logs/responses or multiprocessing harness) | All 4 worker PIDs read identical `session_id`, `state_version`, `generation_id`, and `history` from `citylinc:unified_session:<id>` |
| **MP-2** | Contended `mutate_and_save` across workers | N concurrent workers/processes execute `conversation_manager.mutate_and_save()` appending distinct turn markers to the same `session_id` | Bounded CAS retries resolve contention cleanly; zero silent overwrites; final Redis `state_version` equals total committed mutations (or deterministic conflict raised if retry budget exceeded, never silent loss) |
| **MP-3** | Stale snapshot write rejection | Worker A & Worker B read same `v=1`; Worker A commits `v=2`; Worker B calls `save_session()` with stale `v=1` snapshot | Worker B raises `SessionConflictError`; Worker A's `v=2` state preserved in Redis |
| **MP-4** | Delete / recreate ABA race | Worker A holds handle (`v=1, gen=G1`); Worker B deletes and recreates same `session_id` (`v=1, gen=G2`); Worker A calls `mutate_and_save()` or `save_session()` | Rejected with `SessionConflictError` due to `generation_id` mismatch (`G1 != G2`) |
| **MP-5** | Legacy unversioned record compatibility | Insert legacy JSON payload into Redis without `state_version` / `generation_id`; load via `RedisSessionStore.get()` and update via `mutate_and_save()` | `get()` loads cleanly (`state_version=0`, `generation_id=""`), `mutate_and_save()` upgrades payload atomically to `state_version=1` |
| **MP-6** | Redis cluster & Pub/Sub / telephony harness | Execute existing staging scripts (`scripts/test_live_docker_redis_cluster.py`, `scripts/run_staging_concurrency_validation.py`) against 4-worker stack | 100% session continuity across Tiers 1–4 (`1, 2, 5, 10` concurrent sessions), `rejected_connections == 0`, multi-worker PID convergence |

### 3.3 Phase 4 — Route-Level Multi-Worker Integration Checks

Objective: Validate HTTP, WebSocket, VoiceLink, and WebRTC lifecycle paths against the live 4-worker staging container stack.

| ID | Surface | Scenario | Expected Outcome |
|---|---|---|---|
| **RT-1** | REST (`/api/chat`) | Interleaved multi-turn requests using the same `session_id` across workers | Turns accumulate sequentially in Redis; concurrent updates do not drop earlier turns; Redis outage returns fail-closed error (`503`/structured error), never HTTP 200 claiming persistence |
| **RT-2** | WebSocket (`/ws/audio` or telephony `/api/telephony/exotel/stream`) | Pre-warm metadata via VoiceLink `/incoming`, connect stream on another worker, send reset/turn updates, disconnect | Stream session inherits pre-warmed caller metadata; worker routing converges via Redis; clean cleanup on close |
| **RT-3** | WebRTC (`/api/webrtc/*`) | Active session turn + concurrent reset/reconnect vs delayed cleanup | Only active connection generation can clean up or commit turns; `_handle_reset` clears `ContextEngine` only after `session_store` persists reset; `SessionStoreUnavailableError` preserves error recovery without wiping context prematurely |

### 3.4 Phase 5 — Health Endpoints & Operational Configuration Audit

| ID | Target | Inspection Check | Expected Observation |
|---|---|---|---|
| **HL-1** | `/health`, `/health/live`, `/health/ready`, `/health/dependencies` | Curl health endpoints during healthy Redis and simulated Redis outage | Confirm exact JSON responses; explicitly document whether `/health/dependencies` (`checks.redis`) reflects `session_store.is_degraded` (`backend/app/main.py` currently queries `context_engine.get_health_status()` and does **not** invoke `session_store.health_check()`) |
| **HL-2** | Redis configuration audit | Inspect `CONFIG GET maxmemory`, `CONFIG GET maxmemory-policy`, `INFO persistence` in staging vs [`docker-compose.prod.yml`](../../docker-compose.prod.yml) | Staging defaults (`noeviction`, `appendonly yes`) vs Prod `--maxmemory 256mb --maxmemory-policy allkeys-lru` risk documented clearly |

### 3.5 Phase 6 — Regression Suite Execution

Run targeted unit + Redis integration tests after any staging run (without altering test assertions):
- `tests/test_phase4b_concurrency_cas.py`
- `tests/test_phase4a_cross_worker_persistence.py`
- `tests/test_webrtc_session_persistence.py`
- `tests/test_session_store_reliability.py`
- `tests/test_phase4_session_lifecycle.py`
- `tests/test_phase2_redis_config_and_preflight.py`
- `tests/test_multi_process_cluster.py`
- `tests/test_real_redis_cluster_e2e.py`

---

## 4. Execution Commands (GATED — DO NOT RUN WITHOUT APPROVAL)

> [!CAUTION]
> **Approval Gate:** None of the Docker, Compose, Redis, or VPS commands below may be executed during Phase 1. They require explicit user sign-off to enter Phases 2–7. Never echo secrets (`.env*` values or `REDIS_PASSWORD`) to stdout or logs.

### 4.1 Safe Read-Only Preflight & Baseline Checks

```powershell
# [READ-ONLY] Confirm clean repo state & preflight config
git status --short
git log -1 --oneline
python scripts/deployment_preflight.py
```

```powershell
# [UNIT REGRESSION] Targeted mocked/SQLite CAS & lifecycle suites (no live Redis required)
python -m pytest tests/test_phase4b_concurrency_cas.py tests/test_phase4a_cross_worker_persistence.py tests/test_webrtc_session_persistence.py tests/test_session_store_reliability.py tests/test_phase4_session_lifecycle.py -v
```

### 4.2 Staging Stack Startup & Live Redis 7 Probes (`[REQUIRES APPROVAL]`)

```powershell
# [REQUIRES APPROVAL] Inspect existing containers before touching anything
docker ps -a

# [REQUIRES APPROVAL] Build & start staging stack (Redis 7 + 4-worker Uvicorn backend)
docker compose -f docker-compose.staging.yml up -d --build

# [REQUIRES APPROVAL] Verify Redis 7 version, AOF persistence, and policy (password read inside container env)
docker exec citylinc-staging-redis sh -c 'redis-cli -a "$REDIS_PASSWORD" --no-auth-warning INFO server' | Select-String "redis_version|redis_mode"
docker exec citylinc-staging-redis sh -c 'redis-cli -a "$REDIS_PASSWORD" --no-auth-warning INFO persistence' | Select-String "aof_enabled|aof_last_write_status"
docker exec citylinc-staging-redis sh -c 'redis-cli -a "$REDIS_PASSWORD" --no-auth-warning CONFIG GET maxmemory-policy'

# [REQUIRES APPROVAL] Verify 4 distinct Uvicorn worker PIDs inside staging backend container
docker exec citylinc-staging-backend sh -c 'ps -eo pid,ppid,cmd | grep uvicorn'
```

### 4.3 Live Redis 7 Lua CAS, Multi-Worker & Health Validation (`[REQUIRES APPROVAL]`)

```powershell
# [REQUIRES APPROVAL] Run Redis cluster & 4-worker convergence probe
python scripts/test_live_docker_redis_cluster.py

# [REQUIRES APPROVAL] Run 4-tier controlled concurrency harness (1, 2, 5, 10 concurrent sessions)
python scripts/run_staging_concurrency_validation.py

# [REQUIRES APPROVAL] Execute live Redis 7 Lua CAS cases (CAS-A..F, TTL-1, OUT-1) & multi-process CAS harness
# Exact one-off scratch runner will connect using Staging Redis container / approved endpoint without exposing credentials.

# [REQUIRES APPROVAL] Probe health endpoints & inspect container logs for CAS/error traces (redacted)
curl.exe -s http://localhost:8000/health
curl.exe -s http://localhost:8000/health/ready
curl.exe -s http://localhost:8000/health/dependencies
docker logs --tail 100 citylinc-staging-backend
```

---

## 5. Expected Outcomes

1. **Redis 7 Runtime Compatibility:** Live `redis:7-alpine` reports `redis_version:7.x`, `aof_enabled:1`, `aof_last_write_status:ok`, and executes `RedisSessionStore._LUA_SAVE_CAS` across Cases **A–F** with zero Lua syntax or `cjson` runtime errors.
2. **Atomic CAS Invariants:** Concurrent writes never silently overwrite newer `state_version` or differing `generation_id` records; conflicts raise `SessionConflictError`; Redis key payloads match committed `state_version` values.
3. **4-Worker Convergence:** 4 separate Uvicorn worker PIDs share `citylinc:unified_session:*` cleanly with zero worker-affinity cache corruption (`ConversationManager` local cache eviction never removes active Redis sessions).
4. **Controlled Fail-Closed Degraded Handling:** Induced Redis outage raises `SessionStoreUnavailableError`, flips `store.is_degraded == True`, does not falsely report persistence success to callers, and self-heals to `is_degraded == False` upon Redis recovery.
5. **Regression Suites:** Targeted Phase 4B, Phase 4A, WebRTC, and SessionStore reliability suites exit `0` with zero skipped or relaxed assertions.

---

## 6. Evidence Collection Requirements

All staging validation sign-off evidence must be saved (redacted) before claiming completion:
- Exact baseline git commit SHA (`c2ff205`) and clean `git status --short` output.
- Redis `INFO server` (`redis_version`), `INFO persistence` (`aof_enabled`, `aof_last_write_status`), `INFO clients` (`connected_clients`, `rejected_connections`), `INFO memory` (`used_memory_human`, `maxmemory_policy`).
- Backend startup log excerpt confirming `--workers 4` and 4 active worker PIDs (no secrets, URLs with passwords, JWT keys, or API keys).
- Case-by-case pass/fail table for **CAS-A..F**, **TTL-1**, **OUT-1**, **MP-1..MP-6**, **RT-1..RT-3**, **HL-1..HL-2** with exact counts (CAS conflict counts, retry counts, outage failure counts, recovery timings), wall-clock durations, and process exit codes.
- Captured redacted outputs of `/health`, `/health/ready`, and `/health/dependencies`.
- Complete `pytest` summary lines and exit codes.

---

## 7. Failure Handling

| Failure Class | Detection Signal | Required Action |
|---|---|---|
| **Lua `ERR Error running script` on Redis 7** | `_LUA_SAVE_CAS` fails on live `redis:7-alpine` (e.g. `cjson` type/nil edge case) | **STOP immediately**; capture exact Redis error message; mark Phase 4B **BLOCKED FOR PROD**; report defect for targeted fix approval |
| **Silent lost update / version mismatch** | Final `state_version` < committed count or overwritten history across workers | **STOP immediately**; preserve redacted worker logs + Redis key dump (metadata only); halt rollout |
| **CAS retry storm (`SessionConflictError` uncaught at route)** | High contention exhausts `max_retries=4` and triggers unhandled 500s | Capture contention frequency, route stack trace, and lock timing; classify route error handling gap |
| **Port `8000` / local process collision** | Compose startup fails binding `8000:8000` | Check `Get-NetTCPConnection -LocalPort 8000` / existing local processes before starting Compose; never kill unrelated processes without permission |
| **Secret / env misconfiguration** | `deployment_preflight.py` or container boot fails on env gate | Report failing check name (never value) and halt staging launch until user updates `.env.staging` |

---

## 8. Rollback Considerations

Follow **SOP-RB-01** in [`docs/operations/rollback_procedure.md`](../operations/rollback_procedure.md):
1. **Traffic Containment (T < 15s, if live pilot/staging carrier connected):** Trigger Exotel emergency diversion (`/api/telephony/exotel/emergency-diversion`) so callers reach human backup operators without dropped calls.
2. **Code / Container Reversion (T < 90s):** Check out the last certified release tag (`git tag -l "tags/v1.0.0-phase-j1-*"`) and recreate containers via `docker compose -f docker-compose.staging.yml build --no-cache citylinc-backend` followed by `up -d --force-recreate citylinc-backend`.
3. **Redis State Integrity Check (T < 120s):** Verify `INFO persistence` (`aof_enabled:1`, `aof_last_write_status:ok`). Retain Redis keys for code-only regressions; issue `FLUSHDB` **only** if corrupted session schemas/keyspace are confirmed.
4. **Canary Recovery Verification (T < 180s):** Re-run `python scripts/run_staging_concurrency_validation.py` and confirm `/health` + `/health/ready` pass before lifting diversion.

---

## 9. Production Deployment Blockers

Production deployment **MUST REMAIN BLOCKED** until every item below is resolved or explicitly signed off:

1. **No Live Redis 7 + Multi-Worker Execution Proof Yet (`CRITICAL`):** All Phase 4B Redis CAS tests currently execute against mocked Python/JSON evaluators (`FakeLuaRedisClient`). Live `redis:7-alpine` Lua CAS + 4-worker Uvicorn validation is `NOT VERIFIED` until Phases 2–6 execute cleanly.
2. **Production Redis Eviction Policy Risk (`HIGH`):** [`docker-compose.prod.yml`](../../docker-compose.prod.yml) configures `--maxmemory 256mb --maxmemory-policy allkeys-lru`. Under memory pressure, `allkeys-lru` can silently evict active `citylinc:unified_session:*` keys mid-call (causing false `'CONFLICT_MISSING'` CAS failures or sudden context loss). Capacity sizing + policy review (`volatile-lru` vs `noeviction` + memory limit) is required before production rollout.
3. **`/health/dependencies` Blind Spot for `RedisSessionStore` (`HIGH`):** [`backend/app/main.py`](../../backend/app/main.py) `/health/dependencies` currently evaluates `context_engine.get_health_status()` for `checks.redis` and does **not** call `session_store.health_check()` or inspect `session_store.is_degraded`. Readiness/dependency probes can falsely report Redis `healthy` while session store CAS operations are failing (`SessionStoreUnavailableError`).
4. **Unverified Production Host & Edge Configuration (`MEDIUM/HIGH`):** Live VPS host metrics, `.env.production` secrets/CORS/hosts values, Apache reverse-proxy WebSocket/timeout settings for `callingagent.sarafoodsnsk.com`, and live container runtime health are `NOT VERIFIED`.
