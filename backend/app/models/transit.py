"""
Transit Network SQLAlchemy 2.x ORM Models for CityLinc.
Maps GTFS/CityLinc stations, routes, route_stops, timetables, places, and aliases.
"""
from typing import List, Optional
from sqlalchemy import (
    Column,
    Integer,
    String,
    Float,
    Boolean,
    ForeignKey,
    UniqueConstraint,
    Index,
    DateTime,
    func,
)
from sqlalchemy.orm import relationship, Mapped, mapped_column
from backend.app.database.base import Base


class Station(Base):
    """
    Physical bus station / stop in CityLinc network.
    Source: data/raw/routes/all_routes_stops.csv & all_routes_stops.json
    """
    __tablename__ = "stations"

    station_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    station_name: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    display_station_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    display_name: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    center_lat: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    center_lon: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    station_lat1: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    station_long1: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    station_lat2: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    station_long2: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    created_at: Mapped[DateTime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    # Relationships
    route_stops: Mapped[List["RouteStop"]] = relationship(
        "RouteStop", back_populates="station", cascade="all, delete-orphan"
    )
    aliases: Mapped[List["StopAlias"]] = relationship(
        "StopAlias", back_populates="station", cascade="all, delete-orphan"
    )

    def __repr__(self) -> str:
        return f"<Station(id={self.station_id}, name='{self.display_name}')>"


class Route(Base):
    """
    Transit bus route.
    Source: data/raw/routes/all_routes_stops.csv & all_routes_stops.json
    """
    __tablename__ = "routes"

    route_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    route_no: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    rno: Mapped[str] = mapped_column(String(50), nullable=False, index=True)
    route_name: Mapped[str] = mapped_column(String(500), nullable=False)
    route_name_wb: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    display_full_route_name: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    from_station_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("stations.station_id", ondelete="SET NULL"), nullable=True, index=True
    )
    to_station_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("stations.station_id", ondelete="SET NULL"), nullable=True, index=True
    )
    route_type: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)  # Up, Down, Circular
    stop_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[DateTime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    # Relationships
    from_station: Mapped[Optional["Station"]] = relationship("Station", foreign_keys=[from_station_id])
    to_station: Mapped[Optional["Station"]] = relationship("Station", foreign_keys=[to_station_id])
    route_stops: Mapped[List["RouteStop"]] = relationship(
        "RouteStop",
        back_populates="route",
        cascade="all, delete-orphan",
        order_by="RouteStop.sequence_no",
    )
    trips: Mapped[List["TimetableTrip"]] = relationship(
        "TimetableTrip", back_populates="route", cascade="all, delete-orphan"
    )

    def __repr__(self) -> str:
        return f"<Route(id={self.route_id}, rno='{self.rno}', name='{self.route_name}')>"


class RouteStop(Base):
    """
    Ordered stop instance along a specific route.
    Source: data/raw/routes/all_routes_stops.csv & all_routes_stops.json
    """
    __tablename__ = "route_stops"
    __table_args__ = (
        UniqueConstraint("route_id", "sequence_no", name="uq_route_stops_route_sequence"),
        Index("idx_route_stops_station_route", "station_id", "route_id"),
    )

    route_part_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    route_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("routes.route_id", ondelete="CASCADE"), nullable=False, index=True
    )
    station_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("stations.station_id", ondelete="CASCADE"), nullable=False, index=True
    )
    sequence_no: Mapped[int] = mapped_column(Integer, nullable=False)
    cumulative_distance_km: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    created_at: Mapped[DateTime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    # Relationships
    route: Mapped["Route"] = relationship("Route", back_populates="route_stops")
    station: Mapped["Station"] = relationship("Station", back_populates="route_stops")

    def __repr__(self) -> str:
        return f"<RouteStop(part={self.route_part_id}, route={self.route_id}, seq={self.sequence_no}, dist={self.cumulative_distance_km})>"


class TimetableTrip(Base):
    """
    Scheduled transit trip with terminal departure ETA and destination arrival.
    Source: data/raw/routes/all_route_timetables.csv

    Note: Intermediate stop-level arrival/departure times are not available in the current
    source datasets. The timetable model therefore stores only the timing information actually
    supplied by the source data. Do not invent or generate intermediate stop timings.
    """
    __tablename__ = "timetable_trips"
    __table_args__ = (
        Index("idx_timetable_trips_route_eta", "route_id", "eta"),
    )

    trip_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    route_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("routes.route_id", ondelete="CASCADE"), nullable=False, index=True
    )
    rno: Mapped[str] = mapped_column(String(50), nullable=False, index=True)
    trip_status: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    start_trip_station: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    end_trip_station: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    first_stop_name: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    vehicle_no: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    eta: Mapped[str] = mapped_column(String(20), nullable=False, index=True)  # HH:MM departure
    arrival_at_destination: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)  # HH:MM
    station_fare: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    created_at: Mapped[DateTime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    # Relationships
    route: Mapped["Route"] = relationship("Route", back_populates="trips")

    def __repr__(self) -> str:
        return f"<TimetableTrip(id={self.trip_id}, rno='{self.rno}', eta='{self.eta}', dest='{self.arrival_at_destination}')>"


class StopAlias(Base):
    """
    Phonetic, multilingual, and common STT variation aliases for stations.
    Source: backend/app/services/location_service.py
    """
    __tablename__ = "stop_aliases"
    __table_args__ = (
        UniqueConstraint("station_id", "alias", "language", name="uq_stop_aliases_station_alias_lang"),
        Index("idx_stop_aliases_alias_lang", "alias", "language"),
    )

    alias_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    station_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("stations.station_id", ondelete="CASCADE"), nullable=False, index=True
    )
    alias: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    language: Mapped[str] = mapped_column(String(10), nullable=False, default="mr")  # mr, hi, en
    is_canonical: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    created_at: Mapped[DateTime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    # Relationships
    station: Mapped["Station"] = relationship("Station", back_populates="aliases")

    def __repr__(self) -> str:
        return f"<StopAlias(id={self.alias_id}, station={self.station_id}, alias='{self.alias}', lang='{self.language}')>"


class Place(Base):
    """
    Known localities, major transit hubs, hospitals, and landmarks in Nashik.
    Source: backend/app/services/citylinc_knowledge.py & location_service.py
    """
    __tablename__ = "places"

    place_id: Mapped[str] = mapped_column(String(100), primary_key=True)  # e.g. 'cbs', 'civil_hospital'
    canonical_name: Mapped[str] = mapped_column(String(255), nullable=False, unique=True, index=True)
    display_name_en: Mapped[str] = mapped_column(String(255), nullable=False)
    display_name_mr: Mapped[str] = mapped_column(String(255), nullable=False)
    display_name_hi: Mapped[str] = mapped_column(String(255), nullable=False)
    category: Mapped[str] = mapped_column(
        String(50), nullable=False, default="landmark", index=True
    )  # 'terminal', 'locality', 'hospital', 'landmark'
    primary_station_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("stations.station_id", ondelete="SET NULL"), nullable=True, index=True
    )
    latitude: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    longitude: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    created_at: Mapped[DateTime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    # Relationships
    primary_station: Mapped[Optional["Station"]] = relationship("Station")
    aliases: Mapped[List["PlaceAlias"]] = relationship(
        "PlaceAlias", back_populates="place", cascade="all, delete-orphan"
    )

    def __repr__(self) -> str:
        return f"<Place(id='{self.place_id}', name='{self.canonical_name}', cat='{self.category}')>"


class PlaceAlias(Base):
    """
    Multilingual and colloquial spelling variants for recognized places and hospitals.
    Source: backend/app/services/citylinc_knowledge.py (LOCATION_ALIASES)
    """
    __tablename__ = "place_aliases"
    __table_args__ = (
        UniqueConstraint("place_id", "alias", "language", name="uq_place_aliases_place_alias_lang"),
        Index("idx_place_aliases_alias_lang", "alias", "language"),
    )

    alias_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    place_id: Mapped[str] = mapped_column(
        String(100), ForeignKey("places.place_id", ondelete="CASCADE"), nullable=False, index=True
    )
    alias: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    language: Mapped[str] = mapped_column(String(10), nullable=False, default="mr")  # mr, hi, en
    created_at: Mapped[DateTime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    # Relationships
    place: Mapped["Place"] = relationship("Place", back_populates="aliases")

    def __repr__(self) -> str:
        return f"<PlaceAlias(id={self.alias_id}, place='{self.place_id}', alias='{self.alias}', lang='{self.language}')>"

