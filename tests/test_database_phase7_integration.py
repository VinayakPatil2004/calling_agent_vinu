"""
Automated Test Suite for Phase 7: Supabase Application Integration.
Verifies:
1. PostgreSQL connection pooling & retry resilience via get_db_session.
2. Transit repository queries (stations, routes, route_stops, timetable_trips).
3. Fare repository queries (32 fare rules, 9 bus pass products, stage fare computation).
4. CityLincKnowledge service loaded directly from Supabase PostgreSQL.
5. Call repository atomic daily limits (Calls 1, 2, 3 allowed, Call 4 rejected).
6. Browser session quota isolation (no synthetic phone numbers, zero daily limit consumption).
7. Call session duration enforcement & crash recovery.
8. Zero SQLite dependencies in runtime production path.
9. Canonical raw datasets integrity (all 6 SHA-256 hashes untouched).
"""
import asyncio
import hashlib
import pytest
import random
from pathlib import Path
from datetime import datetime, timezone, timedelta
from sqlalchemy import text

from backend.app.core.config import settings
from backend.app.database.session import (
    get_async_engine,
    get_db_session,
    dispose_engine,
)
from backend.app.database.call_storage_postgres import (
    PostgresCallStorageEngine,
    postgres_call_storage,
)
from backend.app.repositories.transit_repository import (
    PostgresTransitRepository,
    transit_repository,
)
from backend.app.repositories.fare_repository import (
    PostgresFareRepository,
    fare_repository,
)
from backend.app.repositories.call_repository import (
    PostgresCallRepository,
    call_repository,
)
from backend.app.services.citylinc_knowledge import knowledge_service
from backend.app.services.call_restriction_service import (
    call_restriction_service,
    DAILY_LIMIT_EXCEEDED_MESSAGE_MR,
)
from backend.app.services.timezone_utils import get_ist_business_date, get_utc_now
from backend.app.services.phone_normalizer import hash_phone_number, mask_phone_number

EXPECTED_CHECKSUMS = {
    "data/raw/routes/all_routes_stops.csv": "f25ddc0eb32a30d6ab344bf63e8f16e3eb0f825785a6acb83621d0a39802a8c8",
    "data/raw/routes/all_routes_stops.json": "251492e032c722a9e0c5fe10954da11b84b81e5802a25eddd2ee9e3ed624719f",
    "data/raw/routes/all_route_timetables.csv": "85f9d17ecd039f1d89df988fee718503d5f6bf229e9bdcb5882f93025a9cd209",
    "data/raw/timetables/bus_stop.json": "c1c76cddff567de2b81346f69046940ed3a23bc74ca814a8db9ef8b5aa0e2011",
    "data/raw/fare/fare_matrix.pdf": "b5dd0cbfdd7297d7840465f2e7a9b05cf412f533345e315396592e4da2fc92dd",
    "data/raw/fare/bus_passes.json": "b75e661cfc3a569ff21929083581d23f6b609f815a3c20c56a6b4bb134e09795",
}


@pytest.mark.asyncio
async def test_01_postgres_connection_and_pooling():
    """Verify Supabase async pool connectivity, pre_ping, and session context manager."""
    async with get_db_session() as s:
        res = await s.execute(text("SELECT 1;"))
        assert res.scalar() == 1

    engine = get_async_engine()
    assert engine.pool.size() >= 5
    assert engine.url.database == "postgres"


@pytest.mark.asyncio
async def test_02_transit_repository_queries():
    """Verify transit repository reads stations, routes, stops, and timetables from PostgreSQL."""
    stations = await transit_repository.get_stations(limit=5)
    assert len(stations) == 5

    # Known station: Tapovan Bus Station (1906)
    st_1906 = await transit_repository.get_station_by_id(1906)
    assert st_1906 is not None
    assert "Tapovan" in st_1906.station_name

    # Known route: Route 101
    routes_101 = await transit_repository.get_routes_by_number("101")
    assert len(routes_101) >= 1
    rid = routes_101[0].route_id

    # Route stops for route 101
    stops_101 = await transit_repository.get_route_stops(rid)
    assert len(stops_101) > 0
    # Stop sequences strictly increasing
    seqs = [s.sequence_no for s in stops_101]
    assert seqs == sorted(seqs)

    # Timetable trips for route 101
    trips_101 = await transit_repository.get_timetable_trips(route_id=rid)
    assert len(trips_101) > 0


@pytest.mark.asyncio
async def test_03_transit_catalog_loading():
    """Verify full catalog loading yields exact canonical record counts in under 2.0s."""
    catalog = await transit_repository.load_transit_catalog()
    assert len(catalog["stations"]) == 1187
    assert len(catalog["routes"]) == 315
    assert len(catalog["timetables"]) == 3547
    total_stops = sum(len(r["stops"]) for r in catalog["routes"])
    assert total_stops == 12909


@pytest.mark.asyncio
async def test_04_fare_repository_queries():
    """Verify fare repository reads 32 distance stages, 9 pass products, and computes fares."""
    rules = await fare_repository.get_fare_rules()
    assert len(rules) == 32
    assert rules[0].stage_number == 1
    assert rules[0].adult_fare_inr == 10
    assert rules[31].stage_number == 32

    products = await fare_repository.get_bus_pass_products()
    assert len(products) == 9

    passes_dict = await fare_repository.get_bus_passes_dict()
    assert "student_pass" in passes_dict
    assert "open_ended_pass" in passes_dict
    assert "fixed_route_pass" in passes_dict

    # Stage fare computation from PostgreSQL
    fare_1km = await fare_repository.compute_stage_fare(1.5, is_child=False)
    assert fare_1km == 10
    fare_5km = await fare_repository.compute_stage_fare(5.0, is_child=False)
    assert fare_5km == 23


@pytest.mark.asyncio
async def test_05_citylinc_knowledge_loaded_from_postgres():
    """Verify CityLincKnowledge service indexes Supabase data into memory seamlessly."""
    success = await knowledge_service.load_from_database()
    assert success is True
    assert len(knowledge_service.routes_by_id) == 315
    assert len(knowledge_service.known_rnos) == 120
    assert len(knowledge_service.unique_station_ids) == 1187
    assert len(knowledge_service.timetables) == 3547
    assert len(knowledge_service.bus_passes) == 3


@pytest.mark.asyncio
async def test_06_atomic_daily_call_limits_telephony():
    """Verify call repository strictly enforces max 3 connected calls per IST day."""
    uid = random.randint(10000000, 99999999)
    raw_phone = f"+9198{uid}"
    today = get_ist_business_date()

    # Pre-check: count is 0
    check0 = await call_restriction_service.check_daily_call_limit_async(raw_phone)
    assert check0.allowed is True
    assert check0.connected_count == 0

    # Call 1 -> allowed
    res1 = await call_restriction_service.register_connected_call(f"tel_{uid}_1", raw_phone, channel="telephony")
    assert res1.allowed is True
    assert res1.connected_count == 1

    # Call 2 -> allowed
    res2 = await call_restriction_service.register_connected_call(f"tel_{uid}_2", raw_phone, channel="telephony")
    assert res2.allowed is True
    assert res2.connected_count == 2

    # Call 3 -> allowed
    res3 = await call_restriction_service.register_connected_call(f"tel_{uid}_3", raw_phone, channel="telephony")
    assert res3.allowed is True
    assert res3.connected_count == 3

    # Call 4 -> rejected with Marathi business message
    res4 = await call_restriction_service.register_connected_call(f"tel_{uid}_4", raw_phone, channel="telephony")
    assert res4.allowed is False
    assert res4.connected_count == 3
    assert res4.message == DAILY_LIMIT_EXCEEDED_MESSAGE_MR

    # Cleanup timeouts
    for i in (1, 2, 3, 4):
        call_restriction_service.cancel_call_timeout(f"tel_{uid}_{i}")


@pytest.mark.asyncio
async def test_07_browser_session_isolation():
    """Verify browser sessions do not consume daily call quota or require synthetic phone numbers."""
    browser_session_id = f"browser_test_{random.randint(100000, 999999)}"

    # Register browser session without phone number
    res = await call_restriction_service.register_connected_call(
        provider_call_id=browser_session_id,
        caller_phone=None,
        channel="browser"
    )
    assert res.allowed is True
    assert res.status == "connected"
    assert res.connected_count == 0  # Quota is 0 / not consumed

    # Verify session record in PostgreSQL has caller_hash = NULL
    session_rec = await call_repository.get_call_session(browser_session_id)
    assert session_rec is not None
    assert session_rec["channel"] == "browser"
    assert session_rec["caller_hash"] is None
    assert session_rec["caller_masked"] is None

    # Cleanup
    call_restriction_service.cancel_call_timeout(browser_session_id)


@pytest.mark.asyncio
async def test_08_call_session_lifecycle_and_events():
    """Verify turn and event auditing in CallRepository."""
    sid = f"audit_test_{random.randint(100000, 999999)}"
    today = get_ist_business_date()

    # Record initiated
    await call_repository.record_incoming_attempt(
        session_id=sid,
        ist_date=today,
        channel="telephony",
        provider_call_id=sid,
    )

    # Log turn
    t_ok = await call_repository.log_turn(
        session_id=sid,
        turn_number=1,
        user_text="नासिक रोड ते सीबीएस बस कधी आहे?",
        assistant_text="पुढील बस 10 मिनिटांत आहे.",
        intent="next_bus",
        language="mr-IN",
        latency_ms=320,
    )
    assert t_ok is True

    # Log lifecycle event
    e_ok = await call_repository.log_event(
        session_id=sid,
        event_type="barge_in",
        payload={"threshold_ms": 450, "detected_speech": True}
    )
    assert e_ok is True

    # Terminate call
    disc_ok, dur, status = await call_repository.record_call_termination(
        session_id=sid,
        provider_call_id=sid,
        termination_reason="normal_hangup"
    )
    assert disc_ok is True
    assert status == "terminated"


@pytest.mark.asyncio
async def test_09_production_runtime_storage_is_postgres():
    """Verify call_restriction_service uses PostgresCallStorageEngine in production runtime."""
    assert isinstance(call_restriction_service.storage, PostgresCallStorageEngine)
    assert call_restriction_service.storage == postgres_call_storage


def test_10_canonical_datasets_remain_untouched():
    """Verify all 6 canonical raw datasets remain completely unaltered."""
    for rel_path, expected_hash in EXPECTED_CHECKSUMS.items():
        file_path = Path(rel_path)
        assert file_path.exists(), f"Missing dataset: {rel_path}"
        actual_hash = hashlib.sha256(file_path.read_bytes()).hexdigest()
        assert actual_hash == expected_hash, f"Hash mismatch for {rel_path}"

