# Phase 5: Initial Supabase Database Migration Report

**System**: CityLinc Multilingual Voice Agent  
**Environment**: Supabase PostgreSQL 17.11 (AWS ap-south-1) / SQLAlchemy 2.0.51 / Asyncpg 0.32.0 / Alembic 1.19.1  
**Project Endpoint**: `aws-0-ap-south-1.pooler.supabase.com:5432/postgres` (Project Ref: `marzswizblozsmgsbshq`)  
**Applied Migration Revision**: `b95a4490814f` (`create_initial_schema`)  
**Execution Status**: **SUCCESSFULLY APPLIED & FULLY VERIFIED**

---

## 1. Migration Execution Summary

Prior to execution, pre-flight checks confirmed:
- Database: `postgres`, Schema: `public`, Server: `PostgreSQL 17.11`
- Pre-migration revision: `None`
- Pre-migration application tables: **0**

Execution command:
```bash
alembic upgrade head
```
Execution log:
```
INFO  [alembic.runtime.migration] Context impl PostgresqlImpl.
INFO  [alembic.runtime.migration] Will assume transactional DDL.
INFO  [alembic.runtime.migration] Running upgrade  -> b95a4490814f, create_initial_schema
```

Verification command:
```bash
alembic current
```
Output:
```
INFO  [alembic.runtime.migration] Context impl PostgresqlImpl.
INFO  [alembic.runtime.migration] Will assume transactional DDL.
b95a4490814f (head)
```

Current revision recorded in `alembic_version`: **`b95a4490814f`**

---

## 2. 15-Table Verification in Supabase

Inspection of `information_schema.tables` in `public` schema verified exactly **15 application tables** (+ 1 Alembic tracking table):

| # | Table Name | Status in Supabase | Row Count (Unseeded) | Primary Key |
| :---: | :--- | :---: | :---: | :--- |
| 1 | `stations` | ACTIVE | 0 | `station_id` (Integer) |
| 2 | `routes` | ACTIVE | 0 | `route_id` (Integer) |
| 3 | `route_stops` | ACTIVE | 0 | `route_part_id` (Integer) |
| 4 | `timetable_trips` | ACTIVE | 0 | `trip_id` (Integer) |
| 5 | `stop_aliases` | ACTIVE | 0 | `alias_id` (Integer, Serial) |
| 6 | `places` | ACTIVE | 0 | `place_id` (String 100) |
| 7 | `place_aliases` | ACTIVE | 0 | `alias_id` (Integer, Serial) |
| 8 | `fare_rules` | ACTIVE | 0 | `rule_id` (Integer, Serial) |
| 9 | `bus_pass_products` | ACTIVE | 0 | `product_id` (Integer, Serial) |
| 10 | `daily_call_counters` | ACTIVE | 0 | `caller_hash`, `ist_date` (Composite) |
| 11 | `call_sessions` | ACTIVE | 0 | `session_id` (String 128) |
| 12 | `call_turns` | ACTIVE | 0 | `turn_id` (Integer, Serial) |
| 13 | `call_events` | ACTIVE | 0 | `event_id` (Integer, Serial) |
| 14 | `intent_logs` | ACTIVE | 0 | `log_id` (Integer, Serial) |
| 15 | `system_errors` | ACTIVE | 0 | `error_id` (Integer, Serial) |
| — | `alembic_version` | SYSTEM | 1 | `version_num = 'b95a4490814f'` |

All tables are currently in an unseeded state (0 records) ready for Phase 6 idempotent data seeding.

---

## 3. Constraint & Relationship Verification

Live introspection of `pg_constraint` and `information_schema.table_constraints` verified:

### A. CheckConstraint (Daily Call Limit)
- **Constraint Name**: `chk_connected_count_max_limit`
- **Table**: `daily_call_counters`
- **Definition**: `CHECK (((connected_count >= 0) AND (connected_count <= 3)))`
- **Status**: **VERIFIED ACTIVE** on Supabase engine.

### B. Unique Constraints
- `place_aliases`: `uq_place_aliases_place_alias_lang` on `(place_id, alias, language)`
- `stop_aliases`: `uq_stop_aliases_station_alias_lang` on `(station_id, alias, language)`
- `route_stops`: `uq_route_stops_route_sequence` on `(route_id, sequence_no)`
- `call_turns`: `uq_call_turns_session_turn` on `(session_id, turn_number)`
- `fare_rules`: `uq_fare_rules_version_stage` on `(tariff_version, stage_number)`
- `bus_pass_products`: `uq_bus_pass_type_duration` on `(pass_type, duration_days)`
- `call_sessions`: `call_sessions_idempotency_key_key` on `(idempotency_key)`

### C. Foreign Keys & ON DELETE Actions (12 Active)
- `route_stops.route_id` -> `routes.route_id` (`CASCADE`)
- `route_stops.station_id` -> `stations.station_id` (`CASCADE`)
- `timetable_trips.route_id` -> `routes.route_id` (`CASCADE`)
- `stop_aliases.station_id` -> `stations.station_id` (`CASCADE`)
- `place_aliases.place_id` -> `places.place_id` (`CASCADE`)
- `call_turns.session_id` -> `call_sessions.session_id` (`CASCADE`)
- `call_events.session_id` -> `call_sessions.session_id` (`CASCADE`)
- `intent_logs.session_id` -> `call_sessions.session_id` (`CASCADE`)
- `places.primary_station_id` -> `stations.station_id` (`SET NULL`)
- `routes.from_station_id` -> `stations.station_id` (`SET NULL`)
- `routes.to_station_id` -> `stations.station_id` (`SET NULL`)
- `system_errors.session_id` -> `call_sessions.session_id` (`SET NULL`)

### D. Indexes
- **Total Indexes**: **66 indexes** created across all 15 tables in `public` schema.

---

## 4. Test Results

Executed full pytest database test suite covering all four engineering phases:
```bash
venv\Scripts\python.exe -m pytest tests/test_database_phase2.py tests/test_database_phase3.py tests/test_database_phase4_concurrency.py tests/test_database_phase5_post_migration.py -v
```
**Results Breakdown**:
- `tests/test_database_phase2.py`: 8 passed (dependencies, URLs, engine, clean state)
- `tests/test_database_phase3.py`: 7 passed (ORM models, PKs, FKs, UQs, timezone timestamps)
- `tests/test_database_phase4_concurrency.py`: 10 passed (concurrency, atomic UPSERT, boundary resets, check constraint)
- `tests/test_database_phase5_post_migration.py`: 6 passed (live Supabase connectivity, 15 tables, head revision, constraints, unseeded counts)

**Total**: **31 passed in 10.49s (100% pass rate)**

---

## 5. Canonical Datasets Integrity Confirmation

All 6 canonical transit datasets in `data/raw/` remain untouched with verified matching SHA-256 hashes:
1. `data/raw/routes/all_routes_stops.csv`: **VERIFIED UNCHANGED**
2. `data/raw/routes/all_routes_stops.json`: **VERIFIED UNCHANGED**
3. `data/raw/routes/all_route_timetables.csv`: **VERIFIED UNCHANGED**
4. `data/raw/timetables/bus_stop.json`: **VERIFIED UNCHANGED**
5. `data/raw/fare/fare_matrix.pdf`: **VERIFIED UNCHANGED**
6. `data/raw/fare/bus_passes.json`: **VERIFIED UNCHANGED**

---

## 6. Next Steps

With Phase 5 successfully applied and verified, the Supabase schema is ready for:
- **Phase 6**: Idempotent Data Ingestion (importing routes, stations, route stops, timetables, places, aliases, fares, and bus passes from canonical datasets).
