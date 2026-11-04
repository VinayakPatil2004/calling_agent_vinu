import asyncio
import os
import sys
from logging.config import fileConfig
from pathlib import Path

from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import create_async_engine

from alembic import context

# Ensure workspace root is in sys.path
BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

# Import settings and clean_postgres_url helper
from backend.app.core.config import settings
from backend.app.database.session import clean_postgres_url

# Import project's actual SQLAlchemy model Base metadata
from backend.app.database.base import Base
import backend.app.models  # Load all ORM models into Base.metadata

# this is the Alembic Config object, which provides
# access to the values within the .ini file in use.
config = context.config

# Interpret the config file for Python logging.
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

# Set model's MetaData object for 'autogenerate' support
target_metadata = Base.metadata


def get_migration_url() -> str:
    """
    Returns the verified migration URL using Supabase Session Pooler (port 5432)
    or fallback to DATABASE_URL. Strips unsupported client parameters like 'pgbouncer=true'.
    Credentials are read strictly from environment variables.
    """
    raw_url = settings.DIRECT_URL or settings.DATABASE_URL or os.getenv("DIRECT_URL") or os.getenv("DATABASE_URL") or ""
    if not raw_url:
        raise RuntimeError("No migration connection URL configured. Please set DIRECT_URL or DATABASE_URL.")
    return clean_postgres_url(raw_url, async_driver=True)


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode."""
    url = get_migration_url()
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )

    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=target_metadata
    )

    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    """Run migrations in 'online' mode with async SQLAlchemy engine."""
    url = get_migration_url()
    connect_args = {}
    if "pooler" in url or ":5432" in url or ":6543" in url:
        connect_args = {
            "prepared_statement_cache_size": 0,
            "statement_cache_size": 0,
        }

    connectable = create_async_engine(
        url,
        connect_args=connect_args,
        poolclass=pool.NullPool,
    )

    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)

    await connectable.dispose()


def run_migrations_online() -> None:
    """Run migrations in 'online' mode."""
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
