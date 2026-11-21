"""
Phase 7 End-to-End Latency Profiler.
Measures P50, P90, P99 response latency across all conversational pipeline stages:
1. Fast-Path Transit Route Graph
2. Timetable Schedule Query
3. Fare Calculation Engine
4. Nearby Stops Location Intelligence
5. Authoritative Tool Calling Router
6. Voice Text Sanitizer
7. Tier 3 Local Semantic Fallback
"""

import sys
import time
import asyncio
from pathlib import Path
from typing import Dict, Any, List

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.app.services.route_engine import route_engine
from backend.app.services.timetable_engine import timetable_engine
from backend.app.services.fare_service import fare_service
from backend.app.services.location_service import location_service
from backend.app.services.transit_tools import execute_transit_tool, clean_text_for_voice
from backend.app.integrations.llm.client import llm_client


def calc_percentiles(durations_ms: List[float]) -> Dict[str, float]:
    s = sorted(durations_ms)
    n = len(s)
    if n == 0:
        return {"p50": 0.0, "p90": 0.0, "p99": 0.0, "min": 0.0, "max": 0.0, "avg": 0.0}

    def p(pct: float) -> float:
        k = (n - 1) * (pct / 100.0)
        f = int(k)
        c = min(f + 1, n - 1)
        return s[f] + (s[c] - s[f]) * (k - f)

    return {
        "p50": float(p(50)),
        "p90": float(p(90)),
        "p99": float(p(99)),
        "min": float(min(s)),
        "max": float(max(s)),
        "avg": float(sum(s) / n),
    }


async def profile_latency(iterations: int = 100) -> Dict[str, Any]:
    print(f"\n=======================================================")
    print(f"  PHASE 7: LATENCY PROFILING (P50 / P90 / P99 over {iterations} samples)")
    print(f"=======================================================")

    stages = {
        "1. Route Graph Query (Fast-Path)": [],
        "2. Timetable Query (Departures)": [],
        "3. Fare Engine (Exact Calculation)": [],
        "4. Nearby Stops (Location IQ)": [],
        "5. Tool Execution Router (Async)": [],
        "6. Voice Text Sanitizer (Regex)": [],
        "7. Tier 3 Local Fallback (Semantic)": []
    }

    # Warmup runs
    route_engine.search_routes("CBS", "Nashik Road")
    timetable_engine.query_route_departures("101")
    fare_service.compute_journey_fare([10.0])
    location_service.search_locations("KBT Circle")
    clean_text_for_voice("**बस मार्ग** १०१")

    for _ in range(iterations):
        # 1. Route Graph
        t0 = time.perf_counter()
        route_engine.search_routes("CBS", "Nashik Road")
        stages["1. Route Graph Query (Fast-Path)"].append((time.perf_counter() - t0) * 1000)

        # 2. Timetable
        t0 = time.perf_counter()
        timetable_engine.query_route_departures("101")
        stages["2. Timetable Query (Departures)"].append((time.perf_counter() - t0) * 1000)

        # 3. Fare Engine
        t0 = time.perf_counter()
        fare_service.compute_journey_fare([13.5], is_child=False)
        stages["3. Fare Engine (Exact Calculation)"].append((time.perf_counter() - t0) * 1000)

        # 4. Nearby Stops
        t0 = time.perf_counter()
        location_service.search_locations("KBT Circle")
        stages["4. Nearby Stops (Location IQ)"].append((time.perf_counter() - t0) * 1000)

        # 5. Tool Router
        t0 = time.perf_counter()
        await execute_transit_tool("calculate_journey_fare", {"origin": "CBS", "destination": "Nashik Road"})
        stages["5. Tool Execution Router (Async)"].append((time.perf_counter() - t0) * 1000)

        # 6. Voice Sanitizer
        t0 = time.perf_counter()
        clean_text_for_voice("## **सिटीलिंक बस माहिती** [तपशील](http://bus): मार्ग १०१, भाडे ₹१५. शुभ प्रवास! 😊")
        stages["6. Voice Text Sanitizer (Regex)"].append((time.perf_counter() - t0) * 1000)

        # 7. Tier 3 Local Fallback
        t0 = time.perf_counter()
        llm_client._local_semantic_fallback("सीबीएस वरून नाशिक रोड", "mr-IN")
        stages["7. Tier 3 Local Fallback (Semantic)"].append((time.perf_counter() - t0) * 1000)

    summary = {}
    print(f"{'Pipeline Stage':<38} | {'P50 (ms)':<9} | {'P90 (ms)':<9} | {'P99 (ms)':<9} | {'Status'}")
    print("-" * 75)

    all_passed = True
    for name, durations in stages.items():
        metrics = calc_percentiles(durations)
        summary[name] = metrics
        # Criteria: P90 must be under 50ms for local components
        passed = metrics["p90"] < 50.0
        if not passed:
            all_passed = False
        status_str = "PASS [OK]" if passed else "WARN [HIGH]"
        print(f"{name:<38} | {metrics['p50']:>7.2f}ms | {metrics['p90']:>7.2f}ms | {metrics['p99']:>7.2f}ms | {status_str}")

    print("=" * 75)
    print(f"Overall Local Pipeline Status: {'CERTIFIED [GREEN]' if all_passed else 'NEEDS ATTENTION'}\n")

    return {
        "summary": summary,
        "all_passed": all_passed
    }


if __name__ == "__main__":
    res = asyncio.run(profile_latency(100))
    if not res["all_passed"]:
        sys.exit(1)
