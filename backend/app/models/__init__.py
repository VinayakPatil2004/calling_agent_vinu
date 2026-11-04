"""
SQLAlchemy 2.x ORM Models for CityLinc Multilingual Voice Agent.
Imports and exposes all declarative models for the central metadata registry.
"""
from backend.app.database.base import Base

# Transit Network Models
from backend.app.models.transit import (
    Station,
    Route,
    RouteStop,
    TimetableTrip,
    StopAlias,
    Place,
    PlaceAlias,
)

# Fare & Passes Models
from backend.app.models.fare import (
    FareRule,
    BusPassProduct,
)

# Call Analytics & Observability Models
from backend.app.models.call import (
    DailyCallCounter,
    CallSession,
    CallTurn,
    CallEvent,
    IntentLog,
    SystemError,
)

__all__ = [
    "Base",
    # Transit
    "Station",
    "Route",
    "RouteStop",
    "TimetableTrip",
    "StopAlias",
    "Place",
    "PlaceAlias",
    # Fare & Passes
    "FareRule",
    "BusPassProduct",
    # Call Observability
    "DailyCallCounter",
    "CallSession",
    "CallTurn",
    "CallEvent",
    "IntentLog",
    "SystemError",
]

