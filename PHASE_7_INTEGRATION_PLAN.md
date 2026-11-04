# CityLinc Calling Agent — Phase 7: Supabase Application Integration Plan

**Date:** November 3, 2026  
**Target Environment:** Supabase Cloud PostgreSQL 17.11 (`aws-0-ap-south-1.pooler.supabase.com:5432`)  
**Project Reference:** `marzswizblozsmgsbshq`  
**Alembic Revision:** `b95a4490814f` (Head)  

---

## 1. Architectural Inspection & Current State

1. **Database Schema & Datasets (Phase 5 & 6)**:
   - 15 application tables exist in Supabase `public` schema.
   - Populated with 17,999 canonical records: `stations` (1,187), `routes` (315), `route_stops` (12,909), `timetable_trips` (3,547), `fare_rules` (32), `bus_pass_products` (9).
   - Operational tables (`daily_call_counters`, `call_sessions`, `call_turns`, `call_events`, `intent_logs`, `system_errors`) are clean and ready for runtime sessions.

2. **SQLite Dependencies Identified**:
   - `backend/app/database/call_storage.py`: SQLite engine (`CallStorageEngine`) managing local `data/call_records.db`.
   - `backend/app/services/call_restriction_service.py`: Imports and instantiates `CallStorageEngine` by default.
   - `backend/app/api/websocket_routes.py`: Uses synthetic phone numbers (`+9199990...`) for browser sessions, consuming telephony quotas.

3. **Existing Async PostgreSQL Infrastructure (Phase 2 & 4)**:
   - `backend/app/database/session.py`: AsyncEngine & AsyncSession with `pool_pre_ping=True` and asyncpg pooler compatibility (`statement_cache_size=0`).
   - `backend/app/database/call_storage_postgres.py`: `PostgresCallStorageEngine` with atomic UPSERT reservation on `daily_call_counters`, CallSession lifecycle, and browser session quota isolation.

---

## 2. Integration Architecture & Deliverables

```mermaid
flowchart TD
    subgraph FastAPI Application
        Main[main.py Lifespan]
        WSRoutes[websocket_routes.py]
        TelRoutes[telephony_routes.py / voicelink_routes.py]
        TransitRoutes[transit_routes.py / rest_routes.py]
    end

    subgraph Repositories & Services Layer
        KnowledgeService[citylinc_knowledge.py]
        CallRestriction[call_restriction_service.py]
        TransitRepo[repositories/transit_repository.py]
        FareRepo[repositories/fare_repository.py]
        CallRepo[repositories/call_repository.py]
    end

    subgraph Database Layer
        PostgresStorage[database/call_storage_postgres.py]
        DBSession[database/session.py AsyncEngine]
        Supabase[(Supabase PostgreSQL 17.11)]
    end

    Main -->|Startup Data Priming| KnowledgeService
    KnowledgeService --> TransitRepo
    KnowledgeService --> FareRepo
    TransitRepo --> DBSession
    FareRepo --> DBSession

    WSRoutes -->|Browser: No synthetic quota| CallRestriction
    TelRoutes -->|Telephony: Atomic 3/day| CallRestriction
    CallRestriction --> CallRepo
    CallRepo --> PostgresStorage
    PostgresStorage --> DBSession
    DBSession --> Supabase
```

### Component Integration Details

1. **Database Session & Connection Pooling (`backend/app/database/session.py`)**:
   - Configure pool parameters: `pool_size=10`, `max_overflow=20`, `pool_timeout=30.0`, `pool_recycle=1800`.
   - Add async retry and error-recovery context manager `get_db_session()` handling transient disconnects.

2. **PostgreSQL Repositories (`backend/app/repositories/`)**:
   - [`transit_repository.py`](file:///d:/Calling%20Agent%20New/backend/app/repositories/transit_repository.py):
     - `get_stations()`, `get_station_by_id()`, `search_stations()`.
     - `get_routes()`, `get_route_by_id()`, `get_routes_by_number()`.
     - `get_route_stops()`, `get_timetable_trips()`.
     - `load_transit_catalog()`: Loads full network into memory cache matching existing JSON contracts.
   - [`fare_repository.py`](file:///d:/Calling%20Agent%20New/backend/app/repositories/fare_repository.py):
     - `get_fare_rules()`: 32 official distance slabs.
     - `get_bus_pass_products()`: 9 bus pass products across 3 categories.
     - `get_bus_passes_dict()`: Structured pass mapping.
     - `compute_stage_fare()`: Distance-based calculation from PostgreSQL.
   - [`call_repository.py`](file:///d:/Calling%20Agent%20New/backend/app/repositories/call_repository.py):
     - Facade over `PostgresCallStorageEngine`.
     - Manages `CallSession`, `DailyCallCounter`, `CallTurn`, `CallEvent`, `IntentLog`, `SystemError`.

3. **Call Restriction Service (`backend/app/services/call_restriction_service.py`)**:
   - Set `postgres_call_storage` as default engine while maintaining compatibility with custom test storages.
   - Provide async `check_daily_call_limit_async()` for non-blocking FastAPI execution.
   - Maintain synchronous fallback support for existing test suites.

4. **Telephony & Browser Channel Isolation**:
   - In `backend/app/api/websocket_routes.py`:
     - If client connects without `caller_id`/`phone`: set `channel="browser"`, `caller_phone=None`.
     - Never generate synthetic phone numbers (`+9199990...`).
     - Register as browser session: duration timer (180s) enforced, zero daily call slots consumed.
     - If client connects with verified phone: set `channel="telephony"`, atomic daily limit enforced.

5. **Application Startup & Shutdown (`backend/app/main.py`)**:
   - In `lifespan`:
     - Priming `knowledge_service.load_from_database()` from live Supabase (with fallback to local files for resilience).
     - Recover active call timeouts from `CallSession` table.
     - Graceful engine disposal on shutdown.

---

## 3. Protected Behaviors (Strict Invariance)

- **VAD & Barge-In**: Preserved at 450ms threshold.
- **Sarvam STT / TTS**: `saaras:v4` and `bulbul:v3` unchanged.
- **Call Duration**: 180s hard limit with 20s pre-warning preserved.
- **Daily Call Quota**: Strict max 3 connected calls per verified caller per IST day.
- **VoiceLink / Exotel Telephony**: Webhooks and PCM audio codecs unchanged.
- **NLU / Multilingual Intelligence**: Marathi, Hindi, English routing unchanged.

---

## 4. Verification Plan

1. Verify PostgreSQL connection pooling and session recovery.
2. Verify all repository read operations against Supabase (`stations`, `routes`, `stops`, `trips`, `fare_rules`, `bus_passes`).
3. Verify `knowledge_service` loads from database in < 1.0s.
4. Verify atomic daily limit enforcement (Calls 1, 2, 3 allowed, Call 4 rejected with Marathi message).
5. Verify browser sessions do not consume daily call quotas.
6. Verify 180-second call timeout and crash recovery.
7. Execute full database test suite (Phases 2 through 6) and telephony regression suite.
8. Verify raw dataset checksums (SHA-256) remain unchanged.

