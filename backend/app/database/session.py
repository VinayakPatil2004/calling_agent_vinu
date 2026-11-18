"""
SQLAlchemy 2.x Async Engine and Session Management for CityLinc.
Configured for asyncpg with Supabase pooler compatibility.
"""
import asyncio
import logging
from contextlib import asynccontextmanager
from typing import AsyncGenerator, Optional
from urllib.parse import urlparse, urlunparse, parse_qsl, urlencode

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from backend.app.core.config import settings

logger = logging.getLogger("citylinc.database")


def clean_postgres_url(raw_url: str, async_driver: bool = True) -> str:
    """
    Normalizes PostgreSQL connection URLs safely:
    1. Converts postgresql:// or postgres:// to postgresql+asyncpg:// (for async).
    2. Safely removes driver-incompatible query parameters such as 'pgbouncer=true'.
    """
    if not raw_url:
        return ""
    parsed = urlparse(raw_url)
    scheme = parsed.scheme
    if async_driver:
        if scheme in ("postgresql", "postgres"):
            scheme = "postgresql+asyncpg"
    else:
        if scheme == "postgres":
            scheme = "postgresql"

    # Filter out unsupported client query parameters
    filtered_query = [(k, v) for k, v in parse_qsl(parsed.query) if k.lower() != "pgbouncer"]
    return urlunparse((
        scheme,
        parsed.netloc,
        parsed.path,
        parsed.params,
        urlencode(filtered_query),
        parsed.fragment
    ))


_async_engine: Optional[AsyncEngine] = None
_async_session_factory: Optional[async_sessionmaker[AsyncSession]] = None
_async_engine_loop: Optional[asyncio.AbstractEventLoop] = None


def get_async_engine() -> AsyncEngine:
    """
    Initializes and returns the singleton AsyncEngine for runtime queries.
    Uses DATABASE_URL configured with transaction pooler safety flags.
    Automatically resets when running across multiple event loops (e.g. TestClient).
    """
    global _async_engine, _async_session_factory, _async_engine_loop
    cur_loop: Optional[asyncio.AbstractEventLoop] = None
    try:
        cur_loop = asyncio.get_running_loop()
    except RuntimeError:
        pass

    if _async_engine is not None:
        if (cur_loop is not None and _async_engine_loop is not None and cur_loop is not _async_engine_loop) or (
            _async_engine_loop is not None and _async_engine_loop.is_closed()
        ):
            _async_engine = None
            _async_session_factory = None
            _async_engine_loop = None

    if _async_engine is None:
        db_url = clean_postgres_url(settings.DATABASE_URL, async_driver=True)
        if not db_url:
            raise ValueError("DATABASE_URL is not configured.")

        connect_args = {}
        # Port 6543 / pooler requires prepared_statement_cache_size=0 for asyncpg in transaction mode
        if ":6543" in db_url or "pooler" in db_url:
            connect_args = {
                "prepared_statement_cache_size": 0,
                "statement_cache_size": 0,
            }

        _async_engine = create_async_engine(
            db_url,
            connect_args=connect_args,
            pool_size=10,
            max_overflow=20,
            pool_timeout=30.0,
            pool_recycle=1800,
            pool_pre_ping=True,
            echo=settings.DEBUG,
        )
        _async_session_factory = async_sessionmaker(
            _async_engine,
            class_=AsyncSession,
            expire_on_commit=False,
        )
        _async_engine_loop = cur_loop
    return _async_engine


def get_async_session_factory() -> async_sessionmaker[AsyncSession]:
    """Returns the async session factory."""
    get_async_engine()
    assert _async_session_factory is not None
    return _async_session_factory


async def dispose_engine() -> None:
    """Disposes the current singleton engine and resets session factories."""
    global _async_engine, _async_session_factory
    if _async_engine is not None:
        await _async_engine.dispose()
        _async_engine = None
        _async_session_factory = None


async def get_async_session() -> AsyncGenerator[AsyncSession, None]:
    """FastAPI dependency for yielding AsyncSession instances."""
    factory = get_async_session_factory()
    async with factory() as session:
        yield session


@asynccontextmanager
async def get_db_session(max_retries: int = 3, retry_delay: float = 0.5) -> AsyncGenerator[AsyncSession, None]:
    """
    Context manager providing an AsyncSession with automatic transaction management,
    transient connection retry handling, and safe rollback on error.
    """
    factory = get_async_session_factory()
    last_err: Optional[Exception] = None

    for attempt in range(1, max_retries + 1):
        try:
            async with factory() as session:
                try:
                    yield session
                    await session.commit()
                except Exception:
                    await session.rollback()
                    raise
            return
        except (ConnectionError, TimeoutError, OSError) as e:
            last_err = e
            logger.warning(
                f"[Database] Transient connection failure on attempt {attempt}/{max_retries}: {e}"
            )
            if attempt < max_retries:
                await asyncio.sleep(retry_delay * attempt)
            else:
                raise
        except Exception:
            raise


async def check_database_health() -> Tuple[bool, Optional[str]]:
    """
    Actively checks PostgreSQL database connectivity by executing a lightweight SELECT 1.
    Returns (True, None) if healthy.
    Returns (False, error_message) if connection fails or tenant pooler is unreachable.
    Does not raise exceptions.
    """
    from sqlalchemy import text
    try:
        engine = get_async_engine()
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
        return True, None
    except Exception as e:
        err_msg = str(e)
        logger.error(f"[DatabaseHealth] Health check failed: {err_msg}")
        return False, err_msg

