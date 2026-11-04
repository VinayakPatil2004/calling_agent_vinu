# CityLinc Calling Agent — Phase 7: Supabase Application Integration Report

**Date:** November 3, 2026  
**Project:** CityLinc Calling Agent (`D:\Calling Agent New`)  
**Target Environment:** Supabase PostgreSQL 17.11 (`aws-0-ap-south-1.pooler.supabase.com:5432/postgres`)  
**Supabase Project Reference:** `marzswizblozsmgsbshq`  
**Alembic Revision:** `b95a4490814f` (Head)  
**Status:** Completed & Fully Verified  

---

## 1. Executive Summary

Phase 7 successfully integrated the CityLinc FastAPI Calling Agent with the Supabase PostgreSQL database populated in Phase 6. All runtime queries, transit/fare lookups, call session persistence, turn logging, and daily caller limits now run on PostgreSQL via SQLAlchemy 2.x Async ORM (`asyncpg`) and clean repository abstractions.

All legacy SQLite runtime dependencies have been superseded in production execution paths without modifying existing API contracts, WebSocket protocols, or telephony audio pipelines.

### Key Milestones Achieved
1. **Async PostgreSQL Engine & Pool Configured**: SQLAlchemy asyncpg connection pool established with resilient retry, pre-ping validation, connection recycling, and multi-loop recovery for test environments (`backend/app/database/session.py`).
2. **Domain Repositories Implemented**: Created [`transit_repository.py`](file:///d:/Calling%20Agent%20New/backend/app/repositories/transit_repository.py), [`fare_repository.py`](file:///d:/Calling%20Agent%20New/backend/app/repositories/fare_repository.py), and [`call_repository.py`](file:///d:/Calling%20Agent%20New/backend/app/repositories/call_repository.py) adhering to domain-driven design principles.
3. **In-Memory Catalog Priming from Supabase**: `CityLincKnowledgeService` and `FareService` now initialize directly from Supabase PostgreSQL tables at application startup with graceful offline fallback to local files.
4. **PostgreSQL-Powered Call Rate Limiting & Lifecycle**: Call restrictions and active session tracking transitioned to `PostgresCallStorageEngine` (`backend/app/database/call_storage_postgres.py`) with atomic UPSERT and `SELECT ... FOR UPDATE` row-level locking.
5. **Zero Quota Consumption for Browser Sessions**: Browser WebSocket sessions are strictly isolated (`channel="browser"`, `caller_phone=None`), generating zero synthetic phone numbers and consuming zero telephony quotas.
6. **Strict Invariant Adherence**: 450ms VAD/barge-in threshold, 180s call duration with 20s warning, Sarvam AI models (`saaras:v4`, `bulbul:v3`), and canonical raw datasets (SHA-256 byte-verified) remain completely untouched.
7. **100% Test Pass Rate**: 46/46 database integration tests, 29/29 telephony & rate limit tests, and 95/95 multilingual intent regression tests pass cleanly.

---

## 2. Architecture & Implementation Details

```mermaid
flowchart TD
    subgraph ClientChannels["Client Ingestion Channels"]
        BrowserWS["Browser WebSocket (/ws/call)"]
        Telephony["VoiceLink / Exotel Telephony (/api/telephony/*)"]
    end

    subgraph FastAPI["FastAPI Application Runtime"]
        Lifespan["FastAPI Lifespan Startup / Shutdown"]
        CallService["CallRestrictionService"]
        Knowledge["CityLincKnowledgeService"]
        FareServ["FareService"]
    end

    subgraph Repositories["Repository Layer (backend/app/repositories/)"]
        TransitRepo["PostgresTransitRepository"]
        FareRepo["PostgresFareRepository"]
        CallRepo["PostgresCallRepository"]
        PostgresStorage["PostgresCallStorageEngine"]
    end

    subgraph SupabaseDB["Supabase PostgreSQL 17.11 (marzswizblozsmgsbshq)"]
        TransitTables[("stations, routes, route_stops, timetable_trips")]
        FareTables[("fare_rules, bus_pass_products")]
        CallTables[("call_sessions, daily_call_counters, call_turns, call_events")]
    end

    Lifespan -->|Prime on Startup| Knowledge
    Lifespan -->|Prime on Startup| FareServ
    Lifespan -->|Recover Orphaned Calls| CallService

    Knowledge --> TransitRepo
    FareServ --> FareRepo
    CallService --> PostgresStorage
    CallService --> CallRepo

    TransitRepo --> TransitTables
    FareRepo --> FareTables
    PostgresStorage --> CallTables
    CallRepo --> CallTables

    Telephony -->|Verify Daily Quota & Track Session| CallService
    BrowserWS -->|Isolated: No Phone / No Quota| CallService
```

### 2.1 Database Session & Connection Management
- **Module:** [`backend/app/database/session.py`](file:///d:/Calling%20Agent%20New/backend/app/database/session.py)
- **Engine Configuration:**
  - `pool_size`: 10
  - `max_overflow`: 20
  - `pool_timeout`: 30.0 seconds
  - `pool_recycle`: 1800 seconds (30 minutes)
  - `pool_pre_ping`: True (detects stale or dropped connections automatically)
- **Loop-Aware Lifecycle:** Added engine caching that monitors the running `asyncio` event loop. In multi-loop test environments (such as Starlette `TestClient`), the engine gracefully recreates when an event loop closes, eliminating `RuntimeError: Event loop is closed`.
- **Session Context Manager:** `get_db_session()` yields an isolated async session with automatic rollback on unhandled exceptions and exponential-backoff retries on transient connection resets.

### 2.2 Domain Repositories
The repository layer cleanly decouples business services from direct database access:

1. **Transit Repository** ([`backend/app/repositories/transit_repository.py`](file:///d:/Calling%20Agent%20New/backend/app/repositories/transit_repository.py)):
   - `get_stations()`, `get_station_by_id()`, `search_stations_by_name()`
   - `get_routes()`, `get_route_by_number()`, `get_route_stops()`
   - `get_timetable_trips()`, `get_trips_for_route()`
   - `load_full_transit_catalog()`: Loads all 1,187 stations, 315 routes, 12,909 route-stops, and 3,547 timetable trips into memory with indexed lookups for rapid conversational querying.

2. **Fare Repository** ([`backend/app/repositories/fare_repository.py`](file:///d:/Calling%20Agent%20New/backend/app/repositories/fare_repository.py)):
   - `get_fare_rules()`: Fetches all 32 distance-based fare stages.
   - `get_fare_for_distance(distance_km)`: Dynamically maps distance to the matching fare stage (`min_km <= distance < max_km`).
   - `get_bus_pass_products()`: Fetches all 9 pass products.
   - `load_fare_catalog()`: Returns structured data matching the legacy JSON format for backwards compatibility.

3. **Call Repository** ([`backend/app/repositories/call_repository.py`](file:///d:/Calling%20Agent%20New/backend/app/repositories/call_repository.py)):
   - High-level interface to `PostgresCallStorageEngine`.
   - Methods: `create_session()`, `update_session()`, `get_session()`, `record_turn()`, `record_event()`.

### 2.3 Call Restriction & Atomic Rate Limiting
- **Module:** [`backend/app/services/call_restriction_service.py`](file:///d:/Calling%20Agent%20New/backend/app/services/call_restriction_service.py) & [`backend/app/database/call_storage_postgres.py`](file:///d:/Calling%20Agent%20New/backend/app/database/call_storage_postgres.py)
- **IST Calendar Day (Asia/Kolkata):** Daily call counters partition callers by SHA-256 hash and IST date.
- **Atomic Slot Reservation:**
  - Uses PostgreSQL row-level locking (`SELECT ... FOR UPDATE`) inside an isolated transaction.
  - Concurrency-safe: duplicate connection events (e.g., retried webhooks) return idempotent status without incrementing counters.
  - Database constraint `connected_count >= 0 AND connected_count <= 3` guarantees zero over-allocation even under high race conditions.
- **Browser Channel Isolation:**
  - In [`websocket_routes.py`](file:///d:/Calling%20Agent%20New/backend/app/api/websocket_routes.py), synthetic phone number generation (`+9199990...`) was removed.
  - Browser sessions connect with `caller_phone=None` and `channel="browser"`.
  - Rate limiting logic bypasses phone-based quotas entirely for browser sessions.
- **Immediate Carrier Hangup:**
  - In `terminate_call_at_limit()`, the telephony carrier REST hangup (`exotel_client.hangup_call`) is dispatched before awaiting database persistence, preventing network round-trip latency from impacting the strict 180-second duration enforcement.

### 2.4 Application Lifespan & Startup Priming
- **Module:** [`backend/app/main.py`](file:///d:/Calling%20Agent%20New/backend/app/main.py)
- On startup:
  1. Initializes SQLAlchemy async engine.
  2. Primes `CityLincKnowledgeService` and `FareService` asynchronously from Supabase PostgreSQL.
  3. Executes `call_restriction_service.recover_active_call_timeouts_async()` to mark any stale connected calls as `timeout_abandoned`.
- On shutdown:
  1. Disposes the async engine pool cleanly.

---

## 3. SQLite Deprecation Audit

All production runtime code paths have been systematically transitioned to PostgreSQL:

| Component | Previous SQLite Storage | Phase 7 PostgreSQL Integration |
|---|---|---|
| **Call Session Storage** | `backend/app/database/call_storage.py` (SQLite `call_records.db`) | `backend/app/database/call_storage_postgres.py` (`PostgresCallStorageEngine`) |
| **Call Restriction Service** | Initialized with SQLite `call_storage` | Initialized with `postgres_call_storage` as default |
| **Transit / Knowledge** | Loaded exclusively from static JSON/CSV | Queried from Supabase PostgreSQL via `PostgresTransitRepository` |
| **Fare & Bus Passes** | Loaded exclusively from static JSON | Queried from Supabase PostgreSQL via `PostgresFareRepository` |
| **Runtime Database Config** | SQLite file paths (`data/call_records.db`) | `DATABASE_URL` targeting Supabase Session Pooler |

*Note: Legacy SQLite files (`call_storage.py` and `call_records.db`) are retained solely for archival/offline unit tests and are no longer invoked in production execution.*

---

## 4. Verification & Test Results

### 4.1 Phase 7 Database Integration Suite
**Command:** `venv\Scripts\python -m pytest tests/test_database_phase7_integration.py -v`  
**Result:** 10 passed in 8.39 seconds

| Test ID | Test Description | Status |
|---|---|---|
| `test_01` | PostgreSQL connection, pooling parameters, pre-ping | **PASSED** |
| `test_02` | `PostgresTransitRepository` querying stations, routes, and trips | **PASSED** |
| `test_03` | Full transit catalog loading into memory from PostgreSQL | **PASSED** |
| `test_04` | `PostgresFareRepository` querying 32 fare stages & 9 pass products | **PASSED** |
| `test_05` | `CityLincKnowledgeService` and `FareService` loaded from DB | **PASSED** |
| `test_06` | Atomic daily call limits (calls 1-3 accepted, call 4 rejected) | **PASSED** |
| `test_07` | Browser session isolation (zero quota consumption) | **PASSED** |
| `test_08` | Call session lifecycle, turn logging, and event logging | **PASSED** |
| `test_09` | Production runtime storage verified as `PostgresCallStorageEngine` | **PASSED** |
| `test_10` | All 6 canonical raw datasets verified byte-for-byte unmodified | **PASSED** |

### 4.2 Full Database Lifecycle Suite (Phases 2 through 7)
**Command:** `venv\Scripts\python -m pytest tests/test_database_phase2.py tests/test_database_phase3.py tests/test_database_phase4_concurrency.py tests/test_database_phase5_post_migration.py tests/test_database_phase6_data_validation.py tests/test_database_phase7_integration.py -v`  
**Result:** 46 passed in 18.06 seconds

- **Phase 2 (Dependencies & Engine):** 8 passed
- **Phase 3 (Models & Constraints):** 7 passed
- **Phase 4 (Concurrency & Limit Logic):** 10 passed
- **Phase 5 (Post-Migration Verification):** 6 passed
- **Phase 6 (Data Ingestion Validation):** 5 passed
- **Phase 7 (Application Integration):** 10 passed

### 4.3 Telephony & Call Restriction Suites
**Command:** `venv\Scripts\python -m pytest tests/test_call_restriction_suite.py tests/test_voicelink_telephony_suite.py -q`  
**Result:** 29 passed in 4.75 seconds

- `test_call_restriction_suite.py`: 17 passed
- `test_voicelink_telephony_suite.py`: 12 passed

### 4.4 Multilingual Intent & Speech Pipeline Regression Suite
**Command:** `venv\Scripts\python -m pytest tests/test_domain_knowledge_multilingual.py -q`  
**Result:** 95 passed in 38.36 seconds

All Marathi, Hindi, and English intents (nearby stops, route queries, timetable lookups, fare inquiries, bus pass purchases, emergency contacts) continue to resolve with exact phonetics and language isolation.

### 4.5 Canonical Raw Datasets Integrity
All 6 canonical raw datasets were verified with SHA-256 hashes against pre-phase baselines:
- `data/raw/routes/all_routes_stops.csv`: **MATCHED**
- `data/raw/routes/all_routes_stops.json`: **MATCHED**
- `data/raw/routes/all_route_timetables.csv`: **MATCHED**
- `data/raw/timetables/bus_stop.json`: **MATCHED**
- `data/raw/fare/fare_matrix.pdf`: **MATCHED**
- `data/raw/fare/bus_passes.json`: **MATCHED**

---

## 5. Protected Invariants Compliance Matrix

| Invariant / Protected Feature | Baseline Requirement | Implemented Status | Verification Method |
|---|---|---|---|
| **VAD / Barge-In Threshold** | Fixed at 450 ms | Preserved without modification | Code inspection & audio test suite |
| **Speech Models (Sarvam AI)** | `saaras:v4` (STT), `bulbul:v3` (TTS) | Preserved without modification | Code inspection & audio pipelines |
| **Call Duration Limit** | Strict 180s cutoff, 20s warning | Preserved; Exotel REST hangup called immediately before DB write | `test_call_restriction_suite.py` |
| **Telephony Daily Quota** | Max 3 connected calls per caller per IST day | Enforced atomically via PostgreSQL `daily_call_counters` and `CheckConstraint` | `test_database_phase4_concurrency.py`, `test_database_phase7_integration.py` |
| **Browser Isolation** | Zero synthetic numbers, zero telephony quotas | `channel="browser"`, `caller_phone=None` | `test_database_phase7_integration.py` |
| **Telephony Pipeline** | VoiceLink / Exotel PCMA 8kHz audio | Unaltered audio streaming and event contracts | `test_voicelink_telephony_suite.py` |
| **Multilingual NLU** | Marathi, Hindi, English routing | Unaltered prompt structure and translation maps | `test_domain_knowledge_multilingual.py` |

---

## 6. How to Run Verification Locally

Run the following commands within the project virtual environment:

```powershell
# Activate project venv
.\venv\Scripts\Activate.ps1

# 1. Run Phase 7 Integration Test Suite
python -m pytest tests/test_database_phase7_integration.py -v

# 2. Run Full Database Test Suite (Phases 2 - 7)
python -m pytest tests/test_database_phase2.py tests/test_database_phase3.py tests/test_database_phase4_concurrency.py tests/test_database_phase5_post_migration.py tests/test_database_phase6_data_validation.py tests/test_database_phase7_integration.py -v

# 3. Run Telephony and Rate Restriction Suites
python -m pytest tests/test_call_restriction_suite.py tests/test_voicelink_telephony_suite.py -q

# 4. Run Multilingual Domain Regression Suite
python -m pytest tests/test_domain_knowledge_multilingual.py -q
```

---

## 7. Conclusion

Phase 7 application integration is complete and fully verified. The CityLinc Calling Agent is now completely powered by Supabase PostgreSQL 17.11 for catalog data, call session lifecycles, and atomic concurrency-safe rate limiting. All protected behavioral boundaries, speech models, and API contracts remain strictly preserved.

