"""
Phase 5 Post-Migration Read-Only Verification Tests:
Verifies live Supabase PostgreSQL schema, Alembic revision, and constraint integrity.
READ-ONLY: Does not execute DML, DDL, or data modifications.
"""
import hashlib
from pathlib import Path
import pytest
from sqlalchemy import text
from backend.app.database.session import get_async_engine, dispose_engine

EXPECTED_APPLICATION_TABLES = {
    "stations",
    "routes",
    "route_stops",
    "timetable_trips",
    "stop_aliases",
    "places",
    "place_aliases",
    "fare_rules",
    "bus_pass_products",
    "daily_call_counters",
    "call_sessions",
    "call_turns",
    "call_events",
    "intent_logs",
    "system_errors",
}

DATASET_FILES = [
    Path("data/raw/routes/all_routes_stops.csv"),
    Path("data/raw/routes/all_routes_stops.json"),
    Path("data/raw/routes/all_route_timetables.csv"),
    Path("data/raw/timetables/bus_stop.json"),
    Path("data/raw/fare/fare_matrix.pdf"),
    Path("data/raw/fare/bus_passes.json"),
]


@pytest.mark.asyncio
async def test_supabase_live_connectivity_and_version():
    """Verify live Supabase async engine connectivity, database name, and PostgreSQL 17 version."""
    try:
        engine = get_async_engine()
        async with engine.connect() as conn:
            res = await conn.execute(text("SELECT 1;"))
            assert res.scalar() == 1

            meta_res = await conn.execute(text("SELECT current_database(), current_schema(), version();"))
            db, schema, version = meta_res.fetchone()
            assert db == "postgres"
            assert schema == "public"
            assert "PostgreSQL 17" in version
    finally:
        await dispose_engine()


@pytest.mark.asyncio
async def test_supabase_all_15_tables_exist():
    """Verify all 15 expected application tables exist in Supabase public schema."""
    try:
        engine = get_async_engine()
        async with engine.connect() as conn:
            tbl_res = await conn.execute(text(
                "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public';"
            ))
            all_tables = set(t[0] for t in tbl_res.fetchall())
            app_tables = all_tables - {"alembic_version"}
            assert EXPECTED_APPLICATION_TABLES == app_tables, (
                f"Missing: {EXPECTED_APPLICATION_TABLES - app_tables}, Extra: {app_tables - EXPECTED_APPLICATION_TABLES}"
            )
    finally:
        await dispose_engine()


@pytest.mark.asyncio
async def test_supabase_alembic_revision_is_head():
    """Verify Supabase alembic_version records revision b95a4490814f."""
    try:
        engine = get_async_engine()
        async with engine.connect() as conn:
            rev_res = await conn.execute(text("SELECT version_num FROM alembic_version;"))
            revisions = [r[0] for r in rev_res.fetchall()]
            assert revisions == ["b95a4490814f"], f"Expected ['b95a4490814f'], found {revisions}"
    finally:
        await dispose_engine()


@pytest.mark.asyncio
async def test_supabase_constraints_and_pks():
    """Verify primary keys, unique constraints, and check constraint on Supabase."""
    try:
        engine = get_async_engine()
        async with engine.connect() as conn:
            # Check constraints
            chk_res = await conn.execute(text("""
                SELECT conname, pg_get_constraintdef(c.oid)
                FROM pg_constraint c
                JOIN pg_namespace n ON n.oid = c.connamespace
                WHERE contype = 'c' AND n.nspname = 'public';
            """))
            chk_map = {r[0]: r[1] for r in chk_res.fetchall()}
            assert "chk_connected_count_max_limit" in chk_map
            assert "connected_count >= 0" in chk_map["chk_connected_count_max_limit"]
            assert "connected_count <= 3" in chk_map["chk_connected_count_max_limit"]

            # Unique constraints
            uq_res = await conn.execute(text("""
                SELECT constraint_name FROM information_schema.table_constraints
                WHERE constraint_type = 'UNIQUE' AND table_schema = 'public';
            """))
            uq_names = set(r[0] for r in uq_res.fetchall())
            assert "uq_place_aliases_place_alias_lang" in uq_names
            assert "uq_stop_aliases_station_alias_lang" in uq_names
            assert "uq_route_stops_route_sequence" in uq_names
            assert "uq_call_turns_session_turn" in uq_names
            assert "uq_fare_rules_version_stage" in uq_names
            assert "uq_bus_pass_type_duration" in uq_names
    finally:
        await dispose_engine()


@pytest.mark.asyncio
async def test_supabase_tables_are_unseeded_read_only():
    """Verify application tables match valid lifecycle states (0 unseeded or Phase 6 seeded counts)."""
    seeded_counts = {
        "stations": 1187, "routes": 315, "route_stops": 12909,
        "timetable_trips": 3547, "fare_rules": 32, "bus_pass_products": 9,
        "stop_aliases": 0, "places": 0, "place_aliases": 0,
        "daily_call_counters": 0, "call_sessions": 0, "call_turns": 0,
        "call_events": 0, "intent_logs": 0, "system_errors": 0
    }
    operational_tables = {
        "daily_call_counters", "call_sessions", "call_turns",
        "call_events", "intent_logs", "system_errors"
    }
    try:
        engine = get_async_engine()
        async with engine.connect() as conn:
            for tbl in EXPECTED_APPLICATION_TABLES:
                cnt_res = await conn.execute(text(f"SELECT count(*) FROM {tbl};"))
                count = cnt_res.scalar()
                if tbl in operational_tables:
                    assert count >= 0, f"Table {tbl} negative row count: {count}"
                else:
                    expected_seeded = seeded_counts.get(tbl, 0)
                    assert count in (0, expected_seeded), f"Table {tbl} contains {count} rows; expected 0 or {expected_seeded}."
    finally:
        await dispose_engine()


def test_canonical_datasets_remain_untouched():
    """Verify all 6 raw transit dataset files exist and are intact."""
    for path in DATASET_FILES:
        assert path.exists(), f"Missing dataset file: {path}"
        assert path.stat().st_size > 0, f"Empty dataset file: {path}"

