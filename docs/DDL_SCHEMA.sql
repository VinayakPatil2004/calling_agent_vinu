-- =============================================================================
-- CITYLINC MULTILINGUAL CALLING AGENT — PRODUCTION DDL SCHEMA
-- =============================================================================
-- Database: PostgreSQL 15+ / Supabase (compatible with SQLite3 with minor syntax)
-- Character Set: UTF-8
-- Timezone: UTC (Timestamps with Time Zone)
-- Description: Complete Physical Data Definition Language (DDL) for CityLinc
-- =============================================================================

-- Ensure UUID and crypto extensions (PostgreSQL)
CREATE EXTENSION IF NOT EXISTS "uuid-ossp";
CREATE EXTENSION IF NOT EXISTS "pgcrypto";

-- =============================================================================
-- 1. TELEPHONY & CALL ANALYTICS DOMAIN
-- =============================================================================

-- -----------------------------------------------------------------------------
-- Table: daily_call_counters
-- Purpose: Concurrency-safe rate-limiting (Maximum 3 connected calls per IST day)
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS daily_call_counters (
    caller_hash VARCHAR(64) NOT NULL,              -- SHA-256 hash of normalized E.164 phone number
    ist_date VARCHAR(10) NOT NULL,                 -- Date in Asia/Kolkata (YYYY-MM-DD)
    connected_count INTEGER NOT NULL DEFAULT 0,    -- Number of answered/connected calls
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,

    CONSTRAINT pk_daily_call_counters PRIMARY KEY (caller_hash, ist_date),
    CONSTRAINT chk_connected_count_max_limit CHECK (connected_count >= 0 AND connected_count <= 3)
);

COMMENT ON TABLE daily_call_counters IS 'Atomic daily call counters enforcing 3 calls/day in IST';
COMMENT ON COLUMN daily_call_counters.caller_hash IS 'SHA-256 hash of normalized caller phone number; never stores raw phone numbers';

-- -----------------------------------------------------------------------------
-- Table: call_sessions
-- Purpose: Master durable session record for Telephony and Web Browser calls
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS call_sessions (
    session_id VARCHAR(128) NOT NULL,              -- Unique session ID
    channel VARCHAR(32) NOT NULL DEFAULT 'browser',-- 'browser', 'telephony', 'voicelink'
    provider_call_id VARCHAR(128),                 -- Exotel Call SID (NULL for browser)
    caller_hash VARCHAR(64),                       -- SHA-256 phone hash (NULL for browser)
    caller_masked VARCHAR(32),                     -- e.g. +91 98*** **321 (NULL for browser)
    ist_date VARCHAR(10) NOT NULL,                 -- YYYY-MM-DD in IST
    status VARCHAR(32) NOT NULL DEFAULT 'initiated',-- 'initiated', 'connected', 'completed', 'failed', 'rejected_limit'
    current_language VARCHAR(10) NOT NULL DEFAULT 'mr-IN', -- 'mr-IN', 'hi-IN', 'en-IN'
    has_explicit_language_preference BOOLEAN NOT NULL DEFAULT FALSE,
    connected_at TIMESTAMPTZ,                      -- Timestamp when audio stream answered
    disconnected_at TIMESTAMPTZ,                   -- Timestamp when call disconnected
    deadline_at TIMESTAMPTZ,                       -- 180-second hard duration cutoff
    duration_seconds FLOAT NOT NULL DEFAULT 0.0,   -- Total duration in seconds
    termination_reason VARCHAR(255),               -- e.g. 'caller_hangup', 'timeout_180s', 'daily_limit'
    idempotency_key VARCHAR(128),                  -- Webhook deduplication key
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,

    CONSTRAINT pk_call_sessions PRIMARY KEY (session_id),
    CONSTRAINT uq_call_sessions_provider_id UNIQUE (provider_call_id),
    CONSTRAINT uq_call_sessions_idempotency UNIQUE (idempotency_key)
);

CREATE INDEX IF NOT EXISTS idx_call_sessions_lookup ON call_sessions (caller_hash, ist_date, status);
CREATE INDEX IF NOT EXISTS idx_call_sessions_channel_date ON call_sessions (channel, ist_date);
CREATE INDEX IF NOT EXISTS idx_call_sessions_provider_call_id ON call_sessions (provider_call_id);
CREATE INDEX IF NOT EXISTS idx_call_sessions_status ON call_sessions (status);

-- -----------------------------------------------------------------------------
-- Table: call_turns
-- Purpose: Granular turn-by-turn dialogue exchanges
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS call_turns (
    turn_id SERIAL NOT NULL,                       -- Auto-incrementing surrogate PK
    session_id VARCHAR(128) NOT NULL,              -- References call_sessions
    turn_number INTEGER NOT NULL,                  -- 1-based sequential turn order
    user_text TEXT,                                -- Transcribed user utterance
    user_audio_duration_ms INTEGER,                -- Duration of caller audio chunk in ms
    assistant_text TEXT,                           -- Synthesized agent response text
    intent VARCHAR(64),                            -- Classified canonical intent
    language VARCHAR(10) NOT NULL DEFAULT 'mr-IN', -- Language of this turn
    latency_ms INTEGER,                            -- End-to-end turn latency in ms
    is_interrupted BOOLEAN NOT NULL DEFAULT FALSE, -- True if barge-in interrupted this turn
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,

    CONSTRAINT pk_call_turns PRIMARY KEY (turn_id),
    CONSTRAINT fk_call_turns_session FOREIGN KEY (session_id) 
        REFERENCES call_sessions (session_id) ON DELETE CASCADE,
    CONSTRAINT uq_call_turns_session_turn UNIQUE (session_id, turn_number)
);

CREATE INDEX IF NOT EXISTS idx_call_turns_session_number ON call_turns (session_id, turn_number);
CREATE INDEX IF NOT EXISTS idx_call_turns_intent ON call_turns (intent);

-- -----------------------------------------------------------------------------
-- Table: call_events
-- Purpose: Operational event logs (barge-in, timeouts, STT final, websocket)
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS call_events (
    event_id SERIAL NOT NULL,
    session_id VARCHAR(128) NOT NULL,
    event_type VARCHAR(64) NOT NULL,               -- 'barge_in', 'stt_final', 'timeout_warning', 'stop'
    event_payload JSONB,                           -- Diagnostic metrics and metadata
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,

    CONSTRAINT pk_call_events PRIMARY KEY (event_id),
    CONSTRAINT fk_call_events_session FOREIGN KEY (session_id) 
        REFERENCES call_sessions (session_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_call_events_session_type ON call_events (session_id, event_type);

-- -----------------------------------------------------------------------------
-- Table: intent_logs
-- Purpose: NLU audit log capturing raw utterances, intents, entities, confidence
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS intent_logs (
    log_id SERIAL NOT NULL,
    session_id VARCHAR(128) NOT NULL,
    turn_number INTEGER NOT NULL,
    raw_utterance TEXT NOT NULL,
    detected_intent VARCHAR(64) NOT NULL,
    confidence FLOAT,
    extracted_entities JSONB,                      -- JSON object with origin, destination, hospital, etc.
    language VARCHAR(10) NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,

    CONSTRAINT pk_intent_logs PRIMARY KEY (log_id),
    CONSTRAINT fk_intent_logs_session FOREIGN KEY (session_id) 
        REFERENCES call_sessions (session_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_intent_logs_intent_lang ON intent_logs (detected_intent, language);
CREATE INDEX IF NOT EXISTS idx_intent_logs_session_id ON intent_logs (session_id);

-- -----------------------------------------------------------------------------
-- Table: system_errors
-- Purpose: System and integration error telemetry
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS system_errors (
    error_id SERIAL NOT NULL,
    session_id VARCHAR(128),                       -- Nullable (system errors can occur outside calls)
    component VARCHAR(64) NOT NULL,                -- 'stt', 'tts', 'route_engine', 'websocket', 'telephony'
    error_type VARCHAR(128) NOT NULL,
    error_message TEXT NOT NULL,
    stack_trace TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,

    CONSTRAINT pk_system_errors PRIMARY KEY (error_id),
    CONSTRAINT fk_system_errors_session FOREIGN KEY (session_id) 
        REFERENCES call_sessions (session_id) ON DELETE SET NULL
);

CREATE INDEX IF NOT EXISTS idx_system_errors_component_type ON system_errors (component, error_type);


-- =============================================================================
-- 2. TRANSIT NETWORK DOMAIN
-- =============================================================================

-- -----------------------------------------------------------------------------
-- Table: stations
-- Purpose: Physical transit bus stops in CityLinc Nashik network
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS stations (
    station_id INTEGER NOT NULL,                   -- Source physical station ID
    station_name VARCHAR(255) NOT NULL,            -- Raw station name
    display_station_id INTEGER,                    -- Station cluster / hub ID
    display_name VARCHAR(255) NOT NULL,            -- Normalized station title
    center_lat FLOAT,                              -- Central GPS latitude
    center_lon FLOAT,                              -- Central GPS longitude
    station_lat1 FLOAT,                            -- Bounding latitude 1
    station_long1 FLOAT,                           -- Bounding longitude 1
    station_lat2 FLOAT,                            -- Bounding latitude 2
    station_long2 FLOAT,                           -- Bounding longitude 2
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,

    CONSTRAINT pk_stations PRIMARY KEY (station_id)
);

CREATE INDEX IF NOT EXISTS idx_stations_station_name ON stations (station_name);
CREATE INDEX IF NOT EXISTS idx_stations_display_name ON stations (display_name);
CREATE INDEX IF NOT EXISTS idx_stations_display_station_id ON stations (display_station_id);

-- -----------------------------------------------------------------------------
-- Table: routes
-- Purpose: Commercial bus lines and directional route corridors
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS routes (
    route_id INTEGER NOT NULL,                     -- Source unique route ID
    route_no INTEGER,                              -- Numeric route number
    rno VARCHAR(50) NOT NULL,                      -- Alphanumeric label (e.g. '101', '212A')
    route_name VARCHAR(500) NOT NULL,              -- Full descriptive name
    route_name_wb VARCHAR(500),                    -- Westbound name
    display_full_route_name VARCHAR(500),          -- Formatted display name
    from_station_id INTEGER,                       -- Origin terminal stop
    to_station_id INTEGER,                         -- Destination terminal stop
    route_type VARCHAR(50),                        -- 'Up', 'Down', 'Circular'
    stop_count INTEGER NOT NULL DEFAULT 0,         -- Total stops along route
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,

    CONSTRAINT pk_routes PRIMARY KEY (route_id),
    CONSTRAINT fk_routes_from_station FOREIGN KEY (from_station_id) 
        REFERENCES stations (station_id) ON DELETE SET NULL,
    CONSTRAINT fk_routes_to_station FOREIGN KEY (to_station_id) 
        REFERENCES stations (station_id) ON DELETE SET NULL
);

CREATE INDEX IF NOT EXISTS idx_routes_rno ON routes (rno);
CREATE INDEX IF NOT EXISTS idx_routes_from_station ON routes (from_station_id);
CREATE INDEX IF NOT EXISTS idx_routes_to_station ON routes (to_station_id);

-- -----------------------------------------------------------------------------
-- Table: route_stops
-- Purpose: Sequenced stop-to-route association representing transit network graph
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS route_stops (
    route_part_id INTEGER NOT NULL,                -- Source routepartid
    route_id INTEGER NOT NULL,                     -- References routes
    station_id INTEGER NOT NULL,                   -- References stations
    sequence_no INTEGER NOT NULL,                  -- Hop order (1, 2, 3...)
    cumulative_distance_km FLOAT NOT NULL DEFAULT 0.0, -- Distance from origin in km
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,

    CONSTRAINT pk_route_stops PRIMARY KEY (route_part_id),
    CONSTRAINT fk_route_stops_route FOREIGN KEY (route_id) 
        REFERENCES routes (route_id) ON DELETE CASCADE,
    CONSTRAINT fk_route_stops_station FOREIGN KEY (station_id) 
        REFERENCES stations (station_id) ON DELETE CASCADE,
    CONSTRAINT uq_route_stops_route_sequence UNIQUE (route_id, sequence_no)
);

CREATE INDEX IF NOT EXISTS idx_route_stops_route_id ON route_stops (route_id);
CREATE INDEX IF NOT EXISTS idx_route_stops_station_id ON route_stops (station_id);
CREATE INDEX IF NOT EXISTS idx_route_stops_station_route ON route_stops (station_id, route_id);

-- -----------------------------------------------------------------------------
-- Table: timetable_trips
-- Purpose: Scheduled transit trips with terminal departure ETAs
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS timetable_trips (
    trip_id INTEGER NOT NULL,                      -- Source unique trip ID
    route_id INTEGER NOT NULL,                     -- References routes
    rno VARCHAR(50) NOT NULL,                      -- Route label
    trip_status VARCHAR(50),                       -- Source trip status
    start_trip_station VARCHAR(255),               -- Scheduled origin name
    end_trip_station VARCHAR(255),                 -- Scheduled destination name
    first_stop_name VARCHAR(255),                  -- First operational station
    vehicle_no VARCHAR(50),                        -- Bus vehicle number
    eta VARCHAR(20) NOT NULL,                      -- Origin departure time (HH:MM)
    arrival_at_destination VARCHAR(20),            -- Destination arrival time (HH:MM)
    station_fare FLOAT NOT NULL DEFAULT 0.0,       -- Base fare
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,

    CONSTRAINT pk_timetable_trips PRIMARY KEY (trip_id),
    CONSTRAINT fk_timetable_trips_route FOREIGN KEY (route_id) 
        REFERENCES routes (route_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_timetable_trips_route_eta ON timetable_trips (route_id, eta);
CREATE INDEX IF NOT EXISTS idx_timetable_trips_rno ON timetable_trips (rno);
CREATE INDEX IF NOT EXISTS idx_timetable_trips_eta ON timetable_trips (eta);

-- -----------------------------------------------------------------------------
-- Table: stop_aliases
-- Purpose: Phonetic, multilingual, and colloquial station aliases for NLU
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS stop_aliases (
    alias_id SERIAL NOT NULL,
    station_id INTEGER NOT NULL,
    alias VARCHAR(255) NOT NULL,                   -- e.g. 'नाशिक रोड', 'CBS', 'पंचवटी कारंजा'
    language VARCHAR(10) NOT NULL DEFAULT 'mr',    -- 'mr', 'hi', 'en'
    is_canonical BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,

    CONSTRAINT pk_stop_aliases PRIMARY KEY (alias_id),
    CONSTRAINT fk_stop_aliases_station FOREIGN KEY (station_id) 
        REFERENCES stations (station_id) ON DELETE CASCADE,
    CONSTRAINT uq_stop_aliases_station_alias_lang UNIQUE (station_id, alias, language)
);

CREATE INDEX IF NOT EXISTS idx_stop_aliases_alias_lang ON stop_aliases (alias, language);
CREATE INDEX IF NOT EXISTS idx_stop_aliases_station_id ON stop_aliases (station_id);

-- -----------------------------------------------------------------------------
-- Table: places
-- Purpose: Major landmarks, transit hubs, and hospitals in Nashik
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS places (
    place_id VARCHAR(100) NOT NULL,                -- e.g. 'cbs', 'civil_hospital', 'shalimar'
    canonical_name VARCHAR(255) NOT NULL,          -- Standard title
    display_name_en VARCHAR(255) NOT NULL,         -- English display name
    display_name_mr VARCHAR(255) NOT NULL,         -- Marathi display name
    display_name_hi VARCHAR(255) NOT NULL,         -- Hindi display name
    category VARCHAR(50) NOT NULL DEFAULT 'landmark', -- 'terminal', 'locality', 'hospital', 'landmark'
    primary_station_id INTEGER,                    -- Closest transit boarding station
    latitude FLOAT,
    longitude FLOAT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,

    CONSTRAINT pk_places PRIMARY KEY (place_id),
    CONSTRAINT uq_places_canonical_name UNIQUE (canonical_name),
    CONSTRAINT fk_places_primary_station FOREIGN KEY (primary_station_id) 
        REFERENCES stations (station_id) ON DELETE SET NULL
);

CREATE INDEX IF NOT EXISTS idx_places_canonical_name ON places (canonical_name);
CREATE INDEX IF NOT EXISTS idx_places_category ON places (category);
CREATE INDEX IF NOT EXISTS idx_places_primary_station ON places (primary_station_id);

-- -----------------------------------------------------------------------------
-- Table: place_aliases
-- Purpose: Multilingual and colloquial search terms for landmarks
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS place_aliases (
    alias_id SERIAL NOT NULL,
    place_id VARCHAR(100) NOT NULL,
    alias VARCHAR(255) NOT NULL,
    language VARCHAR(10) NOT NULL DEFAULT 'mr',
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,

    CONSTRAINT pk_place_aliases PRIMARY KEY (alias_id),
    CONSTRAINT fk_place_aliases_place FOREIGN KEY (place_id) 
        REFERENCES places (place_id) ON DELETE CASCADE,
    CONSTRAINT uq_place_aliases_place_alias_lang UNIQUE (place_id, alias, language)
);

CREATE INDEX IF NOT EXISTS idx_place_aliases_alias_lang ON place_aliases (alias, language);
CREATE INDEX IF NOT EXISTS idx_place_aliases_place_id ON place_aliases (place_id);


-- =============================================================================
-- 3. FARE & TICKETING DOMAIN
-- =============================================================================

-- -----------------------------------------------------------------------------
-- Table: fare_rules
-- Purpose: Official 32-stage distance-based tariff slabs (Effective Jan 1, 2023)
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS fare_rules (
    rule_id SERIAL NOT NULL,
    tariff_version VARCHAR(50) NOT NULL DEFAULT '2023-01-01',
    stage_number INTEGER NOT NULL,                 -- Slabs 1 through 32
    max_distance_km FLOAT NOT NULL,                -- Upper distance limit in km
    adult_fare_inr INTEGER NOT NULL,               -- Adult fare in INR (₹10 minimum)
    child_fare_inr INTEGER NOT NULL,               -- Child fare in INR (₹5 minimum)
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    effective_from TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,

    CONSTRAINT pk_fare_rules PRIMARY KEY (rule_id),
    CONSTRAINT uq_fare_rules_version_stage UNIQUE (tariff_version, stage_number)
);

CREATE INDEX IF NOT EXISTS idx_fare_rules_lookup ON fare_rules (tariff_version, max_distance_km);

-- -----------------------------------------------------------------------------
-- Table: bus_pass_products
-- Purpose: Municipal bus pass product catalogue and tariffs
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS bus_pass_products (
    product_id SERIAL NOT NULL,
    pass_type VARCHAR(50) NOT NULL,                -- 'open_ended_pass', 'student_pass', 'fixed_route_pass'
    name VARCHAR(255) NOT NULL,                    -- Product name
    description TEXT,                              -- Coverage and terms
    city VARCHAR(100) NOT NULL DEFAULT 'Nashik',
    duration_days INTEGER NOT NULL,                -- 1, 7, 30, 90, 180
    amount_inr FLOAT,                              -- Price in INR (e.g. 110.0, 2100.0)
    concession_rule VARCHAR(255),                  -- e.g. 'Pay 50 % Concession', 'Pay 20 Days Fare'
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,

    CONSTRAINT pk_bus_pass_products PRIMARY KEY (product_id),
    CONSTRAINT uq_bus_pass_type_duration UNIQUE (pass_type, duration_days)
);

CREATE INDEX IF NOT EXISTS idx_bus_pass_lookup ON bus_pass_products (pass_type, is_active);

