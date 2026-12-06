# Phase 10 — Option A Persistent SQLite Storage Implementation & Verification Report

**Timestamp:** `2026-12-06T16:41:00+05:30` (Asia/Kolkata)  
**Working Directory:** `D:\calling agent  vinu\calling_agent_vinu`  
**Git Baseline:** `main` @ `c2ff205` (+ uncommitted Phase 7–10 workspace changes)  
**Target Reference:** [`PHASE9_FINAL_DEPLOYMENT_READINESS_REPORT.md`](PHASE9_FINAL_DEPLOYMENT_READINESS_REPORT.md)

## Final Verdict

**STORAGE PERSISTENCE VERIFIED**

All Phase 10 Option A objectives are implemented and verified end-to-end against a freshly built multi-stage [`Dockerfile.prod`](../../Dockerfile.prod) image (`citylinc-phase10-prod-verify:latest`) in an isolated Compose project (`phase10_verify`), leaving all existing Docker resources (`phase4b_staging`, `phase8_staging`, `citylinc-staging-redis`) and host services (`PID 18464`, `task-20270`, `task-20011`, port `8000`) untouched. Deployment is **not** executed; remaining non-storage pre-cutover blockers are listed in Section 6.

---

## 1. Phase 0 Audit Recap (Storage Authority & Container Paths)

- **Authoritative Storage (`16 / 16` tables SQLite-authoritative):** `daily_call_counters`, `call_records`, `active_sessions`, `call_transcripts`, `call_analytics`, `call_evaluations`, `semantic_corrections_cache`, `admin_users`, `admin_sessions`, `complaints`, `complaint_history`, `query_intelligence_items`, `incidents`, `incident_updates`, `admin_audit_logs`, and `admin_login_rate_limits`.
- **PostgreSQL Reads/Writes:** Zero `SELECT` queries against `self._pg_engine` in `backend/app/`; `_sync_to_postgres` performs best-effort write-only partial replication on `call_records` (`record_call`, `update_recording_url`, `update_call_metadata`) and `call_transcripts` (`save_turn`).
- **Why `/app/data` Must NOT Be Mounted Directly:** `git ls-files data/` stores baked-in runtime assets directly under `data/` (`citylinc_policies.json`, `stops_master.json`, `unmapped_words.txt`, `raw/fare/*`, `raw/routes/*`, `raw/timetables/*`). Mounting a named Docker volume at `/app/data/sqlite` isolates writable SQLite persistence without shadowing GTFS or policy datasets.

---

## 2. Phase 2 — Implementation Summary (Option A)

### 2.1 Configurable SQLite Path & Fail-Closed Validation
- **[`backend/app/core/config.py`](../../backend/app/core/config.py):**
  - Added `resolve_call_records_db_path()`: reads `CALL_RECORDS_DB_PATH` when set, preserves `ROOT_DIR / "data" / "call_records.db"` when unset/blank, resolves relative paths against `ROOT_DIR`, and rejects `:memory:`, `file::memory:`, and directory paths (`ValueError`).
  - Added `validate_sqlite_parent_dir()`: rejects directory targets (`IsADirectoryError`), non-directory parents (`NotADirectoryError`), uncreatable parent directories (`RuntimeError`), and unwritable directories via an atomic `tempfile.NamedTemporaryFile` probe (`PermissionError`).
  - Added `validate_sqlite_storage_path(..., require_existing=...)`: refuses to silently create an empty replacement database if orphaned `-wal`/`-shm` sidecars exist (`RuntimeError`), or if `require_existing=True` (`SQLITE_REQUIRE_EXISTING_DB=true`) and the DB file is absent (`FileNotFoundError`) or `0` bytes (`RuntimeError`); verifies existing DB files are writable (`open(..., "r+b")`).
  - Added `Settings.DEFAULT_CALL_RECORDS_DB_PATH`, `Settings.CALL_RECORDS_DB_PATH`, and `Settings.SQLITE_REQUIRE_EXISTING_DB`.
- **[`backend/app/database/call_storage.py`](../../backend/app/database/call_storage.py):**
  - Updated `CallStorageEngine.__init__(db_path=None, require_existing=None)` and `_ensure_db_initialized()` to validate the parent directory prior to acquiring `.init.lock` (`fcntl.flock`) and validate `validate_sqlite_storage_path()` inside `.init.lock`.
  - Updated `_get_connection()` to fail closed (`FileNotFoundError`) instead of allowing `sqlite3.connect` to recreate an empty file if `_require_existing_db=True` and the DB file disappears at runtime. Preserves `WAL` mode, `busy_timeout=30000`, `synchronous=NORMAL`, `foreign_keys=ON`, and all 16 tables without schema changes.
- **[`backend/app/services/session_store.py`](../../backend/app/services/session_store.py):**
  - Replaced static assignment in `SharedSQLiteSessionStore.__init__` with dynamic `@property db_path` / setter so unset `db_path` inherits configured `settings.CALL_RECORDS_DB_PATH` while honoring explicit `db_path` overrides and `call_storage.db_path` test fixture redirections.

### 2.2 Docker, Compose & Environment Templates
- **[`Dockerfile`](../../Dockerfile) & [`Dockerfile.prod`](../../Dockerfile.prod):** Pre-created `/app/data/sqlite` alongside `/app/data/tts_cache`, `/app/logs`, and `/app/backend/app/static/audio_cache` prior to `useradd -m -u 1000 appuser && chown -R appuser:appuser /app`, ensuring fresh Docker named volumes initialize with `1000:1000` ownership.
- **[`docker-compose.prod.yml`](../../docker-compose.prod.yml):** Added `CALL_RECORDS_DB_PATH=${CALL_RECORDS_DB_PATH:-/app/data/sqlite/call_records.db}` and mounted `sqlite_prod_data:/app/data/sqlite` (never mounting over `/app/data`).
- **[`docker-compose.staging.yml`](../../docker-compose.staging.yml):** Added `CALL_RECORDS_DB_PATH=${CALL_RECORDS_DB_PATH:-/app/data/sqlite/call_records.db}` and mounted `sqlite_staging_data:/app/data/sqlite`.
- **[`.env.production.example`](../../.env.production.example) & [`.env.staging.example`](../../.env.staging.example):** Documented `CALL_RECORDS_DB_PATH=/app/data/sqlite/call_records.db` and `SQLITE_REQUIRE_EXISTING_DB=false`. Actual `.env*` files were **never** modified.

---

## 3. Production Backup & Pre-Cutover Migration Runbook

> [!CAUTION]
> **MANDATORY PRE-CUTOVER WARNING:** If an existing production `citylinc-prod-backend` container is already running **without** the `sqlite_prod_data:/app/data/sqlite` mount, its live database resides in container-local `/app/data/call_records.db`. **You MUST execute Steps 1–4 below BEFORE recreating or replacing that container.** Recreating the old container first will permanently destroy container-local `/app/data/call_records.db`. Do **not** run these commands against production until ready for planned cutover.

### 3.1 Step-by-Step Existing Container Backup & Transfer to `sqlite_prod_data`

1. **Create a consistent online backup from the running container using SQLite `VACUUM INTO` (WAL-safe, non-blocking):**
   ```bash
   mkdir -p /var/backups/citylinc/pre_cutover
   docker exec citylinc-prod-backend python -c "
   import sqlite3
   conn = sqlite3.connect('/app/data/call_records.db', timeout=30.0)
   conn.execute(\"VACUUM INTO '/tmp/call_records_pre_cutover.db'\")
   print('LIVE_INTEGRITY:', conn.execute('PRAGMA integrity_check;').fetchone()[0])
   conn.close()
   "
   docker cp citylinc-prod-backend:/tmp/call_records_pre_cutover.db /var/backups/citylinc/pre_cutover/call_records.db
   docker exec citylinc-prod-backend rm -f /tmp/call_records_pre_cutover.db
   ```

2. **Verify backup integrity on the VPS host before touching containers:**
   ```bash
   python3 -c "
   import sqlite3
   c = sqlite3.connect('/var/backups/citylinc/pre_cutover/call_records.db')
   print('BACKUP_INTEGRITY:', c.execute('PRAGMA integrity_check;').fetchone()[0])
   print('TABLES:', c.execute(\"SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'\").fetchone()[0])
   c.close()
   "
   ```
   *(Expected: `BACKUP_INTEGRITY: ok` and `TABLES: >= 16`.)*

3. **Create the `sqlite_prod_data` volume (matching the Compose project volume name), copy the verified backup in, and enforce `1000:1000` ownership (`appuser`):**
   ```bash
   # Ensure the Compose project prefix matches the deployment directory name (check with `docker volume ls`)
   docker volume create <compose_project>_sqlite_prod_data
   docker run --rm \
     -v <compose_project>_sqlite_prod_data:/target \
     -v /var/backups/citylinc/pre_cutover:/src:ro \
     alpine:3.20 sh -c "cp /src/call_records.db /target/call_records.db && chown -R 1000:1000 /target && chmod 0755 /target && chmod 0644 /target/call_records.db"
   ```

4. **Verify seeded volume integrity & permissions prior to backend startup:**
   ```bash
   docker run --rm --user 1000:1000 \
     -v <compose_project>_sqlite_prod_data:/app/data/sqlite \
     python:3.11-slim python -c "
   import sqlite3, os
   from pathlib import Path
   p = Path('/app/data/sqlite/call_records.db')
   assert p.exists() and p.stat().st_uid == 1000
   c = sqlite3.connect(str(p))
   print('VOLUME_INTEGRITY:', c.execute('PRAGMA integrity_check;').fetchone()[0])
   print('CALL_RECORDS:', c.execute('SELECT COUNT(*) FROM call_records').fetchone()[0])
   c.close()
   "
   ```

5. **Configure `.env.production` and start the updated stack:**
   - Set `CALL_RECORDS_DB_PATH=/app/data/sqlite/call_records.db` in `.env.production`.
   - Rebuild and recreate: `docker compose -f docker-compose.prod.yml up -d --build`
   - Once verified healthy on existing DB, optionally set `SQLITE_REQUIRE_EXISTING_DB=true` in `.env.production` so subsequent restarts fail closed if the volume mount were ever detached.

### 3.2 Ongoing Online Backups, Restore & Rollback

- **Routine Hot Backup (`VACUUM INTO`):**
  ```bash
  TS=$(date +%Y%m%d_%H%M%S)
  docker exec citylinc-prod-backend python -c "
  from backend.app.database.call_storage import call_storage
  c = call_storage._get_connection()
  c.execute(\"VACUUM INTO '/tmp/bkp_${TS}.db'\")
  c.close()
  "
  docker cp "citylinc-prod-backend:/tmp/bkp_${TS}.db" "/var/backups/citylinc/call_records_${TS}.db"
  docker exec citylinc-prod-backend rm -f "/tmp/bkp_${TS}.db"
  ```
- **Restore Procedure (Maintenance Window):**
  1. Stop backend only (`docker compose -f docker-compose.prod.yml stop citylinc-backend`).
  2. Verify target backup with `PRAGMA integrity_check;`.
  3. Clear stale `-wal`/`-shm`/`.init.lock` files and copy verified `.db` into `/app/data/sqlite/call_records.db` with `chown 1000:1000`.
  4. Start backend (`docker compose -f docker-compose.prod.yml start citylinc-backend`) and verify `/health/dependencies` + `/admin` login + recent calls.
- **Rollback Procedure:**
  - If upgrading causes startup or runtime issues, check out the previous release commit, ensure `/var/backups/citylinc/pre_cutover/call_records.db` (or the latest verified `VACUUM INTO` backup) is preserved, restore if schema/data diverged, and run `docker compose -f docker-compose.prod.yml up -d --build`. `sqlite_prod_data` remains independent of image tags.

---

## 4. Phase 3 — Isolated `Dockerfile.prod` Verification Evidence

Verification executed using isolated Compose project `phase10_verify` (`127.0.0.1:38000`) built directly from [`Dockerfile.prod`](../../Dockerfile.prod) with Redis 7 (`noeviction` + AOF) and in-memory random secrets (no `.env*` files on disk or in image):

| Check | Command / Action | Observed Result |
|---|---|---|
| **1. Fresh `Dockerfile.prod` Build** | `docker build --progress=plain -f Dockerfile.prod -t citylinc-phase10-prod-verify:latest .` | `exit 0` (Stage 1 `node:20-alpine` SPA + Stage 2 `python:3.11-slim`, `ffmpeg`, `requirements-prod.txt`) |
| **2. Mount, Permissions & Assets** | `docker inspect citylinc-phase10-backend` + runtime probe (`task-21754`) | `phase10_verify_phase10_sqlite_data` mounted RW at `/app/data/sqlite`; `uid=1000`, `gid=1000`, `/app/data/sqlite` owner `1000:1000` (`0o755`), `call_records.db` owner `1000:1000`; `legacy_root_db_exists=False`; `dotenv_root_exists=False`; `dotenv_backend_exists=False`; `policies_exists=True`, `stops_master_exists=True`, `raw_routes_exists=True`, `admin_spa_exists=True`; `/health/dependencies` reports `gtfs` healthy (`routes_loaded=315`, `timetables_loaded=3547`); `/health` HTTP `200`, `/admin` HTTP `200` |
| **3. Cold-Start DB & 16 Tables** | Startup against empty `phase10_sqlite_data` volume | `/app/data/sqlite/call_records.db` created (`286720` bytes); `table_count=16`, `missing_tables=[]` |
| **4. 4 Uvicorn Workers** | Process cmdline inspection inside `citylinc-phase10-backend` | PID `7` (`uvicorn ... --workers 4 --proxy-headers`) + PIDs `9, 10, 11, 12` (`multiprocessing.spawn` worker processes) + PID `8` (`resource_tracker`) |
| **5. WAL, `busy_timeout`, Integrity** | `PRAGMA journal_mode`, `PRAGMA busy_timeout`, `PRAGMA integrity_check` | `journal_mode=wal`, `busy_timeout=30000`, `integrity_check=ok` |
| **6. Pre-Recreate Writes (Synthetic)** | `POST /api/admin/auth/login` (`200`), `POST /api/admin/complaints` (`201`), `record_call`, `atomic_check_and_register_connected`, `append_audit_log` | Call `p10-docker-call-001` (`87.5s`), counter `1`, complaint `0466ef92-3eff-42d6-9e22-8670cf9d97ce`, audit log `bb0b9358-6eca-4c82-93c4-e837d710cf90` written |
| **7. Container Recreation Persistence** | `docker compose -p phase10_verify up -d --force-recreate --no-deps citylinc-phase10-backend` (`7a46475e2c4f` -> `eb3a6dd8d407`) | Exit `0`; new container passed `/health/dependencies` (`redis=healthy`, `session_store=healthy`, `gtfs_dataset=healthy`), admin login `200`, `GET /api/admin/complaints` (`total=1`), `GET /api/admin/audit-logs` (`total=1`), `call_found=True`, `counter_val=1`, `admin_present=True` |
| **8. Four-Worker Concurrent SQLite** | 4 parallel processes x 15 `record_call` + `append_audit_log` inside container | `total_ok=60 / 60`, `errors=[]` across all 4 workers |
| **9. `VACUUM INTO` Backup & Restore** | `VACUUM INTO` hot backup -> copy to `/tmp/p10_restore/call_records.db` -> open with `CallStorageEngine(..., require_existing=True)` | `live_integrity_check=ok`, `restored_integrity_check=ok`, `backup_size=315392`, `restored_call_present=True`, `restored_counter=1`, `restored_audit_total=1`, `restored_conc_audit_total=60` |
| **10. Fail-Closed Missing DB Guard** | `CALL_RECORDS_DB_PATH=/tmp/p10_missing/missing.db`, `SQLITE_REQUIRE_EXISTING_DB=true` | Exit `1`: `FileNotFoundError: [Storage] Expected existing SQLite database at '/tmp/p10_missing/missing.db' is unavailable; refusing to silently create an empty replacement database.` |

---

## 5. Regression Test Runs & Independent Code Review

### 5.1 Post-Final-Edit Test Results
1. **Batch A (`task-21761`, exit code `0`):**
   - Command: `python -m pytest tests/test_phase10_storage_persistence.py tests/test_phase7_production_readiness.py tests/test_session_store_reliability.py tests/test_call_storage_transcripts.py tests/test_call_restriction_suite.py tests/test_admin_foundation_rbac_audit.py tests/test_phase4b_concurrency_cas.py tests/test_round15_remediation.py tests/test_round16_consistency_remediation.py tests/test_round17_audit_remediation.py tests/test_round18_production_certification.py tests/test_round19_atomic_rollback_and_lock.py tests/test_round20_remediation_and_certification.py tests/e2e_admin_console/test_e2e_db_auth_rbac_audit.py tests/e2e_admin_console/test_e2e_complaints_incidents.py -q`
   - Result: **`270 passed in 87.87s` (`0 failed, 0 skipped`)**, including `14/14` in [`tests/test_phase10_storage_persistence.py`](../../tests/test_phase10_storage_persistence.py).
2. **Batch B (`task-21774`, exit code `0`):**
   - Command: `python -m pytest tests/test_phase1_p0_call_lifecycle.py tests/test_phase2_intent_and_repetition.py tests/test_phase2_redis_config_and_preflight.py tests/test_phase3_resilience.py tests/test_phase4_session_lifecycle.py tests/test_phase4a_cross_worker_persistence.py tests/test_h01_security_headers_and_storage.py tests/test_m04_lockout_bootstrap_security.py tests/test_l03_audit_export_logging.py tests/test_l04_validation_atomic_and_errors.py tests/test_webrtc_session_persistence.py tests/test_voicelink_telephony_suite.py -q`
   - Result: **`110 passed in 14.54s` (`0 failed, 0 skipped`)**.
3. **Combined Post-Final-Edit Total:** **`380 passed, 0 failed, 0 skipped`** across `27` suites.
4. **Pre-Fix Security Baseline Note (`task-21698`):** Two unrelated pre-existing tests (`test_c01_app_startup_fails_closed_without_secret_and_never_generates_deterministic_fallback` in `test_c01_jwt_config_security.py` and `test_m03_default_settings_do_not_inject_localhost_in_prod_or_staging` in `test_m03_cors_trusted_host.py`) failed on the Windows host because `load_environment_files()` loads the developer's local `backend/.env` when process env vars are unset. Inside Docker (`Dockerfile.prod`), `**/.env` is excluded by `.dockerignore`.
5. **Compose & Diff Hygiene:**
   - `docker compose -f docker-compose.staging.yml config --quiet` (with ephemeral in-memory env vars): **`exit 0`**.
   - `git diff --check`: **`exit 0`** (zero whitespace/conflict errors).
   - Host services verified untouched: `PID 18464` running (`task-20270`), `task-20011` (`cloudflared`) running, and existing containers `citylinc-phase8-*`, `citylinc-phase4b-*`, and `citylinc-staging-redis` undisturbed.

### 5.2 Independent Code Review Findings
- **Validation & Compatibility Catch Fixed During Review:** Initial `validate_sqlite_parent_dir` raised `ValueError` for a directory path supplied as `db_path`, caught by `test_t2_f01_04_corrupt_or_unwritable_db_path_raises_explicit_error` (`task-21705`). Changed to `IsADirectoryError` and verified against both `test_e2e_db_auth_rbac_audit.py` and fresh `Dockerfile.prod` build.
- **No Unintended Side Effects:** Default `CALL_RECORDS_DB_PATH` remains `ROOT_DIR / "data" / "call_records.db"` for local dev/tests; `tests/conftest.py` isolation remains intact; no real `.env*` or live `data/*.db` files were modified or exposed.

---

## 6. Remaining Production Blockers Before VPS Cutover

1. **Uncommitted Working Tree:** Cumulative Phase 7–10 tracked file modifications (`12` files) and untracked tests/reports remain uncommitted on top of `c2ff205`; review, stage, commit, and tag cleanly prior to VPS deployment.
2. **Pre-Cutover Production SQLite Backup & Migration (If Existing Prod Container Has Data):** Before recreating any live container currently storing data in unmounted `/app/data/call_records.db`, execute Section 3.1 (`VACUUM INTO` backup -> copy to `sqlite_prod_data` -> `chown 1000:1000` -> `PRAGMA integrity_check`).
3. **Target VPS Environment & Reverse Proxy Verification (`callingagent.sarafoodsnsk.com`):** `.env.production` values (`CALL_RECORDS_DB_PATH=/app/data/sqlite/call_records.db`, non-empty `VOICELINK_AUTH_TOKEN`, `SARVAM_API_KEY`, `DATABASE_URL`, `ADMIN_JWT_SECRET`, `POLICY_ADMIN_API_KEY`, `REDIS_PASSWORD`, `ADMIN_TRUSTED_PROXY_IPS`, `ALLOWED_HOSTS`), host `scripts/deployment_preflight.py` execution, Apache/cPanel `mod_proxy_wstunnel` + `ProxyPreserveHost On` + SELinux `httpd_can_network_connect`, and valid SSL remain `NOT VERIFIED`.
4. **Operational Hardening Items Carried from Phase 9:**
   - Repo includes Nginx config ([`deploy/nginx/citylinc.conf`](../../deploy/nginx/citylinc.conf)) only; Apache/cPanel vhost rules must follow Section 3.4 of [`PHASE9_FINAL_DEPLOYMENT_READINESS_REPORT.md`](PHASE9_FINAL_DEPLOYMENT_READINESS_REPORT.md).
   - Ensure `VOICELINK_AUTH_TOKEN` is populated in `.env.production` (webhook auth fails open if left blank).
