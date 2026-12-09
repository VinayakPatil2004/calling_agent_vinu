# CityLinc Redis Pub/Sub Multi-Worker Booking Event Test Report

**Branch:** `feature/booking-redis-pubsub`
**Base Commit:** `c8a27c6868186a44ce89afe00a3a6459c8e79cb5`
**Test Environment:** Isolated worktree `C:\Users\wakad\.codex\worktrees\citylinc-redis-pubsub`, `CITYLINC_SKIP_DOTENV=true`, `PASS_BOOKING_ENABLED=true` (test-scoped)

---

## 1. Mocked / Fault-Injected Unit Tests (`tests/test_booking_event_broker.py`)

Executed with `C:\Python314\python.exe -m pytest tests/test_booking_event_broker.py -v`: **7 passed (0 failed, 0 skipped)** in `2.04s`.

| Test Case | Verification Scope | Method | Result |
|---|---|---|---|
| `test_envelope_schema_uniqueness_and_pii_exclusion` | Version `"1.0"`, 100 unique UUID `event_id`s, stripping phones, names, transcripts, JWTs, Redis URLs | Pure unit | PASSED |
| `test_local_registry_and_dead_subscriber_cleanup` | Subscribe/unsubscribe, closed-loop pruning, bounded queue overflow (`maxsize=100`) counter | In-memory | PASSED |
| `test_simulated_pubsub_same_worker_and_cross_worker_single_delivery` | 4 simulated workers, multi-client SSE delivery, zero duplicate local+Redis loopback, duplicate `event_id` suppression | `_InMemoryPubSubHub` double | PASSED |
| `test_disconnect_reconnect_resubscription_and_clean_shutdown` | Simulated socket drop mid-stream, backoff reconnect, single active subscription, clean task/queue teardown | `_InMemoryPubSubHub` fault injection | PASSED |
| `test_failed_tx_emits_no_event_and_commit_survives_redis_outage` | SQLite commit preserved + local fallback during publish outage; full-capacity rollback emits 0 events; no secrets/PII in logs | SQLite + injected `ConnectionError` | PASSED |
| `test_redis_auth_failure_handled_safely_without_leaking_secret` | `WRONGPASS` publish & subscribe errors handled safely, secret redacted from logs & health status | `_InMemoryPubSubHub` fault injection | PASSED |
| `test_unauthorized_sse_rejected_and_metrics_low_cardinality` | `/api/admin/bookings/stream` returns `401` unauthenticated/invalid JWT; `/metrics` renders all 5 booking Pub/Sub counters | FastAPI `TestClient` | PASSED |

---

## 2. Genuine Cross-Process Live Redis 7 Integration Tests (`tests/test_booking_redis_pubsub_multiworker.py`)

Executed against an ephemeral password-authenticated **`redis:7-alpine`** Docker container bound to loopback `127.0.0.1:16399` (`CITYLINC_TEST_REDIS_URL=redis://:***@127.0.0.1:16399/0`, container removed cleanly immediately after the test run).
Command: `C:\Python314\python.exe -m pytest tests/test_booking_redis_pubsub_multiworker.py -v`: **2 passed (0 failed, 0 skipped)** in `8.44s`.

| Test Case | Genuine Infrastructure Scope | Result |
|---|---|---|
| `test_real_redis_four_worker_cross_process_sse_delivery` | Spawns **4 distinct OS child processes** (`multiprocessing` `spawn` context, 4 distinct PIDs) running independent `BookingEventBroker` + FastAPI `stream_booking_events` SSE iterators sharing a SQLite WAL database and live Redis 7 Pub/Sub (`citylinc:booking_events:v1`). Verifies: (1) independent Redis monitor sees published envelope without raw phone or name; (2) booking created on Worker 1 delivers `booking.created` SSE chunk **exactly once** to Worker 1 (same-worker) and Workers 2, 3, 4 (cross-worker) with identical `event_id`; (3) booking cancelled on Worker 3 delivers `booking.updated` **exactly once** to all 4 workers; (4) shared SQLite database reflects `CANCELLED` across workers. | PASSED (Real Redis 7) |
| `test_real_redis_pubsub_disconnect_and_resubscription` | Connects publisher & subscriber brokers to live Redis 7, verifies pre-drop `booking.created` delivery, terminates active pubsub TCP socket on Redis via `CLIENT KILL TYPE pubsub`, waits for automatic reconnect/resubscription (`wait_until_ready`), and confirms subsequent `booking.updated` delivers **exactly once** without duplicate delivery. | PASSED (Real Redis 7) |

---

## 3. Regression Suite Execution Summary

### Compilation & Hygiene
- `python -m py_compile` on all 7 modified/added Python files: **Exited 0**.
- `git diff --check`: **Exited 0**.

### Targeted Backend Regression Batches
1. **Booking, RBAC, Concurrency, Voice Bookings, Kill Switch, Metrics, Redis/Session/Security Batch (13 test files):**
   - `tests/test_booking_event_broker.py` (7 passed)
   - `tests/test_pass_booking_admin_api.py` (3 passed)
   - `tests/test_pass_booking_service_and_concurrency.py` (7 passed)
   - `tests/test_phase2_voice_bookings.py` (44 passed)
   - `tests/test_phase3_booking_kill_switch.py` (4 passed)
   - `tests/test_phase6_metrics.py` (1 passed)
   - `tests/test_staging_deployment_configs.py` (passed)
   - `tests/test_phase2_redis_config_and_preflight.py` (passed)
   - `tests/test_admin_foundation_rbac_audit.py` (passed)
   - `tests/test_session_store_reliability.py` (passed)
   - `tests/test_redis_multi_worker_broadcast.py` (passed)
   - `tests/test_phase12_preflight_and_webhook_security.py` (passed)
   - `tests/test_phase7_production_readiness.py` (pre-existing baseline failure: `test_dockerignore_excludes_recursive_env_and_sqlite_artifacts` asserting literal `**/.env` in untouched `.dockerignore`)
   - **Total:** **160 passed, 1 pre-existing baseline failure** (`44.87s`).
2. **Staging Security & Telephony Webhook Security Batch:**
   - `tests/test_phase2_staging_security.py` + `tests/test_exotel_voicebot_security.py`: **19 passed, 0 failed** (`18.08s`).

---

## 4. Honest Limitations & Scope Notes

- **Frontend Worktree `node_modules`:** Because `C:\Users\wakad\.codex\worktrees\citylinc-redis-pubsub` is an isolated Git worktree without `frontend/node_modules`, `npm run test:unit` passed 28 pure-Node tests and failed 3 specs importing `react` (`ERR_MODULE_NOT_FOUND`). Zero frontend source files or SSE wire contracts (`event: connected` / `event: booking.created` / `event: booking.updated` / `event: slot.updated` + `data: {...}` JSON) were modified; `PassBookingsPage.jsx` continues triggering `setReloadTick(n + 1)` on non-`connected` events and keeping the 12-second polling fallback when SSE disconnects.
- **At-Most-Once Pub/Sub Semantics:** Redis Pub/Sub is intentionally non-durable; events published while a worker's Pub/Sub connection is disconnected are not replayed upon reconnect. Clients recover automatically via the existing 12-second polling fallback and database-backed REST queries.
- **Production Config Compatibility:** `docker-compose.prod.yml` preserves `UVICORN_WORKERS=${UVICORN_WORKERS:-4}` and existing `citylinc-redis`; `docker compose -f docker-compose.prod.yml config` was not run without `.env.production` (excluded cleanly from Git worktrees), and staging `docker-compose.staging.yml` remains unchanged at `UVICORN_WORKERS=1`.
