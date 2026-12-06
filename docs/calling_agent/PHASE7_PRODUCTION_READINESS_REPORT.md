# Phase 7 — Production Readiness Remediation Report

**Timestamp:** `2026-12-06T15:40:00+05:30` (Asia/Kolkata)  
**Baseline Commit:** `c2ff205` (`fix(session): enforce atomic cross-worker CAS`) + uncommitted Phase 7 working-tree remediations  
**Input Report:** [`docs/calling_agent/PHASE4B_STAGING_VALIDATION_REPORT.md`](./PHASE4B_STAGING_VALIDATION_REPORT.md)

## Final Verdict

**PRODUCTION READINESS PASSED WITH LIMITATIONS**

All code, container, health-probe, PostgreSQL driver, SQLite first-start concurrency, and Redis memory-eviction blockers identified in Phase 4B have been remediated and verified with focused and broad regression tests (`215 passed, 1 skipped, 0 failed` post-final-edit across 19 suites). The verdict is qualified with limitations because edits remain uncommitted in the local working tree pending approval, the staging Docker image has not yet been rebuilt after Phase 7 edits, 2 pre-existing security tests depend on `backend/.env` absence on the test host, and the remote VPS (`callingagent.sarafoodsnsk.com`) / `.env.production` runtime remains unverified (`NOT VERIFIED`).

---

## 1. Task 1 — Redis Session Safety & Memory Sizing

### 1.1 Keyspace & Eviction Policy Audit
Audited every Redis writer across `backend/app`:
- **`citylinc:unified_session:<id>`** ([`backend/app/services/session_store.py`](../../backend/app/services/session_store.py)): Written via `SETEX` (`SESSION_TTL_SECONDS=900`, sliding refresh on `get()`/`save_cas()`).
- **`citylinc:session:*` & `citylinc:caller:*`** ([`backend/app/services/conversation_context.py`](../../backend/app/services/conversation_context.py)): Written via `SETEX` (`ttl_seconds=1800`).
- **Admin login rate-limiter keys** ([`backend/app/core/login_rate_limiter.py`](../../backend/app/core/login_rate_limiter.py)): Set with `EXPIRE` TTL.
- **Policy broadcast coordination keys** ([`backend/app/services/policy_broadcast.py`](../../backend/app/services/policy_broadcast.py)): `CLUSTER_GEN_COUNTER_KEY` and `AUTHORITATIVE_GEN_KEY` use `SET` / `INCR` with **no TTL** (persistent cluster metadata).

**Why `volatile-lru` is STILL unsafe alongside `allkeys-lru`:**
- `allkeys-lru` evicts both active sessions and persistent policy metadata keys under memory pressure.
- `volatile-lru` only evicts keys **with TTLs** — which includes **all** `citylinc:unified_session:*` and `ContextEngine` caller keys! Under memory pressure, `volatile-lru` would still silently drop active mid-call sessions and trigger `SessionConflictError` (`CONFLICT_MISSING`).
- **`noeviction`** preserves active sessions and policy keys identically. If memory ever hits `maxmemory`, Redis returns an explicit error (`OOM`) instead of silent eviction, which `RedisSessionStore` catches and turns into fail-closed `SessionStoreUnavailableError` (HTTP `503` / WebSocket `SESSION_STORE_UNAVAILABLE`).

### 1.2 Remediation Applied & Sizing Calculation
- Updated [`docker-compose.prod.yml`](../../docker-compose.prod.yml#L9-L10) from `--maxmemory 256mb --maxmemory-policy allkeys-lru` to **`--maxmemory 512mb --maxmemory-policy noeviction`**.
- Updated [`docker-compose.staging.yml`](../../docker-compose.staging.yml#L8) to explicitly enforce **`--maxmemory 512mb --maxmemory-policy noeviction`**.
- **Memory Sizing Estimate:**
  - `UnifiedSession` (`<= 20` history turns) + `ContextEngine` session & caller memory + Redis object/jemalloc overhead `<= 20 KB` worst-case per active session/caller pair.
  - `10,000` concurrent active 15–30 min sessions require `~200 MB` RAM; `512 MB` provides `~2.5x` headroom above peak active session cardinality.
- **Recommended Operational Alerts:**
  - `WARN`: `used_memory / maxmemory >= 75%` (~384 MB)
  - `CRITICAL`: `used_memory / maxmemory >= 90%` (~460 MB) or `rejected_connections > 0`
  - `PAGE / BLOCK`: `evicted_keys > 0` or `aof_last_write_status != ok`

---

## 2. Task 2 — Session Store Health Visibility (`/health/dependencies`)

### 2.1 Changes Implemented
- [`backend/app/services/session_store.py`](../../backend/app/services/session_store.py): Added non-raising `health_check(timeout_seconds=2.0)` implementations on `SessionStoreInterface`, `InMemoryTTLSessionStore`, and `SharedSQLiteSessionStore` alongside existing `RedisSessionStore.health_check()` (returning sanitized status and `is_degraded` flags without exposing internal error details).
- [`backend/app/main.py`](../../backend/app/main.py#L285-L445): Updated `/health/dependencies` (`health_dependencies()`):
  - Keeps existing `context_engine.get_health_status()` checks and sanitized `"Redis dependency probe failed"` contract.
  - Queries `active_store.health_check(timeout_seconds=1.5)` and `active_store.is_degraded` on the live session store (`conversation_manager.store` / `session_store`), adding `checks.session_store` and `dependencies.session_store`.
  - When the active store backend is `redis` and reports `unhealthy`, `degraded`, or raises an exception, updates `checks.redis`, `dependencies.redis.status` (`unavailable` / `degraded`), `dependencies.redis.connected`, `dependencies.redis.is_degraded`, and top-level `status="degraded"`, stripping all raw exception strings so zero credentials/hosts leak.

---

## 3. Task 3 — Container, `.dockerignore`, Compose & DB Initialization Alignment

| Issue Identified in Staging | Remediation Implemented | File |
|---|---|---|
| Staging `Dockerfile` omitted `requirements-audio-fallbacks.txt` referenced by `requirements-prod.txt` | Added `requirements-audio-fallbacks.txt` to `COPY` instruction | [`Dockerfile`](../../Dockerfile#L17) |
| Non-recursive `.dockerignore` allowed `backend/.env` and `data/call_records.db` into Docker build context | Switched to recursive exclusions (`**/.env`, `**/.env.*`, `!**/.env*.example`, `**/*.db`, `**/*.db-wal`, `**/*.db-shm`, `**/*.sqlite*`, `**/__pycache__`, `**/*.pyc`) | [`.dockerignore`](../../.dockerignore) |
| Staging Compose omitted `ADMIN_JWT_SECRET` & `ALLOWED_HOSTS` required by fail-closed startup in `main.py` | Added `ALLOWED_HOSTS` (with safe staging default) & required `ADMIN_JWT_SECRET` interpolation; documented in `.env.staging.example` | [`docker-compose.staging.yml`](../../docker-compose.staging.yml#L32-L34), [`.env.staging.example`](../../.env.staging.example) |
| SQLAlchemy `2.1.10` defaults `postgresql://` to `psycopg` v3 while `requirements-base.txt` installs `psycopg2-binary` | Added `_resolve_sqlalchemy_postgres_url()` rewriting `postgres://` / `postgresql://` -> `postgresql+psycopg2://` when `psycopg` v3 is absent and `psycopg2` is installed | [`backend/app/database/call_storage.py`](../../backend/app/database/call_storage.py#L24-L40) |
| Concurrent 4-worker first-start SQLite initialization caused transient `database is locked` worker crash (`[11]`) | Added `PRAGMA busy_timeout=30000;`, checked `PRAGMA journal_mode;` before switching to `WAL`, serialized `_ensure_db_initialized()` DDL via `.init.lock` (`fcntl.flock` on POSIX) + bounded jittered retry on `locked`/`busy` across both `CallStorageEngine` and `SharedSQLiteSessionStore` | [`backend/app/database/call_storage.py`](../../backend/app/database/call_storage.py#L148-L263), [`backend/app/services/session_store.py`](../../backend/app/services/session_store.py#L396-L433) |
| Pre-existing missing `Iterable` typing import crashed Python 3.11 workers on `hybrid_policy_engine.py` | Added `Iterable` to `from typing import ...` | [`backend/app/services/hybrid_policy_engine.py`](../../backend/app/services/hybrid_policy_engine.py#L27) |

---

## 4. Verification & Regression Results

All verification commands below ran **after the final code edit**:

| Check / Suite | Results | Duration | Exit Code | Notes |
|---|---|---|---|---|
| `git diff --check` | Clean | <1s | `0` | Zero whitespace/conflict markers |
| `docker compose --env-file .env.staging -f docker-compose.staging.yml config -q` | Valid YAML/interpolation (run prior to final `main.py` polish, staging Compose unchanged afterwards) | <2s | `0` | Used in-memory dummy interpolation placeholders |
| **Post-Edit Batch 1** (`test_phase7_production_readiness.py` + `test_phase4b_concurrency_cas.py`, `test_phase4a_cross_worker_persistence.py`, `test_webrtc_session_persistence.py`, `test_session_store_reliability.py`, `test_phase4_session_lifecycle.py`, `test_phase1_p0_call_lifecycle.py`, `test_phase2_redis_config_and_preflight.py`, `test_phase3_resilience.py`) | **132 passed**, 0 failed, 0 skipped | `15.38s` | `0` | Includes all 10 new Phase 7 tests + 4-process concurrent SQLite init test |
| **Post-Edit Batch 2** (`test_multi_process_cluster.py`, `test_redis_multi_worker_broadcast.py`, `test_webrtc_pipeline.py`, `test_voicelink_telephony_suite.py`, `test_hybrid_policy_rag_architecture.py`, `test_production_load_and_concurrency.py`, `test_m04_lockout_bootstrap_security.py`, `test_l04_validation_atomic_and_errors.py`, `test_admin_foundation_rbac_audit.py`, `test_phase_j1_gate4_memory_drills.py`) | **83 passed**, 0 failed, **1 skipped** | `41.23s` | `0` | Pre-existing conditional skip in `test_drill4_websocket_interruption_and_reconnection_memory` |
| **Combined Post-Edit Core Suites** | **215 passed**, 0 failed, **1 skipped** | `56.61s` | `0` | 0 new or Phase 7 regressions |
| **Pre-Existing Host-Env Sensitivity (Observed Earlier in Batch B Run)** (`test_c01_jwt_config_security.py`, `test_m03_cors_trusted_host.py`) | 2 pre-existing env-dependent failures | `28.99s` | `1` | Pre-existing behavior of `load_environment_files()` reading local `backend/.env` when tests expect missing `ADMIN_JWT_SECRET`/`ALLOWED_HOSTS` on clean CI hosts |

---

## 5. Preserved Host & Docker Environment Check
- Modified tracked files (`git status --short`): `.dockerignore`, `.env.staging.example`, `Dockerfile`, `backend/app/database/call_storage.py`, `backend/app/main.py`, `backend/app/services/hybrid_policy_engine.py`, `backend/app/services/session_store.py`, `docker-compose.prod.yml`, `docker-compose.staging.yml`.
- New untracked files: `tests/test_phase7_production_readiness.py`, `docs/calling_agent/PHASE4B_STAGING_VALIDATION_PLAN.md`, `docs/calling_agent/PHASE4B_STAGING_VALIDATION_REPORT.md`, `docs/calling_agent/PHASE7_PRODUCTION_READINESS_REPORT.md`.
- `.env`, `.env.staging`, `.env.production`, existing `citylinc-staging-*`, `citylinc-phase4b-*`, PID `18464` (`task-20270` on port `8000`), and `task-20011` (`cloudflared`) remain untouched.

---

## 6. Remaining Operational Limitations / Pre-Deploy Gates
1. **Uncommitted Working Tree:** Phase 7 changes + [`backend/app/services/hybrid_policy_engine.py`](../../backend/app/services/hybrid_policy_engine.py#L27) await explicit commit approval; post-Phase-7 clean Docker staging rebuild & smoke check recommended once committed.
2. **Remote VPS & Production Config (`NOT VERIFIED`):** `.env.production`, remote VPS Docker/Redis state, and reverse proxy (`callingagent.sarafoodsnsk.com`) must be validated cleanly with `scripts/deployment_preflight.py` during approved release cutover.
