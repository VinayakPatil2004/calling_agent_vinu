# Phase 12 — Production Security & Deployment Preflight Remediation Report

**Timestamp:** `2026-12-06T16:55:00+05:30` (Asia/Kolkata)  
**Working Directory:** `D:\calling agent  vinu\calling_agent_vinu`  
**Reference:** [`PHASE11_FINAL_INDEPENDENT_REVIEW.md`](PHASE11_FINAL_INDEPENDENT_REVIEW.md)

## Final Verdict

**PREFLIGHT REMEDIATION PASSED WITH LIMITATIONS**

All four Phase 12 tasks—fail-closed VoiceLink/Telephony webhook token enforcement, Apache/cPanel deployment configuration documentation, credential-redacted PostgreSQL preflight validation, and preflight SQLite / `.dockerignore` / Compose cleanup—have been implemented, reviewed, and verified with **`301 passed, 0 failed, 0 skipped`** (`exit 0`), `scripts/deployment_preflight.py` (`exit 0`), `docker compose -f docker-compose.staging.yml config --quiet` (`exit 0`, zero warnings), and `git diff --check` (`exit 0`). Limitations strictly reflect non-VPS scope boundaries: live VPS `.env.production` values, remote PostgreSQL `SELECT 1` connectivity (`live connectivity & schema NOT VERIFIED`), live Apache/cPanel proxy rules, and SSL on `callingagent.sarafoodsnsk.com` remain unverified, and uncommitted working-tree changes await commit approval.

---

## 1. Remediations Implemented

### Task 1 — VoiceLink & Telephony Webhook Authentication
- **[`backend/app/core/config.py`](../../backend/app/core/config.py):**
  - Fixed empty-string shadowing so `VOICELINK_AUTH_TOKEN` falls back cleanly to `TELEPHONY_AUTH_TOKEN` when blank (`os.getenv("VOICELINK_AUTH_TOKEN") or os.getenv("TELEPHONY_AUTH_TOKEN") or ""`), plus runtime property `Settings.effective_voicelink_auth_token`.
  - Added `Settings.WEBHOOK_AUTH_REQUIRED` (defaults `True` when process `ENVIRONMENT == "production"`, overridable via `WEBHOOK_AUTH_REQUIRED=true|false`) and `validate_webhook_auth_token()` (rejects blank, `< 16` chars, and placeholder tokens without echoing any secret).
- **[`backend/app/main.py`](../../backend/app/main.py):**
  - Consolidated fail-closed environment, JWT, admin key, `WEBHOOK_AUTH_REQUIRED` + `effective_voicelink_auth_token`, CORS, and TrustedHost gates into `_enforce_startup_security_gates()` executed prior to service/router imports so invalid production configurations fail startup immediately (`exit 1`) before touching PostgreSQL or Redis pools.
- **[`backend/app/api/voicelink_routes.py`](../../backend/app/api/voicelink_routes.py) & [`backend/app/api/telephony_routes.py`](../../backend/app/api/telephony_routes.py):**
  - Replaced `==` string checks with constant-time `hmac.compare_digest` in `_verify_voicelink_auth()` and `_verify_webhook_auth()`.
  - Enforced fail-closed `401` rejection whenever `ENVIRONMENT == "production"` or `WEBHOOK_AUTH_REQUIRED` is active and no token is configured (blank tokens never silently permit unauthenticated production webhooks).
  - Preserved documented local development open-webhook behavior when `ENVIRONMENT != "production"` and `WEBHOOK_AUTH_REQUIRED=false` and no token is configured; never logs token values.
- **[`.env.production.example`](../../.env.production.example):** Documented `WEBHOOK_AUTH_REQUIRED=true` alongside `TELEPHONY_AUTH_TOKEN` / `VOICELINK_AUTH_TOKEN`.

### Task 2 — Apache / cPanel Deployment Readiness
- Added **[`deploy/apache/citylinc.conf.example`](../../deploy/apache/citylinc.conf.example)** and updated **[`deploy/ALMALINUX_8_PRODUCTION_GUIDE.md`](../../deploy/ALMALINUX_8_PRODUCTION_GUIDE.md)** documenting:
  - Required Apache modules: `mod_proxy`, `mod_proxy_http`, `mod_proxy_wstunnel`, `mod_rewrite`, `mod_headers`, `mod_ssl`.
  - `ProxyPreserveHost On` (for FastAPI `TrustedHostMiddleware`), `RequestHeader set X-Forwarded-Proto "https"`, and `RequestHeader set X-Forwarded-Port "443"`.
  - Explicit WebSocket upgrade rules (`ws://127.0.0.1:8000/...`) for `/api/telephony/exotel/stream` and `/ws/` placed prior to `ProxyPass /`, with `TimeOut 300`, `ProxyTimeout 300`, and `LimitRequestBody 15728640`.
  - SELinux boolean verification commands (`getsebool httpd_can_network_connect`, `setsebool -P httpd_can_network_connect 1`). Live VPS was not touched.

### Task 3 & Task 4 — PostgreSQL Preflight, Legacy DB Removal, `.dockerignore` & Compose
- **[`scripts/deployment_preflight.py`](../../scripts/deployment_preflight.py):**
  - Removed legacy `data/citylinc.db` dependency from `check_required_files()`, added core dataset files (`all_routes_stops.json`, `citylinc_timetables.json`), and added `settings.CALL_RECORDS_DB_PATH` validation (host `/app/data/sqlite` Compose/Dockerfile volume check when run outside container, or `validate_sqlite_storage_path()` directly).
  - Added `check_postgres_and_replication_config()`: explicitly identifies SQLite (`16` tables) as authoritative and PostgreSQL as optional best-effort write replication (`call_records`, `call_transcripts`), rejects `[YOUR-PASSWORD]` / malformed URLs / missing SQLAlchemy or `psycopg`/`psycopg2` drivers without printing credentials, supports opt-in live `SELECT 1` probing (`PREFLIGHT_CHECK_DB_CONNECTIVITY=true`), and explicitly reports `live connectivity & schema NOT VERIFIED` in offline runs.
  - Integrated production `WEBHOOK_AUTH_REQUIRED` token check and `check_postgres_and_replication_config()` into `check_environment_and_secrets()` and `run_all_preflight_checks()`.
- **[`.dockerignore`](../../.dockerignore):** Added `**/node_modules`.
- **[`docker-compose.staging.yml`](../../docker-compose.staging.yml):** Removed obsolete `version: '3.8'` header.

---

## 2. Verification & Regression Results (Post-Final-Edit)

| Check / Suite | Exit Code | Result | Notes |
|---|---|---|---|
| **Combined Security, Preflight, Storage & Regression Batch** (`python -m pytest tests/test_phase12_preflight_and_webhook_security.py tests/test_phase10_storage_persistence.py tests/test_phase7_production_readiness.py tests/test_phase2_redis_config_and_preflight.py tests/test_phase_j1_gate4_operational_readiness.py tests/test_m04_lockout_bootstrap_security.py tests/test_voicelink_telephony_suite.py tests/test_c03_voicelink_query_intel_security.py tests/test_phase_j_pilot_acceptance.py tests/test_session_store_reliability.py tests/test_phase4b_concurrency_cas.py tests/test_phase1_p0_call_lifecycle.py tests/test_phase2_intent_and_repetition.py tests/test_phase3_resilience.py tests/test_phase4_session_lifecycle.py tests/test_phase4a_cross_worker_persistence.py tests/test_admin_foundation_rbac_audit.py tests/test_h01_security_headers_and_storage.py tests/test_l03_audit_export_logging.py tests/test_l04_validation_atomic_and_errors.py tests/test_webrtc_session_persistence.py tests/test_redis_multi_worker_broadcast.py tests/e2e_admin_console/test_e2e_db_auth_rbac_audit.py -q`, `task-21923`) | `0` | **`301 passed, 0 failed, 0 skipped`** (`78.48s`) | Includes all `8` tests in [`tests/test_phase12_preflight_and_webhook_security.py`](../../tests/test_phase12_preflight_and_webhook_security.py), `14/14` Phase 10 tests, `15/15` Gate 4 preflight tests |
| **`python scripts/deployment_preflight.py`** | `0` | **ALL 7 STAGES PASS** | Redacted Postgres target `postgresql://aws-0-ap-south-1.pooler.supabase.com:6543/postgres` (`driver=psycopg2`; `live connectivity & schema NOT VERIFIED`), `SQLite` validated (`call_records.db`), `315` routes / `3547` timetables / `1187` stations / `19` policies |
| **`docker compose -f docker-compose.staging.yml config --quiet`** | `0` | **Valid, zero warnings** | Empty `stderr` after removing obsolete `version: '3.8'` |
| **`git diff --check`** | `0` | **Clean** | Zero whitespace/conflict markers |
| **Secret & Binary Artifact Audit (`run_phase11_secret_audit.py`)** | `0` | **`0` hits** | Verified cumulative diff and untracked files contain zero real secrets or `.db`/`.env` artifacts |

---

## 3. Independent Review & Remaining Limitations

- **All Phase 11 Medium Security & Low Hygiene Findings Resolved Locally:** VoiceLink/Telephony production webhook fail-closed gap, Apache/cPanel proxy documentation gap, PostgreSQL preflight visibility, legacy `data/citylinc.db` preflight coupling, `.dockerignore` `**/node_modules`, and `docker-compose.staging.yml` obsolete `version` warning are all fixed and test-verified.
- **Preserved Environment:** Zero edits to real `.env*` or host `data/*.db`; zero git staging/commits; host `PID 18464` (`task-20270`), `task-20011` (`cloudflared`), `citylinc-phase10-*`, `citylinc-phase8-*`, `citylinc-phase4b-*`, and `citylinc-staging-redis` remain running untouched.
- **Remaining Operational Limitations Before Cutover:**
  1. Uncommitted working tree awaits explicit commit & release tag approval.
  2. Remote VPS `.env.production` (including non-empty `VOICELINK_AUTH_TOKEN`), live `PREFLIGHT_CHECK_DB_CONNECTIVITY=true` PostgreSQL check, pre-cutover `VACUUM INTO` DB migration (if an unmounted prod container exists), Apache/cPanel VirtualHost deployment, SELinux `httpd_can_network_connect`, and SSL on `callingagent.sarafoodsnsk.com` remain `NOT VERIFIED`.
  3. Two pre-existing host-`backend/.env`-sensitive tests (`test_c01_jwt_config_security.py`, `test_m03_cors_trusted_host.py`) remain dependent on developer `backend/.env` absence during clean-env local runs (excluded from Docker builds via `.dockerignore`).
