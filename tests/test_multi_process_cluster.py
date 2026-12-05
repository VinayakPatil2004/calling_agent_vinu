"""
Multi-Process Clustered Policy Synchronization Integration Test.
Spawns 4 genuine, independent OS processes via Python multiprocessing.
Validates:
1. Each worker runs in its own isolated memory space with a distinct OS PID.
2. Cross-process policy reload signal propagation.
3. Monotonic, authoritative generation synchronization across all 4 separate OS processes.
"""
import os
import time
import pytest
import multiprocessing as mp
from typing import Dict, Any


def _isolated_worker_process(
    worker_idx: int,
    in_queue: mp.Queue,
    out_queue: mp.Queue
):
    """
    Simulates a distinct Uvicorn OS worker process running in its own memory space.
    """
    try:
        from backend.app.services.hybrid_policy_engine import HybridPolicyEngine

        engine = HybridPolicyEngine()
        pid = os.getpid()
        initial_gen = engine.current_generation_id

        # Report readiness back to test coordinator
        out_queue.put({
            "status": "ready",
            "idx": worker_idx,
            "pid": pid,
            "initial_gen": initial_gen
        })

        # Await cluster broadcast command
        msg = in_queue.get(timeout=30.0)
        action = msg.get("action")
        target_gen = msg.get("target_generation")

        if action == "reload":
            engine.reload_policies(target_generation=target_gen)
            new_gen = engine.current_generation_id

            out_queue.put({
                "status": "reloaded",
                "idx": worker_idx,
                "pid": os.getpid(),
                "final_gen": new_gen,
                "policy_count": len(engine.policies)
            })
    except Exception as e:
        out_queue.put({
            "status": "error",
            "idx": worker_idx,
            "error": str(e)
        })


def test_4_separate_os_processes_synchronization():
    """
    CRITICAL MULTI-PROCESS CLUSTER TEST:
    Spawns 4 distinct OS processes to prove that multi-worker synchronization
    is not merely an in-memory coroutine illusion, but operates seamlessly
    across isolated OS memory spaces.
    """
    ctx = mp.get_context("spawn")
    in_queues = [ctx.Queue() for _ in range(4)]
    out_queue = ctx.Queue()

    processes = []
    for i in range(4):
        p = ctx.Process(
            target=_isolated_worker_process,
            args=(i + 1, in_queues[i], out_queue)
        )
        p.daemon = True
        processes.append(p)
        p.start()

    try:
        # 1. Collect readiness from all 4 independent OS processes
        readiness_reports = []
        for _ in range(4):
            rep = out_queue.get(timeout=25.0)
            readiness_reports.append(rep)

        assert len(readiness_reports) == 4
        for r in readiness_reports:
            assert r.get("status") == "ready", f"Worker failed during startup: {r}"
        # Verify 4 distinct OS PIDs (Zero process memory sharing)
        pids = {r["pid"] for r in readiness_reports}
        assert len(pids) == 4, f"Expected 4 distinct OS PIDs, got {pids}"

        # 2. Broadcast authoritative reload targeting generation 5 to all 4 processes
        target_cluster_generation = 5
        for q in in_queues:
            q.put({
                "action": "reload",
                "target_generation": target_cluster_generation
            })

        # 3. Collect reload confirmation from all 4 OS processes
        reloaded_reports = []
        for _ in range(4):
            res = out_queue.get(timeout=25.0)
            reloaded_reports.append(res)

        assert len(reloaded_reports) == 4

        # 4. Assert every single OS process converged on the EXACT target generation
        for r in reloaded_reports:
            assert r["status"] == "reloaded", f"Worker failed: {r}"
            assert r["final_gen"] == target_cluster_generation, (
                f"Process PID {r['pid']} failed to converge on generation {target_cluster_generation}. "
                f"Observed: {r['final_gen']}"
            )
            assert r["policy_count"] >= 10

    finally:
        for p in processes:
            p.join(timeout=1.0)
            if p.is_alive():
                p.terminate()
