"""
Initialize production PostgreSQL database tables on Supabase for CityLinc Voice Agent.
"""
import sys
from sqlalchemy import create_engine, text

DB_URL = "postgresql://postgres.sgttwbvbeugtlhxurvhx:Vinayak%404583@aws-0-ap-south-1.pooler.supabase.com:5432/postgres"

DDL_STATEMENTS = [
    """
    CREATE TABLE IF NOT EXISTS daily_call_counters (
        caller_hash VARCHAR(64) NOT NULL,
        ist_date VARCHAR(10) NOT NULL,
        connected_count INTEGER NOT NULL DEFAULT 0,
        updated_at VARCHAR(64) NOT NULL,
        PRIMARY KEY (caller_hash, ist_date)
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS call_records (
        record_id VARCHAR(64) PRIMARY KEY,
        provider_call_id VARCHAR(128) UNIQUE NOT NULL,
        caller_hash VARCHAR(64) NOT NULL,
        caller_masked VARCHAR(32) NOT NULL,
        ist_date VARCHAR(10) NOT NULL,
        status VARCHAR(32) NOT NULL,
        connected_at VARCHAR(64),
        disconnected_at VARCHAR(64),
        deadline_at VARCHAR(64),
        duration_seconds DOUBLE PRECISION DEFAULT 0.0,
        termination_reason VARCHAR(128),
        stream_sid VARCHAR(128),
        detected_language VARCHAR(16) DEFAULT 'mr-IN',
        recording_url TEXT,
        summary TEXT,
        idempotency_key VARCHAR(128) UNIQUE,
        created_at VARCHAR(64) NOT NULL,
        updated_at VARCHAR(64) NOT NULL
    );
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_call_records_lookup ON call_records (caller_hash, ist_date, status);
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_call_records_active ON call_records (status);
    """,
    """
    CREATE TABLE IF NOT EXISTS active_sessions (
        session_id VARCHAR(128) PRIMARY KEY,
        caller_phone VARCHAR(32),
        client_ip VARCHAR(64),
        language VARCHAR(16) NOT NULL DEFAULT 'mr-IN',
        session_data TEXT NOT NULL,
        last_active DOUBLE PRECISION NOT NULL,
        created_at DOUBLE PRECISION NOT NULL
    );
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_active_sessions_last_active ON active_sessions (last_active);
    """,
    """
    CREATE TABLE IF NOT EXISTS call_transcripts (
        id VARCHAR(64) PRIMARY KEY,
        call_id VARCHAR(128) NOT NULL,
        turn_index INTEGER NOT NULL,
        role VARCHAR(32) NOT NULL,
        user_text TEXT,
        bot_response TEXT,
        speech_text TEXT,
        language VARCHAR(16) NOT NULL DEFAULT 'mr-IN',
        intent VARCHAR(64),
        latency_ms DOUBLE PRECISION DEFAULT 0.0,
        created_at VARCHAR(64) NOT NULL
    );
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_call_transcripts_call ON call_transcripts (call_id, turn_index);
    """,
    """
    CREATE TABLE IF NOT EXISTS call_analytics (
        metric_date VARCHAR(10) PRIMARY KEY,
        total_calls INTEGER DEFAULT 0,
        connected_calls INTEGER DEFAULT 0,
        rejected_calls INTEGER DEFAULT 0,
        total_duration_seconds DOUBLE PRECISION DEFAULT 0.0,
        avg_duration_seconds DOUBLE PRECISION DEFAULT 0.0,
        languages_json TEXT DEFAULT '{}',
        intents_json TEXT DEFAULT '{}',
        updated_at VARCHAR(64) NOT NULL
    );
    """
]

def main():
    print(f"Connecting to Supabase PostgreSQL...")
    engine = create_engine(DB_URL)
    with engine.begin() as conn:
        for stmt in DDL_STATEMENTS:
            conn.execute(text(stmt.strip()))
    print("SUCCESS: All 5 tables and indexes successfully created on Supabase PostgreSQL!")

    with engine.connect() as conn:
        res = conn.execute(text("SELECT table_name FROM information_schema.tables WHERE table_schema = 'public' ORDER BY table_name;"))
        tables = [r[0] for r in res.fetchall()]
        print(f"Public tables verified in Supabase: {tables}")

if __name__ == "__main__":
    main()
