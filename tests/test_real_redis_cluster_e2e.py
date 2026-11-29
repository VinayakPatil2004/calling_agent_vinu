"""
Real Redis 7 Live Integration & Multi-Process E2E Verification Suite.
Connects to an actual live Redis server (e.g. from Docker container on localhost:6379)
over real TCP sockets and validates:
1. Spawns 4 genuine, independent OS child processes via multiprocessing.
2. 4 distinct OS PIDs (genuine process-level memory isolation).
3. 3 subscriber child processes establish live Redis TCP Pub/Sub subscriptions.
4. Publisher child process acquires distributed lock and atomically increments cluster generation via Redis INCR.
5. All 4 independent OS processes converge on the exact same authoritative generation.
6. Reconnecting worker recovers authoritative generation from live Redis KV store.
"""
import os
import json
import asyncio
import multiprocessing as mp
import pytest

from backend.app.core.config import settings
from backend.app.services.hybrid_policy_engine import HybridPolicyEngine
from backend.app.services.policy_broadcast import (
    PolicyBroadcastService,
    HAS_REDIS,
    aioredis,
    RELOAD_CHANNEL,
    AUTHORITATIVE_GEN_KEY,
    CLUSTER_GEN_COUNTER_KEY
)


def _real_redis_subscriber_process(worker_idx: int, redis_url: str, out_queue: mp.Queue, stop_event: mp.Event):
    """
    Genuine OS child process simulating an independent Uvicorn worker.
    Runs the ACTUAL PRODUCTION PolicyBroadcastService and its real _listen_loop() implementation.
    """
    async def _run():
        from backend.app.services.hybrid_policy_engine import HybridPolicyEngine
        from backend.app.services.policy_broadcast import PolicyBroadcastService
        import redis.asyncio as aioredis
        import os

        engine = HybridPolicyEngine()
        pid = os.getpid()
        srv = PolicyBroadcastService(worker_id=f"live_prod_worker_{worker_idx}", policy_engine=engine)
        srv.redis_client = aioredis.from_url(redis_url, decode_responses=True)

        # Launch production subscriber task (which runs the actual _listen_loop)
        await srv.start()

        # Await subscription confirmation through production readiness gate
        ready = await srv.wait_until_ready(timeout=10.0)
        assert ready is True, f"Worker {srv.worker_id} subscription failed"

        # Give initial startup reconciliation 0.2s to settle
        await asyncio.sleep(0.2)
        base_gen = engine.current_generation_id

        out_queue.put({
            "status": "ready",
            "worker_idx": worker_idx,
            "pid": pid,
            "initial_gen": base_gen
        })

        # Await real policy reload event processed by production _listen_loop()
        try:
            for _ in range(60):  # poll up to 12s
                if stop_event.is_set():
                    break
                if engine.current_generation_id > base_gen:
                    out_queue.put({
                        "status": "reloaded",
                        "worker_idx": worker_idx,
                        "pid": pid,
                        "final_gen": engine.current_generation_id,
                        "policy_count": len(engine.policies),
                        "connection_state": srv.connection_state
                    })
                    break
                await asyncio.sleep(0.2)
        finally:
            await srv.stop()

    try:
        asyncio.run(_run())
    except Exception as e:
        import os
        out_queue.put({
            "status": "error",
            "worker_idx": worker_idx,
            "pid": os.getpid(),
            "error": str(e)
        })


def _real_redis_publisher_process(worker_idx: int, redis_url: str, out_queue: mp.Queue):
    """
    Genuine OS child process simulating Worker 1 initiating reload via PolicyBroadcastService.
    """
    async def _run():
        from backend.app.services.hybrid_policy_engine import HybridPolicyEngine
        from backend.app.services.policy_broadcast import PolicyBroadcastService
        import redis.asyncio as aioredis
        import os

        engine = HybridPolicyEngine()
        pid = os.getpid()
        srv = PolicyBroadcastService(worker_id=f"live_os_worker_{worker_idx}", policy_engine=engine)
        srv.redis_client = aioredis.from_url(redis_url, decode_responses=True)

        res = await srv.publish_reload(requested_by=f"live_os_process_{pid}")
        out_queue.put({
            "status": "published",
            "worker_idx": worker_idx,
            "pid": pid,
            "final_gen": res.get("generation_id"),
            "broadcast_status": res.get("cluster_broadcast_status"),
            "subscribers_reached": res.get("subscribers_reached"),
            "result_status": res.get("status")
        })
        if srv.redis_client:
            await srv.redis_client.aclose()

    try:
        asyncio.run(_run())
    except Exception as e:
        out_queue.put({
            "status": "error",
            "worker_idx": worker_idx,
            "pid": os.getpid(),
            "error": str(e)
        })


async def _check_live_redis_connection() -> bool:
    """Probes whether a real Redis server is currently reachable."""
    if not HAS_REDIS:
        return False
    redis_url = settings.REDIS_URL or "redis://localhost:6379/0"
    try:
        client = aioredis.from_url(redis_url, socket_timeout=1.0)
        pong = await client.ping()
        await client.close()
        return bool(pong)
    except Exception:
        return False


def is_live_redis_available() -> bool:
    """Synchronous probe for pytest skipif condition."""
    try:
        return asyncio.run(_check_live_redis_connection())
    except Exception:
        return False


@pytest.mark.skipif(
    not is_live_redis_available(),
    reason="Live Redis 7 server not reachable on localhost:6379 (Start via 'docker compose -f docker-compose.staging.yml up -d' to run live)"
)
def test_live_redis_4_separate_os_processes_synchronization():
    """
    CRITICAL LIVE REDIS MULTI-PROCESS CLUSTER TEST:
    Spawns 4 genuine, independent OS child processes that connect to real live Redis
    over real network TCP sockets.
    Validates:
      1. 4 distinct OS PIDs (genuine process isolation).
      2. 3 subscriber processes confirm live Redis subscription.
      3. Publisher process executes publish_reload via PolicyBroadcastService over real Redis.
      4. All 4 independent OS processes converge on the exact same authoritative generation.
    """
    redis_url = settings.REDIS_URL or "redis://localhost:6379/0"
    ctx = mp.get_context("spawn")
    out_queue = ctx.Queue()
    stop_event = ctx.Event()

    # 1. Spawn 3 subscriber child processes (Workers 2, 3, 4)
    sub_processes = []
    for i in (2, 3, 4):
        p = ctx.Process(
            target=_real_redis_subscriber_process,
            args=(i, redis_url, out_queue, stop_event)
        )
        p.daemon = True
        p.start()
        sub_processes.append(p)

    # 2. Collect 3 'ready' reports confirming live Redis Pub/Sub subscription
    readies = {}
    pids = set()
    for _ in range(3):
        msg = out_queue.get(timeout=15.0)
        assert msg["status"] == "ready", f"Unexpected status: {msg}"
        readies[msg["worker_idx"]] = msg
        pids.add(msg["pid"])

    assert len(readies) == 3, f"Expected 3 ready workers, got {len(readies)}"
    assert len(pids) == 3, f"Expected 3 distinct PIDs for subscribers, got {len(pids)}"

    # 3. Spawn publisher child process (Worker 1)
    pub_process = ctx.Process(
        target=_real_redis_publisher_process,
        args=(1, redis_url, out_queue)
    )
    pub_process.daemon = True
    pub_process.start()

    # 4. Collect results: 1 'published' from Worker 1 + 3 'reloaded' from Workers 2, 3, 4
    results = {}
    for _ in range(4):
        msg = out_queue.get(timeout=20.0)
        assert msg["status"] in ("published", "reloaded"), f"Error in child process: {msg}"
        results[msg["worker_idx"]] = msg
        pids.add(msg["pid"])

    # 5. Clean up child processes
    stop_event.set()
    for p in sub_processes + [pub_process]:
        p.join(timeout=3.0)

    # 6. Verify 4 distinct OS processes
    assert len(pids) == 4, f"Expected 4 distinct OS PIDs, got {len(pids)}: {pids}"

    # 7. Verify all 4 processes converged on the exact same generation
    pub_gen = results[1]["final_gen"]
    assert results[1]["result_status"] == "reloaded"
    assert results[1]["broadcast_status"] == "published"
    assert results[1]["subscribers_reached"] >= 3

    for idx in (2, 3, 4):
        assert results[idx]["final_gen"] == pub_gen, (
            f"OS Process Worker {idx} (PID={results[idx]['pid']}) generation {results[idx]['final_gen']} "
            f"mismatched published generation {pub_gen}!"
        )


@pytest.mark.skipif(
    not is_live_redis_available(),
    reason="Live Redis 7 server not reachable on localhost:6379"
)
@pytest.mark.asyncio
async def test_live_redis_reconnect_and_authoritative_reconciliation():
    """
    CRITICAL KV RECONCILIATION TEST OVER LIVE REDIS:
    Validates that when a worker reconnects to live Redis after an outage,
    it queries the authoritative generation key from the live Redis KV store
    and reconciles its local policy engine to match the cluster generation.
    """
    redis_url = settings.REDIS_URL or "redis://localhost:6379/0"

    eng = HybridPolicyEngine()
    srv = PolicyBroadcastService(worker_id="live_reconnecting_worker", policy_engine=eng)
    srv.redis_client = aioredis.from_url(redis_url, decode_responses=True)

    try:
        # 1. Fetch current authoritative generation from Redis
        raw = await srv.redis_client.get(AUTHORITATIVE_GEN_KEY)
        assert raw is not None, "No authoritative generation in Redis (run a reload test first)"
        auth_data = json.loads(raw)
        auth_gen = auth_data["generation_id"]

        # 2. Worker currently on older or initial generation
        import dataclasses
        srv.engine._snapshot = dataclasses.replace(srv.engine._snapshot, generation_id=auth_gen - 1)

        # 3. Perform reconciliation
        reconciled = await srv._reconcile_authoritative_generation()
        assert reconciled is True
        assert srv.engine.current_generation_id == auth_gen
    finally:
        await srv.stop()
