"""
Transit Network PostgreSQL Repository for CityLinc Calling Agent.
Provides async queries and full network catalog loading for:
- Stations (1,187 physical stops)
- Routes (315 bus routes)
- Route Stops (12,909 sequence pairs)
- Timetable Trips (3,547 scheduled trips)
"""
import logging
from typing import List, Optional, Dict, Any, Set
from sqlalchemy import select, or_, func
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.database.session import get_async_session_factory
from backend.app.models.transit import Station, Route, RouteStop, TimetableTrip

logger = logging.getLogger("citylinc.repository.transit")


class PostgresTransitRepository:
    """Async repository for querying CityLinc transit network models."""

    def __init__(self, session_factory=None):
        self._session_factory = session_factory

    def _get_factory(self):
        if self._session_factory is not None:
            return self._session_factory
        return get_async_session_factory()

    async def get_stations(
        self,
        limit: int = 2000,
        offset: int = 0,
        session: Optional[AsyncSession] = None
    ) -> List[Station]:
        """Fetches stations ordered by station_id."""
        async def _run(s: AsyncSession) -> List[Station]:
            stmt = select(Station).order_by(Station.station_id).offset(offset).limit(limit)
            res = await s.execute(stmt)
            return list(res.scalars().all())

        if session is not None:
            return await _run(session)
        async with self._get_factory()() as s:
            return await _run(s)

    async def get_station_by_id(
        self,
        station_id: int,
        session: Optional[AsyncSession] = None
    ) -> Optional[Station]:
        """Fetches a single station by primary key."""
        async def _run(s: AsyncSession) -> Optional[Station]:
            stmt = select(Station).where(Station.station_id == station_id)
            res = await s.execute(stmt)
            return res.scalar_one_or_none()

        if session is not None:
            return await _run(session)
        async with self._get_factory()() as s:
            return await _run(s)

    async def search_stations(
        self,
        query: str,
        limit: int = 20,
        session: Optional[AsyncSession] = None
    ) -> List[Station]:
        """Searches stations by name or display_name (case-insensitive substring match)."""
        async def _run(s: AsyncSession) -> List[Station]:
            pattern = f"%{query.strip()}%"
            stmt = select(Station).where(
                or_(
                    Station.station_name.ilike(pattern),
                    Station.display_name.ilike(pattern)
                )
            ).limit(limit)
            res = await s.execute(stmt)
            return list(res.scalars().all())

        if session is not None:
            return await _run(session)
        async with self._get_factory()() as s:
            return await _run(s)

    async def get_routes(
        self,
        limit: int = 500,
        offset: int = 0,
        session: Optional[AsyncSession] = None
    ) -> List[Route]:
        """Fetches routes ordered by route_id."""
        async def _run(s: AsyncSession) -> List[Route]:
            stmt = select(Route).order_by(Route.route_id).offset(offset).limit(limit)
            res = await s.execute(stmt)
            return list(res.scalars().all())

        if session is not None:
            return await _run(session)
        async with self._get_factory()() as s:
            return await _run(s)

    async def get_route_by_id(
        self,
        route_id: int,
        session: Optional[AsyncSession] = None
    ) -> Optional[Route]:
        """Fetches a route by route_id."""
        async def _run(s: AsyncSession) -> Optional[Route]:
            stmt = select(Route).where(Route.route_id == route_id)
            res = await s.execute(stmt)
            return res.scalar_one_or_none()

        if session is not None:
            return await _run(session)
        async with self._get_factory()() as s:
            return await _run(s)

    async def get_routes_by_number(
        self,
        rno: str,
        session: Optional[AsyncSession] = None
    ) -> List[Route]:
        """Fetches routes matching line number (e.g. '101', '201')."""
        async def _run(s: AsyncSession) -> List[Route]:
            clean_rno = rno.strip().upper()
            stmt = select(Route).where(Route.rno.ilike(clean_rno)).order_by(Route.route_id)
            res = await s.execute(stmt)
            return list(res.scalars().all())

        if session is not None:
            return await _run(session)
        async with self._get_factory()() as s:
            return await _run(s)

    async def get_route_stops(
        self,
        route_id: int,
        session: Optional[AsyncSession] = None
    ) -> List[RouteStop]:
        """Fetches ordered stops for a specific route."""
        async def _run(s: AsyncSession) -> List[RouteStop]:
            stmt = select(RouteStop).where(
                RouteStop.route_id == route_id
            ).order_by(RouteStop.sequence_no)
            res = await s.execute(stmt)
            return list(res.scalars().all())

        if session is not None:
            return await _run(session)
        async with self._get_factory()() as s:
            return await _run(s)

    async def get_timetable_trips(
        self,
        route_id: Optional[int] = None,
        rno: Optional[str] = None,
        session: Optional[AsyncSession] = None
    ) -> List[TimetableTrip]:
        """Fetches timetable scheduled trips optionally filtered by route_id or rno."""
        async def _run(s: AsyncSession) -> List[TimetableTrip]:
            stmt = select(TimetableTrip)
            if route_id is not None:
                stmt = stmt.where(TimetableTrip.route_id == route_id)
            if rno is not None:
                stmt = stmt.where(TimetableTrip.rno.ilike(rno.strip()))
            stmt = stmt.order_by(TimetableTrip.route_id, TimetableTrip.eta)
            res = await s.execute(stmt)
            return list(res.scalars().all())

        if session is not None:
            return await _run(session)
        async with self._get_factory()() as s:
            return await _run(s)

    async def load_transit_catalog(
        self,
        session: Optional[AsyncSession] = None
    ) -> Dict[str, Any]:
        """
        Loads the complete CityLinc transit network from Supabase into memory:
        1,187 stations, 315 routes, 12,909 route_stops, 3,547 timetable trips.
        Reconstructs the exact nested dictionary structure required by CityLincKnowledge.
        """
        async def _run(s: AsyncSession) -> Dict[str, Any]:
            logger.info("[PostgresTransitRepo] Loading complete transit catalog from Supabase...")
            
            # 1. Fetch all stations
            st_res = await s.execute(select(Station))
            stations_map: Dict[int, Dict[str, Any]] = {}
            for st in st_res.scalars().all():
                stations_map[st.station_id] = {
                    "stationid": st.station_id,
                    "stationname": st.station_name,
                    "displayname": st.display_name,
                    "centerlat": st.center_lat,
                    "centerlon": st.center_lon,
                    "stationlat1": st.station_lat1,
                    "stationlong1": st.station_long1,
                    "stationlat2": st.station_lat2,
                    "stationlong2": st.station_long2,
                }

            # 2. Fetch all route_stops ordered by route_id and sequence_no
            rs_res = await s.execute(
                select(RouteStop).order_by(RouteStop.route_id, RouteStop.sequence_no)
            )
            stops_by_route: Dict[int, List[Dict[str, Any]]] = {}
            for rs in rs_res.scalars().all():
                st_info = stations_map.get(rs.station_id, {})
                stop_dict = {
                    "routepartid": rs.route_part_id,
                    "routeid": rs.route_id,
                    "stationid": rs.station_id,
                    "sequenceno": rs.sequence_no,
                    "cumulativedistance": rs.cumulative_distance_km,
                    "stationname": st_info.get("stationname", ""),
                    "displayname": st_info.get("displayname", ""),
                    "centerlat": st_info.get("centerlat"),
                    "centerlon": st_info.get("centerlon"),
                    "stationlat1": st_info.get("stationlat1"),
                    "stationlong1": st_info.get("stationlong1"),
                    "stationlat2": st_info.get("stationlat2"),
                    "stationlong2": st_info.get("stationlong2"),
                }
                if rs.route_id not in stops_by_route:
                    stops_by_route[rs.route_id] = []
                stops_by_route[rs.route_id].append(stop_dict)

            # 3. Fetch all timetable trips
            tt_res = await s.execute(
                select(TimetableTrip).order_by(TimetableTrip.route_id, TimetableTrip.eta)
            )
            trips_by_route: Dict[int, List[Dict[str, Any]]] = {}
            all_trips: List[Dict[str, Any]] = []
            for tt in tt_res.scalars().all():
                trip_dict = {
                    "tripid": tt.trip_id,
                    "routeid": tt.route_id,
                    "rno": tt.rno,
                    "tripstatus": tt.trip_status,
                    "starttripstation": tt.start_trip_station,
                    "endtripstation": tt.end_trip_station,
                    "firststopname": tt.first_stop_name,
                    "vehicleno": tt.vehicle_no,
                    "eta": tt.eta,
                    "arrivalatdestination": tt.arrival_at_destination,
                    "stationfare": tt.station_fare,
                }
                if tt.route_id not in trips_by_route:
                    trips_by_route[tt.route_id] = []
                trips_by_route[tt.route_id].append(trip_dict)
                all_trips.append(trip_dict)

            # 4. Fetch all routes and assemble complete route records
            rt_res = await s.execute(select(Route).order_by(Route.route_id))
            assembled_routes: List[Dict[str, Any]] = []
            for rt in rt_res.scalars().all():
                r_dict = {
                    "routeid": rt.route_id,
                    "rno": rt.rno,
                    "routeno": rt.route_no,
                    "routename": rt.route_name,
                    "routenamewb": rt.route_name_wb,
                    "displayfullroutename": rt.display_full_route_name,
                    "routetype": rt.route_type,
                    "fromstationid": rt.from_station_id,
                    "tostationid": rt.to_station_id,
                    "stops": stops_by_route.get(rt.route_id, []),
                    "timetable": trips_by_route.get(rt.route_id, []),
                }
                assembled_routes.append(r_dict)

            logger.info(
                f"[PostgresTransitRepo] Catalog loaded successfully: "
                f"{len(stations_map)} stations, {len(assembled_routes)} routes, "
                f"{sum(len(r['stops']) for r in assembled_routes)} stops, {len(all_trips)} trips."
            )
            return {
                "stations": list(stations_map.values()),
                "stations_by_id": stations_map,
                "routes": assembled_routes,
                "timetables": all_trips,
            }

        if session is not None:
            return await _run(session)
        async with self._get_factory()() as s:
            return await _run(s)


# Global singleton repository instance
transit_repository = PostgresTransitRepository()
