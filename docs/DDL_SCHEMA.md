# CityLinc Calling Agent — Physical DDL Schema Specification

**Project:** CityLinc Multilingual Calling Agent (`D:\Calling Agent New`)  
**Target Database:** PostgreSQL 15+ / Supabase (compatible with SQLite3)  
**ORM Framework:** SQLAlchemy 2.x (Asyncpg)  
**Executable Script:** [`docs/DDL_SCHEMA.sql`](file:///d:/Calling%20Agent%20New/docs/DDL_SCHEMA.sql)  
**Document Type:** Database Physical Schema Specification  
**Status:** Production Verified Architecture  

---

## 1. Executive Summary

This document specifies the complete physical **Data Definition Language (DDL)** schema for the CityLinc Multilingual Calling Agent platform.

The database model is organized into three decoupled domains:
1. **Telephony & Call Analytics Domain:** `daily_call_counters`, `call_sessions`, `call_turns`, `call_events`, `intent_logs`, `system_errors`.
2. **Transit Network Domain:** `stations`, `routes`, `route_stops`, `timetable_trips`, `stop_aliases`, `places`, `place_aliases`.
3. **Fare & Ticketing Domain:** `fare_rules`, `bus_pass_products`.

---

## 2. Table-by-Table Technical Reference

### 2.1 `daily_call_counters`
Enforces the mandatory telephony rate limit of **maximum 3 connected calls per caller per IST day**.
- **Primary Key:** `(caller_hash, ist_date)`
- **Check Constraint:** `chk_connected_count_max_limit`: `connected_count >= 0 AND connected_count <= 3`
- **Concurrency Safety:** Supports atomic PostgreSQL UPSERT:
  ```sql
  INSERT INTO daily_call_counters (caller_hash, ist_date, connected_count, updated_at)
  VALUES (:caller_hash, :ist_date, 1, CURRENT_TIMESTAMP)
  ON CONFLICT (caller_hash, ist_date)
  DO UPDATE SET connected_count = daily_call_counters.connected_count + 1, updated_at = CURRENT_TIMESTAMP
  RETURNING connected_count;
  ```

---

### 2.2 `call_sessions`
Master lifecycle record for every incoming call or browser session.
- **Primary Key:** `session_id` (`VARCHAR(128)`)
- **Unique Keys:** `provider_call_id` (`VARCHAR(128)`), `idempotency_key` (`VARCHAR(128)`)
- **Key Columns:**
  - `channel`: `'telephony'`, `'browser'`, `'voicelink'`
  - `caller_hash`: SHA-256 hash of normalized phone number (`NULL` for browser sessions)
  - `caller_masked`: E.164 masked string (e.g. `+91 98*** **321`)
  - `status`: `'initiated'`, `'connected'`, `'completed'`, `'failed'`, `'rejected_limit'`
  - `current_language`: Active conversation language (`'mr-IN'`, `'hi-IN'`, `'en-IN'`)
  - `deadline_at`: Hard 180-second timeout ceiling
  - `duration_seconds`: Total connected call time in seconds
- **Indices:** `idx_call_sessions_lookup` on `(caller_hash, ist_date, status)`

---

### 2.3 `call_turns`
Durable turn-by-turn dialogue log.
- **Primary Key:** `turn_id` (`SERIAL`)
- **Foreign Key:** `session_id` REFERENCES `call_sessions(session_id) ON DELETE CASCADE`
- **Unique Constraint:** `(session_id, turn_number)`
- **Key Columns:** `turn_number`, `user_text` (STT output), `user_audio_duration_ms`, `assistant_text` (TTS speech text), `intent`, `language`, `latency_ms`, `is_interrupted` (barge-in boolean flag).

---

### 2.4 `call_events`
Asynchronous operational event log.
- **Primary Key:** `event_id` (`SERIAL`)
- **Foreign Key:** `session_id` REFERENCES `call_sessions(session_id) ON DELETE CASCADE`
- **Event Types:** `'barge_in'`, `'stt_final'`, `'timeout_warning'`, `'stream_start'`, `'stop'`
- **Payload:** `JSONB` containing diagnostic metrics (RMS, ZCR, timestamps).

---

### 2.5 `intent_logs`
NLU and Intent classification audit log.
- **Primary Key:** `log_id` (`SERIAL`)
- **Foreign Key:** `session_id` REFERENCES `call_sessions(session_id) ON DELETE CASCADE`
- **Key Columns:** `turn_number`, `raw_utterance`, `detected_intent`, `confidence`, `extracted_entities` (`JSONB`), `language`.

---

### 2.6 `system_errors`
Component-level error and exception tracking.
- **Primary Key:** `error_id` (`SERIAL`)
- **Foreign Key:** `session_id` REFERENCES `call_sessions(session_id) ON DELETE SET NULL`
- **Key Columns:** `component` (`'stt'`, `'tts'`, `'route_engine'`, `'websocket'`, `'telephony'`), `error_type`, `error_message`, `stack_trace`.

---

### 2.7 `stations`
Physical transit stops in Nashik.
- **Primary Key:** `station_id` (`INTEGER`)
- **Key Columns:** `station_name`, `display_station_id` (cluster ID), `display_name`, `center_lat`, `center_lon`, `station_lat1`, `station_long1`, `station_lat2`, `station_long2`.

---

### 2.8 `routes`
Commercial bus lines and directional corridors.
- **Primary Key:** `route_id` (`INTEGER`)
- **Foreign Keys:**
  - `from_station_id` REFERENCES `stations(station_id) ON DELETE SET NULL`
  - `to_station_id` REFERENCES `stations(station_id) ON DELETE SET NULL`
- **Key Columns:** `rno` (e.g. `'101'`), `route_name`, `display_full_route_name`, `route_type` (`'Up'`, `'Down'`, `'Circular'`), `stop_count`.

---

### 2.9 `route_stops`
Sequenced stop graph linking routes to physical stations.
- **Primary Key:** `route_part_id` (`INTEGER`)
- **Foreign Keys:**
  - `route_id` REFERENCES `routes(route_id) ON DELETE CASCADE`
  - `station_id` REFERENCES `stations(station_id) ON DELETE CASCADE`
- **Unique Constraint:** `(route_id, sequence_no)`
- **Key Columns:** `sequence_no` (1-based hop index), `cumulative_distance_km` (distance from route origin).

---

### 2.10 `timetable_trips`
Scheduled bus departures.
- **Primary Key:** `trip_id` (`INTEGER`)
- **Foreign Key:** `route_id` REFERENCES `routes(route_id) ON DELETE CASCADE`
- **Key Columns:** `rno`, `eta` (`HH:MM` departure), `arrival_at_destination` (`HH:MM`), `vehicle_no`, `start_trip_station`, `end_trip_station`.

---

### 2.11 `stop_aliases`
Multilingual phonetic and vernacular station aliases.
- **Primary Key:** `alias_id` (`SERIAL`)
- **Foreign Key:** `station_id` REFERENCES `stations(station_id) ON DELETE CASCADE`
- **Unique Constraint:** `(station_id, alias, language)`
- **Key Columns:** `alias` (e.g., `'नाशिक रोड'`, `'CBS'`, `'पंचवटी'`), `language` (`'mr'`, `'hi'`, `'en'`), `is_canonical`.

---

### 2.12 `places` & `place_aliases`
Major localities, hospitals, and landmarks.
- **Primary Key:** `place_id` (`VARCHAR(100)`)
- **Foreign Key:** `primary_station_id` REFERENCES `stations(station_id) ON DELETE SET NULL`
- **Key Columns:** `canonical_name`, `display_name_en`, `display_name_mr`, `display_name_hi`, `category` (`'terminal'`, `'locality'`, `'hospital'`, `'landmark'`), `latitude`, `longitude`.

---

### 2.13 `fare_rules`
Official 32-stage distance tariff matrix.
- **Primary Key:** `rule_id` (`SERIAL`)
- **Unique Constraint:** `(tariff_version, stage_number)`
- **Key Columns:** `stage_number` (1 to 32), `max_distance_km`, `adult_fare_inr` (₹10 minimum), `child_fare_inr` (₹5 minimum), `is_active`.

---

### 2.14 `bus_pass_products`
Municipal bus pass options and pricing.
- **Primary Key:** `product_id` (`SERIAL`)
- **Unique Constraint:** `(pass_type, duration_days)`
- **Key Columns:** `pass_type` (`'open_ended_pass'`, `'student_pass'`, `'fixed_route_pass'`), `name`, `duration_days` (1, 7, 30, 90, 180), `amount_inr` (₹110/day, ₹2,100/month), `concession_rule`.

---

## 3. SQL DDL File Execution

The complete physical DDL is maintained in [`docs/DDL_SCHEMA.sql`](file:///d:/Calling%20Agent%20New/docs/DDL_SCHEMA.sql). To apply to PostgreSQL:

```bash
psql -h <host> -U <user> -d <database> -f docs/DDL_SCHEMA.sql
```

