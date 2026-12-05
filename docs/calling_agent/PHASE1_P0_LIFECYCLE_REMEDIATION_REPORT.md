# CityLinc Calling Agent — Phase 1 P0 Call Lifecycle Remediation Report

> **Date:** 2026-12-04  
> **Scope Completed:** Call pre-check rejection lifecycle, WebSocket/telephony disconnect & idempotent termination, `start_watchdog_loop()` & `session_janitor.start()` startup/shutdown, and bounded timeout recovery duration calculations.  
> **Strict Boundary Compliance:** Zero modifications to intent detection, `conversation_context.py`, `speech_text`/TTS/STT, Sarvam configuration, database schema, `.env` credentials/secrets, SQLite->PostgreSQL dual-write synchronization, or historical `data/call_records.db` rows. `PILOT_MODE_ENABLED = False` and `VOICE_PANEL_BLOCKED = true` preserved.

---

## 1. Confirmed Root Causes Addressed in Phase 1

1. **Pre-Check Rejection Left Calls Stuck as `'initiated'`:**
   - `voicelink_routes.py` (`/incoming` and `/stream`) and `telephony_routes.py` (`/inbound`) unconditionally called `call_storage.record_incoming_attempt()` (`status='initiated'`) *even when* `check_daily_call_limit()` rejected the call (`allowed=False`).
   - WebSocket `/api/telephony/exotel/stream` `start` rejection (quota exceeded or invalid caller after `/incoming` pre-check) closed with `4003` without closing the pre-seeded `'initiated'` row; early WS disconnects before `event="start"` were also ignored.
2. **Anonymous WebSocket Disconnect Skipped DB Cleanup & Timer Cancellation:**
   - `websocket_routes.py` `finally:` gated `call_restriction_service.register_call_disconnect()` behind `if caller_phone and call_registered:`. Anonymous web sessions (`caller_phone=None`) registered under public/forwarded IPs never closed on disconnect, remaining `'connected'` until timeout or server restart.
3. **Unconnected Calls Misclassified & Terminal States Partially Protected:**
   - `CallStorageEngine.record_call_termination()` only treated `("completed", "timeout")` as terminal idempotently, allowing late events to overwrite `'rejected_limit'`/`'failed'`/`'abandoned'`, and classified never-connected `'initiated'` calls (`unconnected_busy`, `unconnected_failed`, `canceled`) as `'completed'`.
   - `atomic_check_and_register_connected()` omitted `'rejected_limit'` and other terminal states from its idempotency guard.
   - `CallRestrictionService.terminate_call_at_limit()` invoked `exotel_client.hangup_call()` and disconnect callbacks even when `record_call_termination()` returned `'already_terminated'` or `'call_not_found'`.
4. **Watchdog & `session_janitor` Never Started in Lifespan:**
   - `backend/app/main.py` `lifespan()` never called `call_restriction_service.start_watchdog_loop()` or `session_janitor.start()`.
   - `start_watchdog_loop()` and `SessionJanitor.start()` left `_running=True` when no event loop existed and had no graceful async task draining (`stop_watchdog_loop_async()`, `stop_async()`) or active timeout cancellation on shutdown.
   - `RedisSessionStore.cleanup_expired()` was a no-op that never swept `_local_fallback`.
5. **Unbounded Recovery Durations & Recovery Edge Cases:**
   - `recover_active_call_timeouts()` skipped `deadline_at IS NULL` permanently, computed overdue expired calls via `now_utc - connected_at` (causing up to `175,167.77s` / ~48.6h durations after multi-day downtime), truncated `0 < remaining < 1s` via `int(remaining_sec)`, and lacked concurrency serialization.

---

## 2. Exact Files Changed (Phase 1 Scope)

| File | Summary of Changes |
| :--- | :--- |
| `backend/app/database/call_storage.py` | Added `_parse_utc_iso()`, `TERMINAL_CALL_STATUSES`, `_resolve_terminal_status()`, `record_precheck_rejection()`, `expire_stale_initiated_calls()`; hardened `atomic_check_and_register_connected()` idempotency (`rejected_limit` & terminal states); updated `record_call_termination()` for all terminal statuses, non-negative/deadline-clamped duration calculation (`terminated_at`, `max_bounded_duration`), and accurate `failed`/`abandoned` statuses for unconnected calls. |
| `backend/app/api/voicelink_routes.py` | Recorded pre-check rejections via `record_precheck_rejection()` (`rejected_limit`/`failed`); closed pre-existing `'initiated'` rows on WS `start` 4003 rejection; added `pre_start_disconnect` cleanup in WS `finally:`. |
| `backend/app/api/telephony_routes.py` | Recorded pre-check rejections via `record_precheck_rejection()` on `/api/telephony/inbound` when `check_result.allowed` is `False`. |
| `backend/app/api/websocket_routes.py` | Changed `finally:` disconnect guard from `if caller_phone and call_registered:` to `if call_registered:` so anonymous sessions cleanly close DB rows and cancel local timers without creating phantom rows. |
| `backend/app/services/call_restriction_service.py` | Added `_recovery_lock` & `cancel_all_timeouts()`; prevented duplicate live timer rescheduling on `already_registered`; guarded `terminate_call_at_limit()` against `already_terminated`/`call_not_found`; hardened `start_watchdog_loop()`/`stop_watchdog_loop_async()`; updated `recover_active_call_timeouts()` for missing/corrupt timestamps, bounded overdue clamping, sub-second `float` timers, and no duplicate recovery timers. |
| `backend/app/services/session_store.py` | Updated `RedisSessionStore.cleanup_expired()` to sweep `_local_fallback`; hardened `SessionJanitor.start()` singleton check and added `SessionJanitor.stop_async()`. |
| `backend/app/main.py` | Started `call_restriction_service.start_watchdog_loop()` and `session_janitor.start()` safely inside `lifespan` startup; awaited clean async shutdown (`stop_watchdog_loop_async()`, `cancel_all_timeouts()`, `session_janitor.stop_async()`, `policy_broadcast_service.stop()`). |
| `tests/test_phase1_p0_call_lifecycle.py` | Added 10 comprehensive non-live Phase 1 lifecycle regression tests (using isolated temp DBs and `TestClient`). |

*(No schema DDL or `.env` changes were required or performed.)*

---

## 3. Lifecycle State Transition Table

| From State | Event / Condition | Next State | Duration / Side Effects |
| :--- | :--- | :--- | :--- |
| *(none)* | Inbound pre-check `allowed=True` | `initiated` | `0.0s`, daily counter unchanged |
| *(none)* / `initiated` | Inbound pre-check or WS `start` `rejected_daily_limit` | `rejected_limit` | `0.0s`, `disconnected_at` set, counter unchanged |
| *(none)* / `initiated` | Pre-check or WS `start` `invalid_caller` / `service_unavailable` | `failed` | `0.0s`, `disconnected_at` set, counter unchanged |
| *(none)* / `initiated` | `atomic_check_and_register_connected()` under daily limit | `connected` | Atomically increments `daily_call_counters`, sets `deadline_at` |
| *(none)* / `initiated` | `atomic_check_and_register_connected()` at daily limit | `rejected_limit` | `0.0s`, counter unchanged |
| `initiated` | Early WS hangup (`pre_start_disconnect`), carrier `busy`/`no-answer`/`canceled` | `abandoned` | `0.0s`, counter unchanged |
| `initiated` | Carrier `unconnected_failed` / `provider_failure` | `failed` | `0.0s`, counter unchanged |
| `initiated` | Explicit `expire_stale_initiated_calls(max_age)` | `abandoned` | `0.0s`, `termination_reason='stale_initiated_timeout'` |
| `connected` | Normal disconnect (`carrier_disconnect`, `client_disconnect`, `normal_hangup`) | `completed` | `max(0.0, ended - connected_at)`, timer cancelled |
| `connected` | Live limit timeout / DB watchdog / overdue crash recovery | `timeout` | Bounded: `min(elapsed, deadline_at - connected_at)` (`>= 0.0`) |
| `completed`, `timeout`, `rejected_limit`, `failed`, `abandoned`, `error` | Duplicate disconnect, duplicate webhook, late termination, pre-check retry | **Unchanged** (`already_terminated` / terminal) | Preserves original terminal status & duration |

---

## 4. Before / After Behavior Summary

| Scenario | Before Phase 1 | After Phase 1 |
| :--- | :--- | :--- |
| Pre-check daily limit rejection (`/incoming`, `/inbound`) | Inserted `'initiated'` row and left it stuck permanently | Records terminal `'rejected_limit'` with `'daily_limit_exceeded'`, `0.0s` |
| Anonymous browser WS disconnect (`/ws/conversation`) | `finally:` skipped cleanup (`caller_phone=None`); leaked timer / stuck `'connected'` -> `'timeout'` | Always invokes disconnect cleanup when `call_registered=True`; closes public-IP DB row as `'completed'` without creating phantom rows for localhost |
| Unconnected carrier webhook (`busy`, `failed`, `canceled`) | `record_call_termination()` wrote `status='completed'` | Maps `'initiated'` failures/cancels cleanly to `'failed'` / `'abandoned'` |
| Duplicate disconnect / terminal overwrite | Only `completed`/`timeout` were idempotent; `terminate_call_at_limit` still fired carrier hangup | All 6 terminal statuses are idempotent; `terminate_call_at_limit` exits early without spurious hangup calls |
| Watchdog & `session_janitor` on startup | Dead code — never started in `main.py` lifespan | Started once per worker in `lifespan`, exception-guarded, drained & cancelled on shutdown |
| Crash recovery (`recover_active_call_timeouts`) | Skipped missing `deadline_at`; wrote `now_utc - connected_at` (`175,167.77s`); `int()` truncated `<1s` timers to `0` | Synthesizes bounded deadline from `connected_at` if missing; clamps overdue timeout duration strictly at `deadline_at - connected_at`; preserves sub-second float timers |

---

## 5. Backup & Record Count Parity Verification (PII-Free)

- **Backup Created:** `C:\Users\wakad\.gemini\antigravity\brain\594ee60f-fc68-4ea8-8769-cc35dc01114d\scratch\call_records_backup_phase1.db`
- **Backup Integrity Verification:** `PRAGMA integrity_check;` -> **`ok`** (`4,628,480` bytes, source `403` rows == backup `403` rows).
- **Private Baseline File:** `C:\Users\wakad\.gemini\antigravity\brain\594ee60f-fc68-4ea8-8769-cc35dc01114d\scratch\phase1_baseline.txt`
- **Database Record Counts (`data/call_records.db`, Baseline vs Post-Fix):**

| Status / Termination Reason | Baseline Count | Post-Fix Count | Delta |
| :--- | :---: | :---: | :---: |
| `completed` (all reasons) | `209` | `209` | `0` |
| `timeout` (`max_duration_180s`) | `146` | `146` | `0` |
| `initiated` (`None` — historical) | `37` | `37` | `0` |
| `rejected_limit` (`daily_limit_exceeded`) | `11` | `11` | `0` |
| **Total `call_records`** | **`403`** | **`403`** | **`0`** |

*(Historical database records in `data/call_records.db` were preserved completely intact as required.)*

---

## 6. Verification & Regression Results

1. **Targeted Lifecycle, Telephony, Recovery, & Governance Suite:**
   - Command:
     `python -m pytest tests\test_phase1_p0_call_lifecycle.py tests\test_call_restriction_suite.py tests\test_voicelink_telephony_suite.py tests\test_phase4_session_lifecycle.py tests\test_phase_f_failure_injection.py tests\test_phase_j1_gate4_operational_readiness.py tests\test_phase_j1_gate5_pilot_governance.py tests\test_lost_property_vs_pass_intent.py -v`
   - Result: **`86 passed in 13.28s`** (`0` failed, `0` skipped — including all **10 new Phase 1 tests**).
2. **Runtime Credentials, DB Constraints, RBAC & Audit Logs Suite:**
   - Command:
     `python -m pytest tests\test_system_settings_credentials_and_runtime.py tests\e2e_admin_console\test_e2e_db_auth_rbac_audit.py -v`
   - Result: **`50 passed in 22.16s`** (`0` failed, `0` skipped).
3. **Standalone Phase F Redis Memory Acceptance Note (`test_phase_f_memory_acceptance.py`):**
   - Earlier run: `73 passed, 3 skipped` when `test_phase_f_memory_acceptance.py` was included (`f17`/`f18`/`f19` skip cleanly when `REDIS_URL` is unconfigured in standalone local mode).

---

## 7. Multi-Worker Considerations
- `CallStorageEngine` uses SQLite `WAL` + `BEGIN IMMEDIATE` serialization across workers so concurrent `record_precheck_rejection()`, `atomic_check_and_register_connected()`, and `record_call_termination()` serialize safely across Uvicorn worker processes.
- `start_watchdog_loop()` and `session_janitor.start()` run as once-per-process background tasks. Because `check_and_enforce_watchdog_deadlines()` terminates overdue rows via idempotent `BEGIN IMMEDIATE`, multiple workers running watchdog loops concurrently will cleanly yield `'terminated'` on one worker and `'already_terminated'` on peers without double-counting or double-hanging up (`terminate_call_at_limit()` suppresses Exotel REST hangup when `status == 'already_terminated'`).
- Process-local `_timeout_callbacks` (for closing a live WebSocket on the worker that owns the socket) remain local to each worker process; if a worker dies, another worker's watchdog marks DB status `'timeout'`, while live socket closure remains tied to the owning worker or carrier REST hangup (when Exotel credentials are configured).

---

## 8. Rollback Instructions
1. Restore modified Phase 1 source files from VCS (or discard only Phase 1 hunks):
   `git checkout -- backend/app/database/call_storage.py backend/app/api/voicelink_routes.py backend/app/api/telephony_routes.py backend/app/api/websocket_routes.py backend/app/services/call_restriction_service.py backend/app/services/session_store.py backend/app/main.py`
   *(Note: if uncommitted pre-Phase-1 work already existed in those files before Phase 1, revert selectively using diff hunks rather than blind `git checkout`.)*
2. Remove `tests/test_phase1_p0_call_lifecycle.py` and `docs/calling_agent/PHASE1_P0_LIFECYCLE_REMEDIATION_REPORT.md` if full workspace revert is desired.
3. Since `data/call_records.db` was **not altered** (`403` rows identical to backup), no DB restore is needed; if a snapshot restore is ever required, copy `call_records_backup_phase1.db` back to `data/call_records.db` while the backend server is stopped.

---

## 9. Known Limitations & Out-of-Scope Risks
1. **Historical Rows Unmodified:** The pre-existing `37` historical `'initiated'` rows and `27` historical `>310s` `'timeout'` rows in `data/call_records.db` remain untouched per Phase 1 non-bulk-modification rules. Future analytics will only benefit for new calls unless an explicit maintenance cleanup is approved later.
2. **SQLite -> Supabase PostgreSQL Dual-Write Gap (Deferred to Phase 4):** `_sync_to_postgres()` still omits `record_incoming_attempt`, `atomic_check_and_register_connected`, `record_call_termination`, and `record_precheck_rejection`, and Supabase still lacks 11 SQLite tables.
3. **Phase 2 & Phase 3 Defects Remaining (Deferred):** False delay/cut terminations, Turn-1 language keyword hijack, `location_declaration` destination wiping, Roman Marathi/Hinglish drops, repetition loops (Phase 2), and excessive `speech_text` length + post-playback `latency_ms` inflation (Phase 3) remain unpatched awaiting separate approval.
4. **Redis & External Carrier Credentials Unconfigured:** With `REDIS_URL=""` (`SESSION_STORE_BACKEND=memory`), cross-worker `UnifiedSession` / `ContextEngine` state is process-local; with `EXOTEL_ACCOUNT_SID`/`KEY`/`TOKEN` unset, carrier REST `hangup_call()` remains a no-op outside WS close.

---

*Phase 1 P0 Call Lifecycle Remediation Complete. Stopping here per execution rules — awaiting explicit approval before starting Phase 2.*
