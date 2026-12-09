# CityLinc — Staging Remediation Test Report

> Executed in isolated remediation worktree `C:\Users\wakad\.codex\worktrees\citylinc-staging-remediation` (`staging/remediation-d01d623`), branched from baseline `d01d6236e2728442052b34bf61ab7787b8c33314`.

---

## 1. Backend Regression & Security Test Results

Command (`CITYLINC_SKIP_DOTENV=true`):

```powershell
python -m pytest tests/test_phase2_staging_security.py tests/test_phase3_booking_kill_switch.py tests/test_staging_deployment_configs.py tests/test_phase6_metrics.py tests/test_pass_booking_service_and_concurrency.py tests/test_pass_booking_admin_api.py tests/test_phase2_voice_bookings.py tests/test_phase2_redis_config_and_preflight.py tests/test_phase12_preflight_and_webhook_security.py tests/test_exotel_voicebot_security.py tests/test_voicelink_telephony_suite.py tests/test_admin_foundation_rbac_audit.py tests/test_phase10_storage_persistence.py tests/test_session_lock_fail_closed.py tests/test_session_store_reliability.py tests/test_c01_jwt_config_security.py tests/test_m03_cors_trusted_host.py tests/test_m04_lockout_bootstrap_security.py tests/test_phase_j1_gate4_operational_readiness.py -q --tb=short
```

- **Result:** `214 passed in 104.59s` (`0 failed`, `0 skipped`).
- **Pre-existing Baseline Observation (`test_phase_i_staging_validation.py`):**
  - Executed separately in both the remediation worktree and read-only in the clean `d01d623` release checkout (`-p no:cacheprovider`): `5 passed, 2 failed, 1 skipped`.
  - `test_i1_e2e_telephony_lifecycle_trace` fails at baseline because `stream_url` omits `caller=` per commit `d01d623` phone-privacy hardening.
  - `test_i2_multi_worker_session_continuity_and_reconnection` fails offline when no local Redis server is listening on `127.0.0.1:6379`.
- **Note on Full-Repo Run (`1317` items):** Cancelled while running Playwright UI browser E2E (`tests/e2e_admin_console/*`) due to local execution time (`~1%` after ~3m); targeted suites above cover all backend security, booking, concurrency, VoiceLink, RBAC, SQLite persistence, Redis lock, config, backup, and metrics areas.

### New Remediation Tests Added

| Test Module | Count | Coverage |
|---|---|---|
| `tests/test_phase2_staging_security.py` | 4 | Staging startup fail-closed webhook auth (`WEBHOOK_AUTH_REQUIRED=true` & `VOICELINK_AUTH_TOKEN`), Redis password check, `ALLOWED_HOSTS`, non-leaking secret logs, dev defaults preserved |
| `tests/test_phase3_booking_kill_switch.py` | 4 | Missing `PASS_BOOKING_ENABLED` defaults to `False`, service/API/voice/alt-slot/reschedule enforcement when disabled vs allowed reads/cancel/check-in/complete |
| `tests/test_staging_deployment_configs.py` | 3 | Nginx `/api/admin/bookings/stream` SSE & WebSocket directives, staging Compose hardening checks, SQLite WAL online `.backup()` & `integrity_check` / `foreign_key_check` |
| `tests/test_phase6_metrics.py` | 1 | Live `/metrics` values (`citylinc_active_calls`, `citylinc_call_turns_total`, histogram, lock/SQLite/Redis error counters, `citylinc_pass_booking_enabled`) with zero PII |

---

## 2. Frontend Verification Results

Executed inside `C:\Users\wakad\.codex\worktrees\citylinc-staging-remediation\frontend`:

- `npm run test:unit`: **44 passed, 0 failed, 0 skipped** (includes `PassBookingsPage` `PASS_BOOKING_ENABLED=false` banner & disabled create/reschedule check).
- `npm run lint`: **Passed** (`eslint src`, 0 errors).
- `npm run typecheck`: **Passed** (`tsc --noEmit`, 0 errors).
- `npm run build`: **Passed** (`vite build` in `2.30s`, output built to `backend/app/static/admin/`).

---

## 3. Docker & Config Verification Results

- `docker compose -f docker-compose.staging.yml config --quiet` (with dummy test-only env interpolation values): **Exit code 0**.
- `docker build -f Dockerfile.prod -t citylinc:staging-remediation-d01d623 .`: **Exit code 0**.
- Container security & filesystem inspection on `citylinc:staging-remediation-d01d623`:
  - `User`: `appuser` (UID `1000`)
  - `Healthcheck`: `curl -fsS http://127.0.0.1:8000/health || exit 1`
  - `/app/backend/app/static/admin/index.html` and hashed `/assets/*.js`, `*.css` confirmed present inside image.
  - Sensitive file scan (`*.env*` excl. `*.example`, `*.db*`, `*.sqlite*`, `*.log`, `*.wav`, `*.mp3`, `*.zip`): **0 matches**.
  - Runtime cache directories (`/app/data/sqlite`, `/app/data/tts_cache`, `/app/logs`): **empty**.
- `nginx -t` binary/container syntax check: **Not executed locally** (neither host `nginx` binary nor local `nginx` Docker image available offline). Covered structurally by `tests/test_staging_deployment_configs.py`.

---

## 4. Source & Compilation Checks

- `python -m py_compile` across all modified/created Python modules: **Exit code 0**.
- `git diff --check`: **Exit code 0** (0 trailing-whitespace/conflict markers).
- `.env.staging` presence check: **False** (never created).
- Workspace isolation check: original workspace (`d:\calling agent  vinu\calling_agent_vinu`) and clean release checkout (`C:\Users\wakad\.codex\worktrees\citylinc-release\calling_agent_vinu`) verified completely untouched.

---

## 5. Final Staging Gate Summary

- **Local Code, Configuration, Image & Security Gates:** Passed.
- **External Staging Infrastructure Gates (Host, DNS, TLS, Firewall, Proxy Runtime, Exotel/VoiceLink Live UAT, Persistent Volume Survival):** **UNVERIFIED**.
- **Overall Release Decision:** **STAGING NO-GO** (Ready for Staging Infrastructure Review & Provisioning).
