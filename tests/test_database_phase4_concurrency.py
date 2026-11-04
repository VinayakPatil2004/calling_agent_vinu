"""
Phase 4 Integration Tests:
PostgreSQL Concurrency, Atomic UPSERT Daily Rate-Limiting, Constraints, and Model Refinements.

Executes against actual local PostgreSQL engine to verify real ACID concurrency semantics,
atomic UPSERT behavior, and PostgreSQL CheckConstraints.
Does NOT modify or touch production Supabase (Supabase remains zero application tables).
"""
import asyncio
import uuid
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncSession
from sqlalchemy import text, select
from sqlalchemy.exc import IntegrityError, DBAPIError

from backend.app.database.base import Base
import backend.app.models as models
from backend.app.models.transit import Place, PlaceAlias
from backend.app.models.call import DailyCallCounter, CallSession
from backend.app.database.call_storage_postgres import PostgresCallStorageEngine

from sqlalchemy.pool import NullPool

LOCAL_PG_TEST_URL = "postgresql+asyncpg://postgres:shipkar123@localhost:5432/citylinc_concurrency_test"


@pytest_asyncio.fixture(scope="function")
async def pg_engine():
    """Function-scoped async engine with NullPool connected to local PostgreSQL test database."""
    engine = create_async_engine(LOCAL_PG_TEST_URL, poolclass=NullPool)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)
    yield engine
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
    await engine.dispose()


@pytest_asyncio.fixture
async def session_factory(pg_engine):
    """Provides an async session factory for tests."""
    return async_sessionmaker(pg_engine, class_=AsyncSession, expire_on_commit=False)


@pytest_asyncio.fixture
async def storage_engine(session_factory):
    """Provides a PostgresCallStorageEngine configured with the test session factory."""
    return PostgresCallStorageEngine(session_factory=session_factory)


@pytest.mark.asyncio
async def test_01_first_connected_call_starts_at_one(storage_engine, session_factory):
    """1. Counter starts at 1 for the first connected call."""
    caller_hash = "hash_test_user_01"
    ist_date = "2026-11-03"
    session_id = f"sess_{uuid.uuid4().hex[:8]}"

    allowed, count, status = await storage_engine.atomic_check_and_register_connected(
        session_id=session_id,
        caller_hash=caller_hash,
        caller_masked="+91 98*** **001",
        ist_date=ist_date,
        channel="telephony",
    )

    assert allowed is True
    assert count == 1
    assert status == "connected"

    # Verify directly in database
    db_count = await storage_engine.get_daily_connected_count(caller_hash, ist_date)
    assert db_count == 1


@pytest.mark.asyncio
async def test_02_second_and_third_connected_calls_accepted(storage_engine):
    """2. Second and third connected calls are accepted."""
    caller_hash = "hash_test_user_02"
    ist_date = "2026-11-03"

    # Call 1
    allowed1, count1, status1 = await storage_engine.atomic_check_and_register_connected(
        session_id=f"sess_{uuid.uuid4().hex[:8]}",
        caller_hash=caller_hash,
        ist_date=ist_date,
    )
    assert allowed1 is True and count1 == 1

    # Call 2
    allowed2, count2, status2 = await storage_engine.atomic_check_and_register_connected(
        session_id=f"sess_{uuid.uuid4().hex[:8]}",
        caller_hash=caller_hash,
        ist_date=ist_date,
    )
    assert allowed2 is True and count2 == 2 and status2 == "connected"

    # Call 3
    allowed3, count3, status3 = await storage_engine.atomic_check_and_register_connected(
        session_id=f"sess_{uuid.uuid4().hex[:8]}",
        caller_hash=caller_hash,
        ist_date=ist_date,
    )
    assert allowed3 is True and count3 == 3 and status3 == "connected"

    db_count = await storage_engine.get_daily_connected_count(caller_hash, ist_date)
    assert db_count == 3


@pytest.mark.asyncio
async def test_03_fourth_call_rejected(storage_engine):
    """3. Fourth call from the same number is rejected."""
    caller_hash = "hash_test_user_03"
    ist_date = "2026-11-03"

    for i in range(1, 4):
        allowed, count, _ = await storage_engine.atomic_check_and_register_connected(
            session_id=f"sess_{uuid.uuid4().hex[:8]}",
            caller_hash=caller_hash,
            ist_date=ist_date,
        )
        assert allowed is True and count == i

    # Fourth call attempt
    sess_id_4 = f"sess_{uuid.uuid4().hex[:8]}"
    allowed4, count4, status4 = await storage_engine.atomic_check_and_register_connected(
        session_id=sess_id_4,
        caller_hash=caller_hash,
        ist_date=ist_date,
    )
    assert allowed4 is False
    assert count4 == 3
    assert status4 == "rejected_daily_limit"

    # Verify counter in database did NOT increment beyond 3
    db_count = await storage_engine.get_daily_connected_count(caller_hash, ist_date)
    assert db_count == 3


@pytest.mark.asyncio
async def test_04_failed_calls_do_not_consume_slot(storage_engine):
    """4. Failed or unanswered calls do not consume a slot."""
    caller_hash = "hash_test_user_04"
    ist_date = "2026-11-03"
    unanswered_sess = f"sess_{uuid.uuid4().hex[:8]}"

    # Caller attempts call, records incoming attempt (initiated)
    ok = await storage_engine.record_incoming_attempt(
        session_id=unanswered_sess,
        ist_date=ist_date,
        caller_hash=caller_hash,
    )
    assert ok is True

    # Call disconnects before ever connecting (failed / unanswered)
    # Note: atomic_check_and_register_connected was NEVER called for this attempt
    db_count = await storage_engine.get_daily_connected_count(caller_hash, ist_date)
    assert db_count == 0  # 0 slots consumed

    # Next call can still connect as call 1 of 3
    allowed, count, _ = await storage_engine.atomic_check_and_register_connected(
        session_id=f"sess_{uuid.uuid4().hex[:8]}",
        caller_hash=caller_hash,
        ist_date=ist_date,
    )
    assert allowed is True
    assert count == 1


@pytest.mark.asyncio
async def test_05_duplicate_connection_events_do_not_increment_twice(storage_engine):
    """5. Duplicate connection events/webhooks do not increment twice (idempotency)."""
    caller_hash = "hash_test_user_05"
    ist_date = "2026-11-03"
    sess_id = f"sess_{uuid.uuid4().hex[:8]}"

    # First event
    allowed1, count1, status1 = await storage_engine.atomic_check_and_register_connected(
        session_id=sess_id,
        caller_hash=caller_hash,
        ist_date=ist_date,
    )
    assert allowed1 is True and count1 == 1 and status1 == "connected"

    # Duplicate webhook for same session
    allowed2, count2, status2 = await storage_engine.atomic_check_and_register_connected(
        session_id=sess_id,
        caller_hash=caller_hash,
        ist_date=ist_date,
    )
    assert allowed2 is True
    assert count2 == 1
    assert status2 == "already_connected"

    db_count = await storage_engine.get_daily_connected_count(caller_hash, ist_date)
    assert db_count == 1


@pytest.mark.asyncio
async def test_06_concurrent_requests_cannot_exceed_limit(storage_engine):
    """
    6. Two or more concurrent requests cannot exceed 3.
    Launches 10 simultaneous connection attempts at the exact same millisecond.
    Verifies exactly 3 succeed, exactly 7 are rejected, and DB counter is exactly 3.
    """
    caller_hash = "hash_test_concurrency_user"
    ist_date = "2026-11-03"

    async def _try_connect(idx: int):
        return await storage_engine.atomic_check_and_register_connected(
            session_id=f"concurrent_sess_{idx}_{uuid.uuid4().hex[:6]}",
            caller_hash=caller_hash,
            ist_date=ist_date,
        )

    # Launch 10 simultaneous requests
    results = await asyncio.gather(*[_try_connect(i) for i in range(10)])

    allowed_results = [r for r in results if r[0] is True]
    rejected_results = [r for r in results if r[0] is False]

    assert len(allowed_results) == 3, f"Expected exactly 3 allowed calls, got {len(allowed_results)}"
    assert len(rejected_results) == 7, f"Expected exactly 7 rejected calls, got {len(rejected_results)}"

    # Database counter MUST be strictly 3, never 4 or higher
    db_count = await storage_engine.get_daily_connected_count(caller_hash, ist_date)
    assert db_count == 3


@pytest.mark.asyncio
async def test_07_ist_date_boundary_resets_counter(storage_engine):
    """7. IST date boundary resets the counter correctly."""
    caller_hash = "hash_test_user_07"
    date_day1 = "2026-11-03"
    date_day2 = "2026-11-04"

    # Max out Day 1 (3 calls)
    for _ in range(3):
        allowed, _, _ = await storage_engine.atomic_check_and_register_connected(
            session_id=f"sess_{uuid.uuid4().hex[:8]}",
            caller_hash=caller_hash,
            ist_date=date_day1,
        )
        assert allowed is True

    # 4th call on Day 1 is rejected
    allowed_d1_4, _, _ = await storage_engine.atomic_check_and_register_connected(
        session_id=f"sess_{uuid.uuid4().hex[:8]}",
        caller_hash=caller_hash,
        ist_date=date_day1,
    )
    assert allowed_d1_4 is False

    # Day 2 arrives: first call resets counter to 1
    allowed_d2_1, count_d2_1, status_d2_1 = await storage_engine.atomic_check_and_register_connected(
        session_id=f"sess_{uuid.uuid4().hex[:8]}",
        caller_hash=caller_hash,
        ist_date=date_day2,
    )
    assert allowed_d2_1 is True
    assert count_d2_1 == 1
    assert status_d2_1 == "connected"

    # Verify both dates exist independently in database
    cnt_d1 = await storage_engine.get_daily_connected_count(caller_hash, date_day1)
    cnt_d2 = await storage_engine.get_daily_connected_count(caller_hash, date_day2)
    assert cnt_d1 == 3
    assert cnt_d2 == 1


@pytest.mark.asyncio
async def test_08_browser_sessions_do_not_consume_telephony_limits(storage_engine, session_factory):
    """8. Browser sessions do not use synthetic phone numbers or consume telephony limits."""
    sess_id_browser = f"browser_{uuid.uuid4().hex[:8]}"

    # Connect browser session
    allowed, count, status = await storage_engine.atomic_check_and_register_connected(
        session_id=sess_id_browser,
        channel="browser",
        ist_date="2026-11-03",
        caller_hash=None,
        caller_masked=None,
    )

    assert allowed is True
    assert count == 0
    assert status == "connected"

    # Verify CallSession record in database has NULL caller_hash
    async with session_factory() as session:
        stmt = select(CallSession).where(CallSession.session_id == sess_id_browser)
        res = await session.execute(stmt)
        cs = res.scalar_one()
        assert cs.channel == "browser"
        assert cs.caller_hash is None
        assert cs.caller_masked is None
        assert cs.status == "connected"


@pytest.mark.asyncio
async def test_09_place_alias_language_uniqueness(session_factory):
    """9. PlaceAlias supports the same alias in different languages."""
    async with session_factory() as session:
        place_id = f"test_place_{uuid.uuid4().hex[:6]}"
        place = Place(
            place_id=place_id,
            canonical_name=f"Test Hub {place_id}",
            display_name_en="Test Hub",
            display_name_mr="टेस्ट हब",
            display_name_hi="टेस्ट हब",
            category="terminal",
        )
        session.add(place)
        await session.commit()

        # Add alias 'CBS' in English
        alias_en = PlaceAlias(place_id=place_id, alias="CBS", language="en")
        session.add(alias_en)
        await session.commit()

        # Add same alias 'CBS' in Marathi -> SHOULD SUCCEED with (place_id, alias, language)
        alias_mr = PlaceAlias(place_id=place_id, alias="CBS", language="mr")
        session.add(alias_mr)
        await session.commit()

        # Add duplicate in same language -> MUST FAIL
        alias_en_dup = PlaceAlias(place_id=place_id, alias="CBS", language="en")
        session.add(alias_en_dup)
        with pytest.raises(IntegrityError):
            await session.commit()
        await session.rollback()


@pytest.mark.asyncio
async def test_10_check_constraint_rejects_out_of_bounds_values(session_factory):
    """10. CheckConstraint rejects values below 0 or above 3 in PostgreSQL."""
    async with session_factory() as session:
        # Test inserting connected_count = 4 (above max 3)
        counter_invalid_high = DailyCallCounter(
            caller_hash="hash_check_violation_high",
            ist_date="2026-11-03",
            connected_count=4,
        )
        session.add(counter_invalid_high)
        with pytest.raises(IntegrityError) as exc_info:
            await session.commit()
        assert "chk_connected_count_max_limit" in str(exc_info.value).lower()
        await session.rollback()

        # Test inserting connected_count = -1 (below min 0)
        counter_invalid_low = DailyCallCounter(
            caller_hash="hash_check_violation_low",
            ist_date="2026-11-03",
            connected_count=-1,
        )
        session.add(counter_invalid_low)
        with pytest.raises(IntegrityError) as exc_info:
            await session.commit()
        assert "chk_connected_count_max_limit" in str(exc_info.value).lower()
        await session.rollback()
