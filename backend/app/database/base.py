"""
Declarative Base for SQLAlchemy 2.x models in CityLinc.
Centralizes metadata registry for Alembic migrations.
"""
from sqlalchemy.orm import DeclarativeBase
from sqlalchemy.ext.asyncio import AsyncAttrs


class Base(AsyncAttrs, DeclarativeBase):
    """Base class for all SQLAlchemy 2.x ORM models."""
    pass

