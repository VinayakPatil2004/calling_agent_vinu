"""
Fare & Bus Pass Products SQLAlchemy 2.x ORM Models for CityLinc.
Maps official distance-based tariff stages and verified bus pass products.
"""
from typing import Optional
from sqlalchemy import (
    Integer,
    String,
    Float,
    Boolean,
    Text,
    UniqueConstraint,
    Index,
    DateTime,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column
from backend.app.database.base import Base


class FareRule(Base):
    """
    Distance-based tariff stage.
    Source: data/raw/fare/fare_matrix.pdf & backend/app/services/fare_service.py
    32 verified distance slabs effective 1st January 2023.
    """
    __tablename__ = "fare_rules"
    __table_args__ = (
        UniqueConstraint("tariff_version", "stage_number", name="uq_fare_rules_version_stage"),
        Index("idx_fare_rules_lookup", "tariff_version", "max_distance_km"),
    )

    rule_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tariff_version: Mapped[str] = mapped_column(String(50), nullable=False, default="2023-01-01")
    stage_number: Mapped[int] = mapped_column(Integer, nullable=False)  # 1 through 32
    max_distance_km: Mapped[float] = mapped_column(Float, nullable=False)
    adult_fare_inr: Mapped[int] = mapped_column(Integer, nullable=False)
    child_fare_inr: Mapped[int] = mapped_column(Integer, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    effective_from: Mapped[Optional[DateTime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[DateTime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    def __repr__(self) -> str:
        return f"<FareRule(stage={self.stage_number}, max_km={self.max_distance_km}, adult=₹{self.adult_fare_inr})>"


class BusPassProduct(Base):
    """
    Bus pass product catalogue and tariff options.
    Source: data/raw/fare/bus_passes.json
    Covers Student Pass, Open-Ended Pass, and Fixed Route Pass.
    """
    __tablename__ = "bus_pass_products"
    __table_args__ = (
        UniqueConstraint("pass_type", "duration_days", name="uq_bus_pass_type_duration"),
        Index("idx_bus_pass_lookup", "pass_type", "is_active"),
    )

    product_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    pass_type: Mapped[str] = mapped_column(String(50), nullable=False, index=True)  # open_ended_pass, student_pass, fixed_route_pass
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    city: Mapped[str] = mapped_column(String(100), default="Nashik", nullable=False)
    duration_days: Mapped[int] = mapped_column(Integer, nullable=False)  # 1, 7, 30, 90, 180
    amount_inr: Mapped[Optional[float]] = mapped_column(Float, nullable=True)  # e.g. 110.0, 530.0, 2100.0, 5250.0, 9450.0
    concession_rule: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)  # 'Pay 50 % Concession', 'Pay 20 Days Fare'
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[DateTime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    def __repr__(self) -> str:
        return f"<BusPassProduct(id={self.product_id}, type='{self.pass_type}', days={self.duration_days}, fare={self.amount_inr})>"

