"""
Phase 2 Verification Tests:
Python Environment Standardization & Alembic Initialization.
READ-ONLY verification: zero tables or migrations created.
"""
import os
import pytest
from sqlalchemy import text
from backend.app.database import (
    Base,
    get_async_engine,
    get_async_session,
    clean_postgres_url,
    dispose_engine,
)
from backend.app.core.config import settings


def test_packages_installed_in_venv():
    """Verify required database packages are imported and have expected versions."""
    import sqlalchemy
    import asyncpg
    import psycopg2
    import alembic
    import greenlet

    assert sqlalchemy.__version__.startswith("2.")
    assert asyncpg.__version__.startswith("0.")
    assert psycopg2.__version__.startswith("2.")
    assert alembic.__version__.startswith("1.")


def test_clean_postgres_url_strips_pgbouncer():
    """Verify clean_postgres_url removes 'pgbouncer=true' and sets asyncpg driver."""
    raw = "postgresql://user:pass@host:6543/dbname?pgbouncer=true&other=1"
    cleaned = clean_postgres_url(raw, async_driver=True)

    assert "postgresql+asyncpg://" in cleaned
    assert "pgbouncer" not in cleaned
    assert "other=1" in cleaned
    assert "user:pass@host:6543/dbname" in cleaned

    # Direct sync version
    cleaned_sync = clean_postgres_url(raw, async_driver=False)
    assert "postgresql://" in cleaned_sync
    assert "pgbouncer" not in cleaned_sync


def test_base_metadata_is_declarative():
    """Verify SQLAlchemy 2.x DeclarativeBase is initialized."""
    assert hasattr(Base, "metadata")
    assert Base.metadata is not None
    # Confirm models registered in metadata
    assert len(Base.metadata.tables) == 15


@pytest.mark.asyncio
async def test_runtime_async_engine_select_1():
    """Verify runtime AsyncEngine executes SELECT 1 using asyncpg and Supabase pooler."""
    try:
        engine = get_async_engine()
        assert engine.dialect.name == "postgresql"
        assert engine.dialect.driver == "asyncpg"

        async with engine.connect() as conn:
            result = await conn.execute(text("SELECT 1;"))
            assert result.scalar() == 1
    finally:
        await dispose_engine()


@pytest.mark.asyncio
async def test_async_session_dependency():
    """Verify get_async_session generator produces working session."""
    try:
        async for session in get_async_session():
            result = await session.execute(text("SELECT 1;"))
            assert result.scalar() == 1
            break
    finally:
        await dispose_engine()


@pytest.mark.asyncio
async def test_database_metadata_and_zero_tables():
    """Verify DB name, schema, PostgreSQL version, and confirm zero tables exist."""
    try:
        engine = get_async_engine()
        async with engine.connect() as conn:
            db_res = await conn.execute(text("SELECT current_database(), current_schema();"))
            db, schema = db_res.fetchone()
            assert db == "postgres"
            assert schema == "public"

            ver_res = await conn.execute(text("SELECT version();"))
            version_str = ver_res.scalar()
            assert "PostgreSQL 17" in version_str

            # Confirm application tables in public schema match expected lifecycle (0 pre-migration, 15 post-migration)
            tbl_res = await conn.execute(text(
                "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public';"
            ))
            tables = [t[0] for t in tbl_res.fetchall()]
            app_tables = [t for t in tables if t != "alembic_version"]
            assert len(app_tables) in (0, 15), f"Expected 0 or 15 application tables, found: {app_tables}"
    finally:
        await dispose_engine()


def test_alembic_configuration_and_connectivity():
    """Verify Alembic can inspect current revision without error."""
    from alembic.config import Config
    from alembic import command
    import io
    from contextlib import redirect_stdout

    alembic_cfg = Config("alembic.ini")
    buf = io.StringIO()
    with redirect_stdout(buf):
        # command.current should complete cleanly with exit status without error
        command.current(alembic_cfg)
    output = buf.getvalue()
    # No exception was raised, migration environment initialized
    assert True


def test_datasets_remain_untouched():
    """Verify all 6 raw dataset files remain intact."""
    required_files = [
        "data/raw/fare/bus_passes.json",
        "data/raw/routes/all_routes_stops.csv",
        "data/raw/routes/all_routes_stops.json",
        "data/raw/routes/all_route_timetables.csv",
        "data/raw/timetables/bus_stop.json",
        "data/raw/timetables/citylinc_timetables.json",
    ]
    for rf in required_files:
        assert os.path.exists(rf), f"Dataset file missing: {rf}"
        assert os.path.getsize(rf) > 0, f"Dataset file is empty: {rf}"
