"""
Fare Rules and Bus Pass Products PostgreSQL Repository for CityLinc Calling Agent.
Provides async queries for:
- Fare rules (32 distance stages, NMC 2023 tariff)
- Bus pass products (Student, Open-Ended, and Fixed Route passes)
- Tariff computation backed by PostgreSQL records
"""
import logging
import math
from typing import List, Optional, Dict, Any, Tuple
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.database.session import get_async_session_factory
from backend.app.models.fare import FareRule, BusPassProduct

logger = logging.getLogger("citylinc.repository.fare")


class PostgresFareRepository:
    """Async repository for querying CityLinc fare rules and pass products."""

    def __init__(self, session_factory=None):
        self._session_factory = session_factory
        self._cached_slabs: Optional[List[Tuple[float, int, int]]] = None

    def _get_factory(self):
        if self._session_factory is not None:
            return self._session_factory
        return get_async_session_factory()

    async def get_fare_rules(
        self,
        tariff_version: str = "2023-01-01",
        session: Optional[AsyncSession] = None
    ) -> List[FareRule]:
        """Fetches active distance fare stages ordered by stage_number."""
        async def _run(s: AsyncSession) -> List[FareRule]:
            stmt = select(FareRule).where(
                FareRule.tariff_version == tariff_version,
                FareRule.is_active == True  # noqa: E712
            ).order_by(FareRule.stage_number)
            res = await s.execute(stmt)
            return list(res.scalars().all())

        if session is not None:
            return await _run(session)
        async with self._get_factory()() as s:
            return await _run(s)

    async def get_bus_pass_products(
        self,
        active_only: bool = True,
        session: Optional[AsyncSession] = None
    ) -> List[BusPassProduct]:
        """Fetches bus pass products ordered by pass_type and duration_days."""
        async def _run(s: AsyncSession) -> List[BusPassProduct]:
            stmt = select(BusPassProduct)
            if active_only:
                stmt = stmt.where(BusPassProduct.is_active == True)  # noqa: E712
            stmt = stmt.order_by(BusPassProduct.pass_type, BusPassProduct.duration_days)
            res = await s.execute(stmt)
            return list(res.scalars().all())

        if session is not None:
            return await _run(session)
        async with self._get_factory()() as s:
            return await _run(s)

    async def get_bus_passes_dict(
        self,
        session: Optional[AsyncSession] = None
    ) -> Dict[str, Any]:
        """
        Reconstructs the hierarchical bus passes dictionary from Supabase
        matching the structure required by CityLincKnowledge and downstream consumers.
        """
        products = await self.get_bus_pass_products(active_only=True, session=session)
        passes_dict: Dict[str, Dict[str, Any]] = {}

        for p in products:
            ptype = p.pass_type
            if ptype not in passes_dict:
                passes_dict[ptype] = {
                    "name": p.name,
                    "description": p.description or "",
                    "city": p.city,
                    "options": []
                }

            opt: Dict[str, Any] = {"duration_days": p.duration_days}
            if p.amount_inr is not None:
                opt["amount_inr"] = int(p.amount_inr) if p.amount_inr.is_integer() else p.amount_inr
            if p.concession_rule:
                opt["concession"] = p.concession_rule

            passes_dict[ptype]["options"].append(opt)

        logger.info(f"[PostgresFareRepo] Loaded {len(passes_dict)} pass categories with {len(products)} products.")
        return passes_dict

    async def get_tariff_slabs(
        self,
        session: Optional[AsyncSession] = None
    ) -> List[Tuple[float, int, int]]:
        """Returns cached or queried (max_km, adult_fare, child_fare) tuples."""
        if self._cached_slabs is not None:
            return self._cached_slabs

        rules = await self.get_fare_rules(session=session)
        slabs = [(r.max_distance_km, r.adult_fare_inr, r.child_fare_inr) for r in rules]
        if slabs:
            self._cached_slabs = slabs
        return slabs

    async def compute_stage_fare(
        self,
        distance_km: float,
        is_child: bool = False,
        session: Optional[AsyncSession] = None
    ) -> int:
        """
        Computes fare for a single trip based on distance using Supabase fare rules.
        """
        slabs = await self.get_tariff_slabs(session=session)
        d = max(0.1, float(distance_km))

        for max_km, adult_fare, child_fare in slabs:
            if d <= max_km:
                return child_fare if is_child else adult_fare

        # Stage 32 (> 62.0 km): Base 90 INR + Rs 30 per additional 10 km
        extra_km = d - 62.0
        extra_units = math.ceil(extra_km / 10.0)
        adult_fare = 90 + (extra_units * 30)
        child_fare = 45 + (extra_units * 15)
        return child_fare if is_child else adult_fare


# Global singleton repository instance
fare_repository = PostgresFareRepository()
