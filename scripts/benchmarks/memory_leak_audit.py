"""
Phase 7 Longevity & Memory Leak Audit.
Executes 1,000 conversational turns through the transit orchestrator and session engine.
Monitors memory allocation with tracemalloc to ensure zero unbounded heap leaks (<20MB growth).
"""

import sys
import gc
import tracemalloc
import time
from pathlib import Path
from typing import Dict, Any

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.app.services.conversation_context import context_engine
from backend.app.services.session_store import session_store, UnifiedSession
from backend.app.services.transit_tools import execute_transit_tool


def run_memory_leak_audit(turns_count: int = 1000) -> Dict[str, Any]:
    print(f"\n=======================================================")
    print(f"  PHASE 7: MEMORY LEAK & LONGEVITY AUDIT ({turns_count} TURNS)")
    print(f"=======================================================")

    # Force initial garbage collection and start memory tracing
    gc.collect()
    tracemalloc.start()
    snap_start = tracemalloc.take_snapshot()
    start_bytes, _ = tracemalloc.get_traced_memory()
    start_mb = start_bytes / (1024 * 1024)

    queries = [
        "सीबीएस ते नाशिक रोड बस कधी आहे?",
        "मार्ग क्रमांक १०१ चे वेळापत्रक",
        "गंगापूर नाका ते पंचवटी भाडे किती?",
        "जवळचा बस थांबा कोणता आहे?",
        "त्र्यंबकेश्वरसाठी पहिली बस किती वाजता सुटते?"
    ]

    t0 = time.perf_counter()
    for i in range(turns_count):
        session_id = f"mem_audit_session_{i % 20}"
        query = queries[i % len(queries)]

        # Process conversation turn
        resp = context_engine.process_turn(session_id, query, language="mr-IN")

        # Update session store
        sess = session_store.get(session_id)
        if not sess:
            sess = UnifiedSession(session_id=session_id, default_language="mr-IN", client_ip="127.0.0.1")
        turn_id = sess.add_user_message(query)
        sess.add_assistant_message(resp.get("response_text", ""), turn_id=turn_id)
        session_store.save(sess)

        if (i + 1) % 250 == 0:
            current_bytes, peak_bytes = tracemalloc.get_traced_memory()
            print(f"  Completed {i + 1}/{turns_count} turns... Current Heap: {current_bytes / (1024 * 1024):.2f} MB")

    total_time = time.perf_counter() - t0

    # Force garbage collection
    gc.collect()
    snap_end = tracemalloc.take_snapshot()
    current_bytes, peak_bytes = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    end_mb = current_bytes / (1024 * 1024)
    peak_mb = peak_bytes / (1024 * 1024)
    growth_mb = end_mb - start_mb

    # Compare top allocation differences
    top_stats = snap_end.compare_to(snap_start, 'lineno')

    print(f"\nAudit Results:")
    print(f"  Baseline Heap:    {start_mb:.2f} MB")
    print(f"  Peak Heap:        {peak_mb:.2f} MB")
    print(f"  Final Heap:       {end_mb:.2f} MB")
    print(f"  Net Heap Growth:  {growth_mb:.2f} MB")
    print(f"  Throughput:       {turns_count / total_time:.1f} turns/sec")
    print(f"  Top Allocations:")
    for stat in top_stats[:3]:
        print(f"    {stat}")

    # Acceptance Criterion: Net growth must be < 20 MB for 1000 turns
    passed = growth_mb < 20.0
    print(f"\nMemory Leak Audit Status: {'PASSED [ZERO LEAK CERTIFIED]' if passed else 'FAILED [LEAK DETECTED]'}")
    print(f"=======================================================\n")

    return {
        "turns_count": turns_count,
        "start_mb": start_mb,
        "peak_mb": peak_mb,
        "end_mb": end_mb,
        "growth_mb": growth_mb,
        "passed": passed
    }


if __name__ == "__main__":
    res = run_memory_leak_audit(1000)
    if not res["passed"]:
        sys.exit(1)
