# CityLinc Calling Agent — Entity Relationship Diagram (ERD)

**Project:** CityLinc Multilingual Calling Agent (`D:\Calling Agent New`)  
**Database System:** PostgreSQL 15+ / SQLite 3 (SQLAlchemy 2.x Async ORM)  
**Document Type:** Database Design & Entity-Relationship Specification  
**Status:** Production Verified Architecture  

---

## 1. Executive Summary

This document specifies the complete **Entity Relationship Diagram (ERD)** for the CityLinc Multilingual Calling Agent platform. The data architecture is structured into three primary sub-domains:

1. **Telephony & Call Analytics Domain:** Durable call sessions, turns, lifecycle events, NLU intent classification logs, concurrency-safe rate-limiting counters, and system errors. Caller privacy is strictly preserved via SHA-256 phone hashing and number masking (+91 98*** **321).
2. **Transit Network Domain:** Physical bus stations, transit routes, sequenced route stops, timetable schedules, and multilingual location aliases.
3. **Fare & Ticketing Domain:** Official 32-stage distance-based fare tariff slabs and verified municipal bus pass products (Student, Open-Ended, Fixed-Route).

---

## 2. Visual ER Diagram (Mermaid)

```mermaid
erDiagram
    %% =========================================================================
    %% DOMAIN 1: TELEPHONY & CALL ANALYTICS DOMAIN
    %% =========================================================================

    DAILY_CALL_COUNTERS {
        string caller_hash PK "SHA-256 hash of normalized phone number"
        string ist_date PK "Date in IST (YYYY-MM-DD)"
        int connected_count "Count 0 to 3 (CHECK constraint)"
        datetime updated_at "Timestamp of last modification"
    }

    CALL_SESSIONS {
        string session_id PK "Unique session identifier"
        string channel "telephony | browser | voicelink"
        string provider_call_id UK "Exotel Call SID / Provider ID"
        string caller_hash "Hashed phone (NULL for browser)"
        string caller_masked "Masked phone (+91 98*** **321)"
        string ist_date "IST date (YYYY-MM-DD)"
        string status "initiated | connected | completed | failed | rejected_limit"
        string current_language "mr-IN | hi-IN | en-IN"
        boolean has_explicit_language_preference "True if user explicitly selected language"
        datetime connected_at "Call answer timestamp"
        datetime disconnected_at "Call hangup timestamp"
        datetime deadline_at "180s hard timeout cutoff"
        float duration_seconds "Total connected call duration"
        string termination_reason "Normal hangup, timeout, limit, or error"
        string idempotency_key UK "Deduplication key for webhooks"
        datetime created_at "Record creation time"
        datetime updated_at "Record update time"
    }

    CALL_TURNS {
        int turn_id PK "Auto-incrementing surrogate primary key"
        string session_id FK "References call_sessions(session_id)"
        int turn_number "Sequential turn counter (1, 2, 3...)"
        text user_text "Transcribed user utterance from STT"
        int user_audio_duration_ms "Duration of caller voice chunk"
        text assistant_text "Synthesized assistant response text"
        string intent "Classified canonical intent"
        string language "Language code of the turn"
        int latency_ms "Total response generation latency"
        boolean is_interrupted "True if barge-in interrupted this turn"
        datetime created_at "Turn timestamp"
    }

    CALL_EVENTS {
        int event_id PK "Auto-incrementing primary key"
        string session_id FK "References call_sessions(session_id)"
        string event_type "barge_in | stt_final | timeout_warning | stop"
        json event_payload "Structured event metadata & diagnostics"
        datetime created_at "Timestamp of event"
    }

    INTENT_LOGS {
        int log_id PK "Auto-incrementing primary key"
        string session_id FK "References call_sessions(session_id)"
        int turn_number "Turn number within the session"
        text raw_utterance "Verbatim text processed by NLU"
        string detected_intent "Canonical intent code"
        float confidence "Classification confidence score"
        json extracted_entities "Extracted entities (origin, destination, etc.)"
        string language "Language detected"
        datetime created_at "Log timestamp"
    }

    SYSTEM_ERRORS {
        int error_id PK "Auto-incrementing primary key"
        string session_id FK "Nullable reference to call_sessions"
        string component "stt | tts | route_engine | websocket | telephony"
        string error_type "Exception or failure classification"
        text error_message "Diagnostic error message"
        text stack_trace "Full Python stack trace"
        datetime created_at "Error occurrence timestamp"
    }

    %% =========================================================================
    %% DOMAIN 2: TRANSIT NETWORK DOMAIN
    %% =========================================================================

    STATIONS {
        int station_id PK "Unique physical station ID"
        string station_name "Raw station name"
        int display_station_id "Cluster / logical station ID"
        string display_name "Standardized station name"
        float center_lat "Central latitude coordinate"
        float center_lon "Central longitude coordinate"
        float station_lat1 "Bounding latitude 1"
        float station_long1 "Bounding longitude 1"
        float station_lat2 "Bounding latitude 2"
        float station_long2 "Bounding longitude 2"
        datetime created_at "Ingestion timestamp"
    }

    ROUTES {
        int route_id PK "Unique route ID"
        int route_no "Numeric route number"
        string rno "Alphanumeric route label (e.g. 101, 212A)"
        string route_name "Standard route descriptor"
        string route_name_wb "Westbound / alternative descriptor"
        string display_full_route_name "Full official route title"
        int from_station_id FK "Origin terminal station"
        int to_station_id FK "Destination terminal station"
        string route_type "Up | Down | Circular"
        int stop_count "Total stations on this route"
        datetime created_at "Ingestion timestamp"
    }

    ROUTE_STOPS {
        int route_part_id PK "Unique stop instance ID"
        int route_id FK "References routes(route_id)"
        int station_id FK "References stations(station_id)"
        int sequence_no "Hop order on route (1, 2, 3...)"
        float cumulative_distance_km "Cumulative distance from origin"
        datetime created_at "Ingestion timestamp"
    }

    TIMETABLE_TRIPS {
        int trip_id PK "Unique scheduled trip ID"
        int route_id FK "References routes(route_id)"
        string rno "Route number identifier"
        string trip_status "Operational trip status code"
        string start_trip_station "Origin station name"
        string end_trip_station "Destination station name"
        string first_stop_name "First operational stop"
        string vehicle_no "Scheduled vehicle number"
        string eta "Departure time from origin (HH:MM)"
        string arrival_at_destination "Scheduled arrival (HH:MM)"
        float station_fare "Tariff base fare"
        datetime created_at "Ingestion timestamp"
    }

    STOP_ALIASES {
        int alias_id PK "Auto-incrementing surrogate PK"
        int station_id FK "References stations(station_id)"
        string alias "Phonetic / vernacular stop name"
        string language "mr | hi | en"
        boolean is_canonical "True if official primary spelling"
        datetime created_at "Creation timestamp"
    }

    PLACES {
        string place_id PK "Unique place slug (e.g. cbs, civil_hospital)"
        string canonical_name UK "Standard canonical title"
        string display_name_en "English title"
        string display_name_mr "Marathi title"
        string display_name_hi "Hindi title"
        string category "terminal | locality | hospital | landmark"
        int primary_station_id FK "Closest primary boarding station"
        float latitude "GPS latitude"
        float longitude "GPS longitude"
        datetime created_at "Creation timestamp"
    }

    PLACE_ALIASES {
        int alias_id PK "Auto-incrementing primary key"
        string place_id FK "References places(place_id)"
        string alias "Vernacular alias / colloquial phrasing"
        string language "mr | hi | en"
        datetime created_at "Creation timestamp"
    }

    %% =========================================================================
    %% DOMAIN 3: FARE & TICKETING DOMAIN
    %% =========================================================================

    FARE_RULES {
        int rule_id PK "Auto-incrementing primary key"
        string tariff_version "Tariff version date (e.g. 2023-01-01)"
        int stage_number "Tariff stage number (1 to 32)"
        float max_distance_km "Distance threshold (km)"
        int adult_fare_inr "Standard adult ticket price (₹)"
        int child_fare_inr "Discounted child ticket price (₹)"
        boolean is_active "True if currently enforced"
        datetime effective_from "Enforcement start date"
        datetime created_at "Creation timestamp"
    }

    BUS_PASS_PRODUCTS {
        int product_id PK "Auto-incrementing primary key"
        string pass_type "open_ended_pass | student_pass | fixed_route_pass"
        string name "Official product name"
        text description "Benefits and coverage details"
        string city "Applicable city (Nashik)"
        int duration_days "Validity period (1, 7, 30, 90, 180)"
        float amount_inr "Fare in INR (₹)"
        string concession_rule "Discount policy formula"
        boolean is_active "True if product can be issued"
        datetime created_at "Creation timestamp"
    }

    %% =========================================================================
    %% RELATIONSHIP MAPPINGS (CARDINALITY)
    %% =========================================================================

    CALL_SESSIONS ||--o{ CALL_TURNS : "has 0..N"
    CALL_SESSIONS ||--o{ CALL_EVENTS : "logs 0..N"
    CALL_SESSIONS ||--o{ INTENT_LOGS : "records 0..N"
    CALL_SESSIONS ||--o{ SYSTEM_ERRORS : "captures 0..N"

    STATIONS ||--o{ ROUTES : "origin for 0..N"
    STATIONS ||--o{ ROUTES : "destination for 0..N"
    STATIONS ||--o{ ROUTE_STOPS : "serves 1..N"
    STATIONS ||--o{ STOP_ALIASES : "known as 0..N"
    STATIONS ||--o{ PLACES : "nearest transit node for 0..N"

    ROUTES ||--|{ ROUTE_STOPS : "consists of 1..N"
    ROUTES ||--o{ TIMETABLE_TRIPS : "scheduled as 0..N"

    PLACES ||--o{ PLACE_ALIASES : "vernacular terms 0..N"
```

---

## 3. Entity Details & Schema Dictionary

### 3.1 Domain 1: Telephony & Call Analytics

#### `daily_call_counters`
- **Purpose:** Enforces the strict business rule: **Maximum 3 connected calls per caller per IST day**.
- **Composite Primary Key:** `(caller_hash, ist_date)`.
- **Constraint:** `CHECK (connected_count >= 0 AND connected_count <= 3)`. Concurrency-safe atomic UPSERT (`ON CONFLICT DO UPDATE`) prevents race conditions during simultaneous calls.

#### `call_sessions`
- **Purpose:** Master call session table for Telephony (`channel='telephony'`) and Web Browser (`channel='browser'`) callers.
- **Privacy Architecture:** Telephony callers have raw phone numbers normalized to E.164, then SHA-256 hashed into `caller_hash` and masked into `caller_masked` (+91 98*** **321). Raw phone numbers are **never** stored. Browser sessions have `caller_hash = NULL`.
- **Relationships:** One-to-Many with `call_turns`, `call_events`, `intent_logs`, and `system_errors`.

#### `call_turns`
- **Purpose:** Stores each conversational exchange between caller and the voice agent.
- **Key Columns:** `turn_number`, `user_text` (STT output), `assistant_text` (TTS input), `intent` (NLU classification), `language`, `latency_ms`, and `is_interrupted` (barge-in tracking).
- **Composite Unique Key:** `(session_id, turn_number)`.

#### `call_events`
- **Purpose:** Real-time event auditing (barge-in interrupts, STT start/final, 180s timeout warnings, stream stop).
- **Structure:** `event_payload` contains JSON metadata (RMS energy, timing diagnostics).

#### `intent_logs`
- **Purpose:** NLU intent classification audit trail.
- **Key Columns:** `raw_utterance`, `detected_intent` (1 of 16 canonical intents), `confidence`, `extracted_entities` (origin/destination stations, landmarks, pass types).

#### `system_errors`
- **Purpose:** Component-level observability and failure tracing.
- **Components:** `stt`, `tts`, `route_engine`, `websocket`, `telephony`.

---

### 3.2 Domain 2: Transit Network

#### `stations`
- **Purpose:** Physical transit bus stops in the CityLinc Nashik network (1,187 unique physical stops).
- **Key Columns:** `station_id` (PK), `display_station_id` (station cluster / hub identifier), `display_name`, GPS coordinates (`center_lat`, `center_lon`), and bounding coordinates.

#### `routes`
- **Purpose:** Commercial bus lines (120 unique route numbers, 315 directional route variations).
- **Key Columns:** `route_id` (PK), `rno` (e.g., "101", "212A"), `from_station_id` (FK to `stations`), `to_station_id` (FK to `stations`), `route_type` (Up, Down, Circular), `stop_count`.

#### `route_stops`
- **Purpose:** Sequenced stop-to-route association representing the physical transit graph.
- **Key Columns:** `route_part_id` (PK), `route_id` (FK), `station_id` (FK), `sequence_no` (hop order: 1, 2, 3...), and `cumulative_distance_km` from origin.
- **Composite Unique Key:** `(route_id, sequence_no)`.

#### `timetable_trips`
- **Purpose:** Scheduled transit trips (3,547 operational trips).
- **Key Columns:** `trip_id` (PK), `route_id` (FK), `eta` (departure time HH:MM), `arrival_at_destination` (HH:MM), `vehicle_no`, `start_trip_station`, `end_trip_station`.

#### `stop_aliases` & `places` & `place_aliases`
- **Purpose:** Semantic search, fuzzy matching, and phonetic resolution for spoken Marathi, Hindi, and English stop names and landmarks (e.g. CBS, Shalimar, Nimani, Civil Hospital, Gangapur Road).

---

### 3.3 Domain 3: Fare & Ticketing

#### `fare_rules`
- **Purpose:** Official 32-stage distance-based tariff slabs (effective 1st January 2023).
- **Key Columns:** `stage_number` (1 to 32), `max_distance_km`, `adult_fare_inr` (₹10 minimum up to 2 km), `child_fare_inr`.

#### `bus_pass_products`
- **Purpose:** Municipal bus pass catalogue (Open-Ended Pass, Student Pass, Fixed-Route Pass).
- **Key Columns:** `pass_type`, `duration_days` (1 day = ₹110, 30 days = ₹2,100), `amount_inr`, `concession_rule`.

---

## 4. Cardinality and Foreign Key Integrity Table

| Parent Entity | Child Entity | Relationship | Foreign Key Column | On Delete Action |
|---|---|---|---|---|
| `call_sessions` | `call_turns` | 1 to 0..N | `call_turns.session_id` | `CASCADE` |
| `call_sessions` | `call_events` | 1 to 0..N | `call_events.session_id` | `CASCADE` |
| `call_sessions` | `intent_logs` | 1 to 0..N | `intent_logs.session_id` | `CASCADE` |
| `call_sessions` | `system_errors` | 1 to 0..N | `system_errors.session_id` | `SET NULL` |
| `stations` | `routes` (from) | 1 to 0..N | `routes.from_station_id` | `SET NULL` |
| `stations` | `routes` (to) | 1 to 0..N | `routes.to_station_id` | `SET NULL` |
| `stations` | `route_stops` | 1 to 1..N | `route_stops.station_id` | `CASCADE` |
| `stations` | `stop_aliases` | 1 to 0..N | `stop_aliases.station_id` | `CASCADE` |
| `stations` | `places` | 1 to 0..N | `places.primary_station_id` | `SET NULL` |
| `routes` | `route_stops` | 1 to 1..N | `route_stops.route_id` | `CASCADE` |
| `routes` | `timetable_trips` | 1 to 0..N | `timetable_trips.route_id` | `CASCADE` |
| `places` | `place_aliases` | 1 to 0..N | `place_aliases.place_id` | `CASCADE` |

