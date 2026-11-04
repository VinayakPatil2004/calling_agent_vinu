"""
Phase 3 Unit Tests:
SQLAlchemy 2.x Declarative ORM Models, Constraints, Relationships, and Metadata Registration.
READ-ONLY: Does not execute DDL or DML against Supabase.
"""
import pytest
from sqlalchemy import DateTime, inspect
from backend.app.database.base import Base
import backend.app.models as models
from backend.app.models.transit import (
    Station,
    Route,
    RouteStop,
    TimetableTrip,
    StopAlias,
    Place,
    PlaceAlias,
)
from backend.app.models.fare import (
    FareRule,
    BusPassProduct,
)
from backend.app.models.call import (
    DailyCallCounter,
    CallSession,
    CallTurn,
    CallEvent,
    IntentLog,
    SystemError,
)


EXPECTED_TABLES = {
    "stations",
    "routes",
    "route_stops",
    "timetable_trips",
    "stop_aliases",
    "places",
    "place_aliases",
    "fare_rules",
    "bus_pass_products",
    "daily_call_counters",
    "call_sessions",
    "call_turns",
    "call_events",
    "intent_logs",
    "system_errors",
}


def test_all_expected_tables_registered_in_metadata():
    """Verify all 15 expected tables are registered in central Base.metadata."""
    registered = set(Base.metadata.tables.keys())
    assert EXPECTED_TABLES.issubset(registered), f"Missing tables: {EXPECTED_TABLES - registered}"
    assert len(registered) == 15


def test_primary_keys_defined():
    """Verify primary keys are correctly defined on all models."""
    tables = Base.metadata.tables

    assert [c.name for c in tables["stations"].primary_key] == ["station_id"]
    assert [c.name for c in tables["routes"].primary_key] == ["route_id"]
    assert [c.name for c in tables["route_stops"].primary_key] == ["route_part_id"]
    assert [c.name for c in tables["timetable_trips"].primary_key] == ["trip_id"]
    assert [c.name for c in tables["stop_aliases"].primary_key] == ["alias_id"]
    assert [c.name for c in tables["places"].primary_key] == ["place_id"]
    assert [c.name for c in tables["place_aliases"].primary_key] == ["alias_id"]
    assert [c.name for c in tables["fare_rules"].primary_key] == ["rule_id"]
    assert [c.name for c in tables["bus_pass_products"].primary_key] == ["product_id"]
    assert sorted([c.name for c in tables["daily_call_counters"].primary_key]) == ["caller_hash", "ist_date"]
    assert [c.name for c in tables["call_sessions"].primary_key] == ["session_id"]
    assert [c.name for c in tables["call_turns"].primary_key] == ["turn_id"]
    assert [c.name for c in tables["call_events"].primary_key] == ["event_id"]
    assert [c.name for c in tables["intent_logs"].primary_key] == ["log_id"]
    assert [c.name for c in tables["system_errors"].primary_key] == ["error_id"]


def test_foreign_keys_and_ondelete_actions():
    """Verify all foreign keys point to correct targets and have safe ondelete rules."""
    tables = Base.metadata.tables

    # route_stops -> routes (CASCADE), stations (CASCADE)
    rs_fks = {fk.target_fullname: fk.ondelete for fk in tables["route_stops"].foreign_keys}
    assert "routes.route_id" in rs_fks and rs_fks["routes.route_id"] == "CASCADE"
    assert "stations.station_id" in rs_fks and rs_fks["stations.station_id"] == "CASCADE"

    # timetable_trips -> routes (CASCADE)
    tt_fks = {fk.target_fullname: fk.ondelete for fk in tables["timetable_trips"].foreign_keys}
    assert "routes.route_id" in tt_fks and tt_fks["routes.route_id"] == "CASCADE"

    # stop_aliases -> stations (CASCADE)
    sa_fks = {fk.target_fullname: fk.ondelete for fk in tables["stop_aliases"].foreign_keys}
    assert "stations.station_id" in sa_fks and sa_fks["stations.station_id"] == "CASCADE"

    # place_aliases -> places (CASCADE)
    pa_fks = {fk.target_fullname: fk.ondelete for fk in tables["place_aliases"].foreign_keys}
    assert "places.place_id" in pa_fks and pa_fks["places.place_id"] == "CASCADE"

    # call_turns, call_events, intent_logs -> call_sessions (CASCADE)
    for tbl_name in ["call_turns", "call_events", "intent_logs"]:
        tbl_fks = {fk.target_fullname: fk.ondelete for fk in tables[tbl_name].foreign_keys}
        assert "call_sessions.session_id" in tbl_fks and tbl_fks["call_sessions.session_id"] == "CASCADE"

    # system_errors -> call_sessions (SET NULL so errors persist even if session purged)
    se_fks = {fk.target_fullname: fk.ondelete for fk in tables["system_errors"].foreign_keys}
    assert "call_sessions.session_id" in se_fks and se_fks["call_sessions.session_id"] == "SET NULL"


def test_unique_constraints_defined():
    """Verify uniqueness constraints prevent invalid duplicate entries."""
    tables = Base.metadata.tables

    # route_stops: (route_id, sequence_no) unique
    rs_uqs = [c.name for c in tables["route_stops"].constraints if hasattr(c, "columns") and len(c.columns) > 1]
    assert "uq_route_stops_route_sequence" in rs_uqs

    # call_turns: (session_id, turn_number) unique
    ct_uqs = [c.name for c in tables["call_turns"].constraints if hasattr(c, "columns") and len(c.columns) > 1]
    assert "uq_call_turns_session_turn" in ct_uqs

    # fare_rules: (tariff_version, stage_number) unique
    fr_uqs = [c.name for c in tables["fare_rules"].constraints if hasattr(c, "columns") and len(c.columns) > 1]
    assert "uq_fare_rules_version_stage" in fr_uqs

    # bus_pass_products: (pass_type, duration_days) unique
    bp_uqs = [c.name for c in tables["bus_pass_products"].constraints if hasattr(c, "columns") and len(c.columns) > 1]
    assert "uq_bus_pass_type_duration" in bp_uqs

    # place_aliases: (place_id, alias, language) unique
    pa_uqs = [c.name for c in tables["place_aliases"].constraints if hasattr(c, "columns") and len(c.columns) > 1]
    assert "uq_place_aliases_place_alias_lang" in pa_uqs

    # stop_aliases: (station_id, alias, language) unique
    sa_uqs = [c.name for c in tables["stop_aliases"].constraints if hasattr(c, "columns") and len(c.columns) > 1]
    assert "uq_stop_aliases_station_alias_lang" in sa_uqs

    # daily_call_counters: check constraint for 0 <= connected_count <= 3
    chk_names = [c.name for c in tables["daily_call_counters"].constraints if hasattr(c, "sqltext")]
    assert "chk_connected_count_max_limit" in chk_names


def test_timezone_aware_timestamps():
    """Verify all DateTime columns have timezone=True."""
    for table_name, table in Base.metadata.tables.items():
        for column in table.columns:
            if isinstance(column.type, DateTime):
                assert column.type.timezone is True, f"Column {table_name}.{column.name} is DateTime without timezone=True"


def test_browser_telephony_isolation_schema():
    """Verify call_sessions schema separates browser sessions from telephony without synthetic phones."""
    cs_table = Base.metadata.tables["call_sessions"]

    channel_col = cs_table.columns["channel"]
    caller_hash_col = cs_table.columns["caller_hash"]
    caller_masked_col = cs_table.columns["caller_masked"]

    # Channel is required (defaults to 'browser')
    assert channel_col.nullable is False

    # Caller hash and masked are NULLABLE so browser sessions never generate or store synthetic phone numbers
    assert caller_hash_col.nullable is True
    assert caller_masked_col.nullable is True


def test_relationships_and_back_populates():
    """Verify SQLAlchemy relationship mappings are bidirectionally configured."""
    insp_station = inspect(Station)
    assert "route_stops" in insp_station.relationships
    assert "aliases" in insp_station.relationships

    insp_route = inspect(Route)
    assert "route_stops" in insp_route.relationships
    assert "trips" in insp_route.relationships

    insp_session = inspect(CallSession)
    assert "turns" in insp_session.relationships
    assert "events" in insp_session.relationships
    assert "intent_logs" in insp_session.relationships
    assert "system_errors" in insp_session.relationships

