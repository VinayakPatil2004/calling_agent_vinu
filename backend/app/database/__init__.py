"""
CityLinc Database Package.
Exports SQLAlchemy Base, AsyncSession factories, and connection helpers.
"""
from backend.app.database.base import Base
from backend.app.database.session import (
    get_async_engine,
    get_async_session,
    get_async_session_factory,
    get_db_session,
    clean_postgres_url,
    dispose_engine,
)
from backend.app.database.call_storage_postgres import (
    PostgresCallStorageEngine,
    postgres_call_storage,
)
# Ensure all models are registered in Base.metadata
import backend.app.models

__all__ = [
    "Base",
    "get_async_engine",
    "get_async_session",
    "get_async_session_factory",
    "get_db_session",
    "clean_postgres_url",
    "dispose_engine",
    "PostgresCallStorageEngine",
    "postgres_call_storage",
]
