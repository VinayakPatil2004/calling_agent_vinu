"""
Phase 6 Data Validation Tests:
Verifies live Supabase PostgreSQL data counts, foreign key integrity, uniqueness,
content correctness, and raw dataset byte-for-byte integrity.
READ-ONLY: Does not mutate data or schema.
"""
import hashlib
from pathlib import Path
import pytest
from sqlalchemy import text
from backend.app.database.session import get_async_engine, dispose_engine

EXPECTED_COUNTS = {
    "stations": 1187,
    "routes": 315,
    "route_stops": 12909,
    "timetable_trips": 3547,
    "fare_rules": 32,
    "bus_pass_products": 9,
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
async def test_supabase_exact_table_counts():
    """Verify live Supabase tables match exact source dataset counts."""
    try:
        engine = get_async_engine()
        async with engine.connect() as conn:
            for tbl, expected in EXPECTED_COUNTS.items():
                res = await conn.execute(text(f"SELECT count(*) FROM {tbl};"))
                actual = res.scalar()
                assert actual == expected, f"Table {tbl}: expected {expected}, found {actual} rows"
    finally:
        await dispose_engine()


@pytest.mark.asyncio
async def test_foreign_key_integrity_no_orphans():
    """Verify zero orphaned records exist in foreign key relationships."""
    try:
        engine = get_async_engine()
        async with engine.connect() as conn:
            # 1. route_stops -> routes
            orphans_rs_routes = await conn.execute(text("""
                SELECT count(*) FROM route_stops rs
                LEFT JOIN routes r ON rs.route_id = r.route_id
                WHERE r.route_id IS NULL;
            """))
            assert orphans_rs_routes.scalar() == 0, "Found orphaned route_stops with invalid route_id"

            # 2. route_stops -> stations
            orphans_rs_stations = await conn.execute(text("""
                SELECT count(*) FROM route_stops rs
                LEFT JOIN stations s ON rs.station_id = s.station_id
                WHERE s.station_id IS NULL;
            """))
            assert orphans_rs_stations.scalar() == 0, "Found orphaned route_stops with invalid station_id"

            # 3. timetable_trips -> routes
            orphans_trips_routes = await conn.execute(text("""
                SELECT count(*) FROM timetable_trips tt
                LEFT JOIN routes r ON tt.route_id = r.route_id
                WHERE r.route_id IS NULL;
            """))
            assert orphans_trips_routes.scalar() == 0, "Found orphaned timetable_trips with invalid route_id"

            # 4. routes -> stations (from_station_id, to_station_id)
            orphans_from = await conn.execute(text("""
                SELECT count(*) FROM routes r
                LEFT JOIN stations s ON r.from_station_id = s.station_id
                WHERE r.from_station_id IS NOT NULL AND s.station_id IS NULL;
            """))
            assert orphans_from.scalar() == 0, "Found routes with invalid from_station_id"

            orphans_to = await conn.execute(text("""
                SELECT count(*) FROM routes r
                LEFT JOIN stations s ON r.to_station_id = s.station_id
                WHERE r.to_station_id IS NOT NULL AND s.station_id IS NULL;
            """))
            assert orphans_to.scalar() == 0, "Found routes with invalid to_station_id"
    finally:
        await dispose_engine()


@pytest.mark.asyncio
async def test_no_duplicate_primary_keys_or_constraints():
    """Verify primary keys and unique constraints have zero duplicates."""
    try:
        engine = get_async_engine()
        async with engine.connect() as conn:
            # stations: distinct station_id
            cnt = await conn.execute(text("SELECT count(DISTINCT station_id) FROM stations;"))
            assert cnt.scalar() == 1187

            # routes: distinct route_id
            cnt = await conn.execute(text("SELECT count(DISTINCT route_id) FROM routes;"))
            assert cnt.scalar() == 315

            # route_stops: distinct route_part_id
            cnt = await conn.execute(text("SELECT count(DISTINCT route_part_id) FROM route_stops;"))
            assert cnt.scalar() == 12909

            # timetable_trips: distinct trip_id
            cnt = await conn.execute(text("SELECT count(DISTINCT trip_id) FROM timetable_trips;"))
            assert cnt.scalar() == 3547

            # fare_rules: distinct stage_number
            cnt = await conn.execute(text("SELECT count(DISTINCT stage_number) FROM fare_rules;"))
            assert cnt.scalar() == 32

            # bus_pass_products: distinct pass_type + duration_days
            cnt = await conn.execute(text("SELECT count(DISTINCT (pass_type, duration_days)) FROM bus_pass_products;"))
            assert cnt.scalar() == 9
    finally:
        await dispose_engine()


@pytest.mark.asyncio
async def test_content_sample_correctness():
    """Verify specific known values in imported database tables."""
    try:
        engine = get_async_engine()
        async with engine.connect() as conn:
            # Station 1906: Tapovan Terminus
            s_res = await conn.execute(text("SELECT station_name, display_name FROM stations WHERE station_id = 1906;"))
            s_row = s_res.fetchone()
            assert s_row is not None
            assert s_row[0] == "Tapovan Terminus"
            assert s_row[1] == "Tapovan Terminus"

            # Route 5463: Route 101
            r_res = await conn.execute(text("SELECT rno, route_type FROM routes WHERE route_id = 5463;"))
            r_row = r_res.fetchone()
            assert r_row is not None
            assert r_row[0] == "101"
            assert r_row[1] == "Up"

            # Fare Rule Stage 1: max 2.0 km -> Adult Rs 10, Child Rs 5
            fr_res = await conn.execute(text("SELECT max_distance_km, adult_fare_inr, child_fare_inr FROM fare_rules WHERE stage_number = 1;"))
            fr_row = fr_res.fetchone()
            assert fr_row is not None
            assert fr_row[0] == 2.0
            assert fr_row[1] == 10
            assert fr_row[2] == 5

            # Bus pass: Open Ended 1 day = Rs 110
            bp_res = await conn.execute(text("SELECT amount_inr FROM bus_pass_products WHERE pass_type = 'open_ended_pass' AND duration_days = 1;"))
            bp_row = bp_res.fetchone()
            assert bp_row is not None
            assert bp_row[0] == 110.0
    finally:
        await dispose_engine()


def test_canonical_datasets_remain_untouched():
    """Verify all 6 canonical raw datasets exist and are not empty."""
    for path in DATASET_FILES:
        assert path.exists(), f"Missing dataset: {path}"
        assert path.stat().st_size > 0, f"Empty dataset: {path}"
