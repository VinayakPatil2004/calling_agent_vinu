# CityLinc Admin Operations & Complaint Management Console — E2E Test Suite

Opaque-box, requirement-driven end-to-end test suite covering Features `F1`–`F14` (`PROJECT.md` & `ORIGINAL_REQUEST.md` `R1`–`R4`) across **4 test tiers (`166` tests total)**.

## Suite Layout (10 Files)
1. `__init__.py` — Package marker.
2. `conftest.py` — Inherits `tests/conftest.py` (`isolated_test_db`, offline STT/TTS/LLM mocks) + adds `e2e_isolation_guard` (`_pg_engine=None`, resets all 3 circuit breakers, preserves `ENVIRONMENT="development"` and `PILOT_MODE_ENABLED=False`), `api_client`, `super_admin_session`, `role_sessions`, `auth_headers`, `seeded_telephony_data`, `live_admin_server` (in-process Uvicorn), and `cdp_browser` (offline Chrome CDP via `websockets`).
3. `helpers.py` — Contract-flexibility JSON extractors, auth/user helpers, raw PII/secret assertions, audit & WAL/FK verifiers, and `CDPBrowserSession`.
4. `README.md` — This file.
5. `test_e2e_db_auth_rbac_audit.py` — `F1` (DB Schema & WAL), `F2` (Admin Users & 6-role RBAC), `F3` (Append-only Audit Logs) + `T3-PW-04, 05, 10`.
6. `test_e2e_overview_calls_analytics.py` — `F5` (Operations Overview), `F6` (Call Management & PII Masking), `F8` (Analytics) + `T3-PW-01, 14`.
7. `test_e2e_query_intel_health_knowledge.py` — `F7` (Query Intelligence), `F9` (System Health), `F10` (Read-Only Transit Knowledge) + `T3-PW-02, 03`.
8. `test_e2e_complaints_incidents.py` — `F11` (Complaints Lifecycle & SLA), `F12` (Incidents Lifecycle & SEV-1..4) + `T3-PW-08, 09`.
9. `test_e2e_non_regression_governance.py` — `F4 / R3` (CORS `PATCH`, `/api/telephony/exotel/*`, `PILOT_MODE_ENABLED=False`, PBX `0253-2570000`) + `T3-PW-06, 07, 13`.
10. `test_e2e_frontend_docs_workflows.py` — `F13` (React `/admin` SPA + Chrome CDP), `F14` (7 required docs in `docs/admin_console/`), `T3-PW-11, 12, 15, 16`, and all 8 Tier 4 Real-World Municipal Scenarios (`T4-E2E-01`..`T4-E2E-08`).

## Running Commands

- **Collection Check (Pre-implementation & Post-implementation)**:
  ```powershell
  python -m pytest tests/e2e_admin_console --collect-only -q
  ```
- **Existing Calling-Agent Tests Only (During M1–M5)**:
  ```powershell
  python -m pytest --ignore=tests/e2e_admin_console -v
  ```
- **Run Full E2E Suite (M6 Verification)**:
  ```powershell
  python -m pytest tests/e2e_admin_console -v
  ```
- **Run Unified Full Repository Suite (M6 Gate)**:
  ```powershell
  node tests/test_app_capture_lifecycle.js
  python -m pytest -v
  ```
