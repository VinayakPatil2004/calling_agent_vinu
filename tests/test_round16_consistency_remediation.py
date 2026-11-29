"""
CityLinc Calling Agent — Round 16 Final Consistency Remediation Test Suite.
Validates:
1. Subscriber ReloadResult Verification (_listen_loop & _reconcile_authoritative_generation)
2. Startup Readiness Ordering (Separating subscription from generation readiness, fail-closed)
3. Strict Uvicorn Worker Count Verification (Sampling full window, detecting 5 workers, rejecting <4 or >4)
4. Authoritative Rollback Failure Recovery (Degradation tracking, unresolved reconciliation, recovery retry)
"""
import os
import json
import pytest
import asyncio
from pathlib import Path
from unittest.mock import patch, MagicMock, AsyncMock

from backend.app.services.hybrid_policy_engine import HybridPolicyEngine, ReloadResult
from backend.app.services.policy_broadcast import (
    PolicyBroadcastService,
    AUTHORITATIVE_GEN_KEY,
    RELOAD_CHANNEL,
    CLUSTER_GEN_COUNTER_KEY
)
from scripts.test_live_docker_redis_cluster import (
    verify_four_worker_convergence,
    sample_live_workers_across_pool
)


# ==============================================================================
# SECTION 1: Subscriber ReloadResult Verification
# ==============================================================================

@pytest.mark.asyncio
async def test_subscriber_event_reload_failure_detected():
    """
    Verifies that when a reload message arrives via Pub/Sub, if engine.reload_policies()
    fails (returns success=False or error), the subscriber detects the failure,
    marks the worker as degraded, retains the error, and does not treat it as success.
    """
    engine = HybridPolicyEngine()
    initial_gen = engine.current_generation_id
    srv = PolicyBroadcastService(worker_id="test_sub_fail_worker", policy_engine=engine)
    srv._is_running = True

    # Failed reload result
    failed_result = ReloadResult(
        len(engine.policies),
        success=False,
        generation_id=initial_gen,
        error="Schema validation failed: policies missing mandatory field"
    )

    class MockPubSub:
        def __init__(self):
            self.delivered = False

        async def get_message(self, ignore_subscribe_messages=True, timeout=1.0):
            if not self.delivered:
                self.delivered = True
                return {
                    "type": "message",
                    "data": json.dumps({
                        "action": "reload",
                        "generation_id": initial_gen + 1,
                        "origin_worker_id": "other_worker",
                        "requested_by": "admin"
                    })
                }
            await asyncio.sleep(0.05)
            srv._is_running = False  # Exit loop after test message
            return None

    class MockRedisClient:
        def pubsub(self):
            ps = MagicMock()
            ps.subscribe = AsyncMock()
            mock_ps = MockPubSub()
            ps.get_message = mock_ps.get_message
            return ps

        async def get(self, key):
            # Authoritative key matches initial_gen so initial reconcile passes
            return json.dumps({"generation_id": initial_gen})

        async def close(self):
            pass

    srv.redis_client = MockRedisClient()

    with patch.object(engine, "reload_policies", return_value=failed_result):
        # Run listen loop for one event
        await srv._listen_loop()

        # Worker must be marked degraded
        assert srv.is_degraded is True
        assert srv.last_error is not None
        assert "Subscriber reload failed" in srv.last_error
        assert srv.engine.current_generation_id == initial_gen


@pytest.mark.asyncio
async def test_reconciliation_reload_failure_returns_false():
    """
    Verifies that when authoritative reconciliation detects cluster_gen > local_gen,
    if engine reload fails, _reconcile_authoritative_generation() strictly returns False,
    marks the worker as degraded, and clears readiness events.
    """
    engine = HybridPolicyEngine()
    initial_gen = engine.current_generation_id
    srv = PolicyBroadcastService(worker_id="test_reconcile_fail_worker", policy_engine=engine)

    mock_redis = AsyncMock()
    mock_redis.get.return_value = json.dumps({"generation_id": initial_gen + 2})
    srv.redis_client = mock_redis

    failed_result = ReloadResult(
        len(engine.policies),
        success=False,
        generation_id=initial_gen,
        error="Corrupt policy JSON on disk"
    )

    with patch.object(engine, "reload_policies", return_value=failed_result):
        success = await srv._reconcile_authoritative_generation(max_retries=2)

        assert success is False
        assert srv.is_degraded is True
        assert "Authoritative reconciliation failed" in srv.last_error
        assert srv._generation_ready_event.is_set() is False
        assert srv._ready_event.is_set() is False


@pytest.mark.asyncio
async def test_subscriber_generation_mismatch_marks_degraded():
    """
    Verifies that if engine.reload_policies() does not advance current_generation_id
    to the target generation, the subscriber detects generation mismatch and marks degraded.
    """
    engine = HybridPolicyEngine()
    initial_gen = engine.current_generation_id
    srv = PolicyBroadcastService(worker_id="test_mismatch_worker", policy_engine=engine)

    mock_redis = AsyncMock()
    # Cluster has generation 10
    mock_redis.get.return_value = json.dumps({"generation_id": 10})
    srv.redis_client = mock_redis

    # Reload succeeds in count but leaves generation at initial_gen (mismatch)
    stale_result = ReloadResult(len(engine.policies), success=True, generation_id=initial_gen)

    with patch.object(engine, "reload_policies", return_value=stale_result):
        success = await srv._reconcile_authoritative_generation(max_retries=1)

        assert success is False
        assert srv.is_degraded is True
        assert srv._generation_ready_event.is_set() is False


@pytest.mark.asyncio
async def test_reconciliation_retry_after_invalid_policy_file():
    """
    Verifies bounded retry with backoff during reconciliation:
    If attempt 1 fails due to transient error / invalid file but attempt 2 succeeds,
    reconciliation recovers, returns True, and sets readiness.
    """
    engine = HybridPolicyEngine()
    initial_gen = engine.current_generation_id
    target_gen = initial_gen + 1
    srv = PolicyBroadcastService(worker_id="test_retry_worker", policy_engine=engine)

    mock_redis = AsyncMock()
    mock_redis.get.return_value = json.dumps({"generation_id": target_gen})
    srv.redis_client = mock_redis

    orig_reload = engine.reload_policies
    attempt_count = 0

    def mock_reload_side_effect(custom_path=None, target_generation=None):
        nonlocal attempt_count
        attempt_count += 1
        if attempt_count == 1:
            return ReloadResult(len(engine.policies), success=False, generation_id=initial_gen, error="Transient IO lock")
        # Attempt 2 succeeds
        return orig_reload(target_generation=target_generation)

    with patch.object(engine, "reload_policies", side_effect=mock_reload_side_effect):
        success = await srv._reconcile_authoritative_generation(max_retries=3)

        assert success is True
        assert attempt_count == 2
        assert srv.is_degraded is False
        assert srv._generation_ready_event.is_set() is True


# ==============================================================================
# SECTION 2: Startup Readiness Ordering
# ==============================================================================

@pytest.mark.asyncio
async def test_startup_ready_only_after_generation_reconciliation():
    """
    Verifies that subscription readiness and generation readiness are separate:
    1. _subscription_ready_event is set when Redis subscribe completes.
    2. _generation_ready_event remains un-set while reconciliation is pending/in-progress.
    3. wait_until_ready() succeeds ONLY after generation reconciliation completes.
    """
    engine = HybridPolicyEngine()
    srv = PolicyBroadcastService(worker_id="test_readiness_ordering_worker", policy_engine=engine)

    assert srv._subscription_ready_event.is_set() is False
    assert srv._generation_ready_event.is_set() is False

    # Simulate subscription established
    srv._subscription_ready_event.set()
    assert await srv.wait_until_subscribed(timeout=0.05) is True

    # But generation readiness is NOT yet complete
    with patch.object(PolicyBroadcastService, "is_configured", True):
        ready = await srv.wait_until_ready(timeout=0.05)
        assert ready is False, "wait_until_ready succeeded before generation reconciliation!"

        # Now simulate successful reconciliation
        srv._generation_ready_event.set()
        ready = await srv.wait_until_ready(timeout=0.05)
        assert ready is True


@pytest.mark.asyncio
async def test_startup_fails_closed_on_reconciliation_failure():
    """
    Verifies that if authoritative reconciliation fails during startup,
    wait_until_ready() returns False and FastAPI lifespan fails closed with RuntimeError.
    """
    from backend.app.main import lifespan
    from fastapi import FastAPI

    app = FastAPI()

    # Configure broadcast service with failing reconciliation
    test_srv = PolicyBroadcastService(worker_id="lifespan_fail_worker")
    test_srv.redis_client = MagicMock()
    test_srv.is_degraded = True
    test_srv.last_error = "Authoritative generation mismatch"

    with patch("backend.app.main.policy_broadcast_service", test_srv), \
         patch.object(PolicyBroadcastService, "is_configured", True), \
         patch.object(test_srv, "start", AsyncMock()), \
         patch.object(test_srv, "wait_until_ready", AsyncMock(return_value=False)), \
         patch.object(test_srv, "stop", AsyncMock()):

        with pytest.raises(RuntimeError) as exc_info:
            async with lifespan(app):
                pass

        assert "Startup Fail-Closed" in str(exc_info.value)
        assert "failed to achieve full readiness" in str(exc_info.value)


@pytest.mark.asyncio
async def test_startup_succeeds_in_standalone_mode_when_redis_disabled():
    """
    Verifies that when Redis is not configured (or standalone mode),
    lifespan initializes smoothly without attempting Redis subscription or raising RuntimeError.
    """
    from backend.app.main import lifespan
    from fastapi import FastAPI

    app = FastAPI()
    test_srv = PolicyBroadcastService(worker_id="standalone_worker")

    with patch("backend.app.main.policy_broadcast_service", test_srv), \
         patch.object(PolicyBroadcastService, "is_configured", False):
        async with lifespan(app):
            pass
        # Lifespan executes and exits without RuntimeError


@pytest.mark.asyncio
async def test_startup_ready_when_generation_matches():
    """
    Verifies that when local generation matches the authoritative key in Redis,
    reconciliation succeeds immediately and sets generation readiness.
    """
    engine = HybridPolicyEngine()
    curr_gen = engine.current_generation_id
    srv = PolicyBroadcastService(worker_id="test_gen_match_worker", policy_engine=engine)

    mock_redis = AsyncMock()
    mock_redis.get.return_value = json.dumps({"generation_id": curr_gen})
    srv.redis_client = mock_redis

    success = await srv._reconcile_authoritative_generation()
    assert success is True
    assert srv._generation_ready_event.is_set() is True
    assert srv.is_degraded is False

    with patch.object(PolicyBroadcastService, "is_configured", True):
        assert await srv.wait_until_ready(timeout=0.05) is True


# ==============================================================================
# SECTION 3: Strict Uvicorn Worker Count Verification
# ==============================================================================

@pytest.mark.asyncio
async def test_live_worker_sampling_detects_five_workers():
    """
    CRITICAL AUDIT TEST:
    Verifies that sampling does NOT exit early upon observing 4 PIDs,
    and reliably catches a 5th worker process responding in the pool.
    verify_four_worker_convergence() strictly rejects 5 workers.
    """
    responses = [
        {"worker_pid": 1001, "generation_id": 5},
        {"worker_pid": 1002, "generation_id": 5},
        {"worker_pid": 1003, "generation_id": 5},
        {"worker_pid": 1004, "generation_id": 5},
        {"worker_pid": 1005, "generation_id": 5},  # Rogue 5th worker!
    ]
    idx = 0

    def mock_fetch():
        nonlocal idx
        item = responses[idx % len(responses)]
        idx += 1
        return item

    worker_map = await sample_live_workers_across_pool(
        mock_fetch,
        min_requests=20,
        sampling_duration=0.1,
        request_interval=0.005
    )

    assert len(worker_map) == 5, f"Expected 5 workers sampled, got: {worker_map}"
    ok, msg = verify_four_worker_convergence(
        worker_pid_map=worker_map,
        target_generation=5,
        auth_redis_generation=5,
        expected_worker_count=4
    )
    assert ok is False
    assert "Observed 5 worker PIDs" in msg
    assert "expected exactly 4" in msg


@pytest.mark.asyncio
async def test_live_worker_sampling_detects_four_workers():
    """Verifies that exactly 4 matching workers are sampled and verified."""
    responses = [
        {"worker_pid": 2001, "generation_id": 6},
        {"worker_pid": 2002, "generation_id": 6},
        {"worker_pid": 2003, "generation_id": 6},
        {"worker_pid": 2004, "generation_id": 6},
    ]
    idx = 0

    def mock_fetch():
        nonlocal idx
        item = responses[idx % len(responses)]
        idx += 1
        return item

    worker_map = await sample_live_workers_across_pool(
        mock_fetch,
        min_requests=20,
        sampling_duration=0.1,
        request_interval=0.005
    )

    assert len(worker_map) == 4
    ok, msg = verify_four_worker_convergence(
        worker_pid_map=worker_map,
        target_generation=6,
        auth_redis_generation=6,
        expected_worker_count=4
    )
    assert ok is True
    assert "All 4 Uvicorn workers" in msg


def test_live_worker_sampling_rejects_three_workers():
    """Fails when only 3 workers respond across the sampling window."""
    worker_map = {3001: 7, 3002: 7, 3003: 7}
    ok, msg = verify_four_worker_convergence(
        worker_pid_map=worker_map,
        target_generation=7,
        auth_redis_generation=7,
        expected_worker_count=4
    )
    assert ok is False
    assert "Observed only 3 unique worker PIDs" in msg


def test_live_worker_sampling_rejects_stale_worker():
    """Fails when 4 workers respond but one is on a stale generation."""
    worker_map = {4001: 8, 4002: 8, 4003: 7, 4004: 8}  # 4003 is stale
    ok, msg = verify_four_worker_convergence(
        worker_pid_map=worker_map,
        target_generation=8,
        auth_redis_generation=8,
        expected_worker_count=4
    )
    assert ok is False
    assert "Stale workers detected" in msg
    assert "4003: 7" in msg


# ==============================================================================
# SECTION 4: Authoritative Rollback Failure Recovery
# ==============================================================================

@pytest.mark.asyncio
async def test_authoritative_rollback_write_failure_marks_degraded():
    """
    CRITICAL RESILIENCE TEST:
    Verifies that when local engine reload fails in publish_reload() AND writing
    the rollback to AUTHORITATIVE_GEN_KEY fails, the service:
    1. Sets cluster_consistency_degraded = True.
    2. Populates unresolved_reconciliation with previous_generation, allocated_generation, and rollback_error.
    3. Health status reports is_healthy = False.
    """
    engine = HybridPolicyEngine()
    initial_gen = engine.current_generation_id
    srv = PolicyBroadcastService(worker_id="rollback_fail_worker", policy_engine=engine)

    class RollbackFailingRedis:
        def lock(self, name, timeout=None, blocking_timeout=None):
            class MockLock:
                async def acquire(self): return True
                async def release(self): pass
            return MockLock()

        async def incr(self, key):
            return initial_gen + 1

        async def set(self, key, val, nx=False):
            if key == CLUSTER_GEN_COUNTER_KEY:
                return True
            if key == AUTHORITATIVE_GEN_KEY:
                # First write (allocated_gen pre-commit) succeeds
                if "reverted_due_to" not in str(val):
                    return True
                # Rollback write (reverting to initial_gen) FAILS!
                raise ConnectionResetError("Redis master network partition during rollback")
            return True

    srv.redis_client = RollbackFailingRedis()

    mock_failed_reload = ReloadResult(len(engine.policies), success=False, generation_id=initial_gen, error="Disk IO corrupt")

    with patch.object(PolicyBroadcastService, "is_configured", True), \
         patch.object(engine, "reload_policies", return_value=mock_failed_reload):

        res = await srv.publish_reload(requested_by="admin_rollback_test")

        assert res["status"] == "failed"
        assert res["cluster_consistency_degraded"] is True
        assert srv.cluster_consistency_degraded is True
        assert srv.unresolved_reconciliation is not None
        assert srv.unresolved_reconciliation["previous_generation"] == initial_gen
        assert srv.unresolved_reconciliation["allocated_generation"] == initial_gen + 1
        assert "Redis master network partition" in srv.unresolved_reconciliation["rollback_error"]

        health = srv.get_health_status()
        assert health["is_healthy"] is False
        assert health["cluster_consistency_degraded"] is True


@pytest.mark.asyncio
async def test_authoritative_rollback_retry_recovers_consistency():
    """
    Verifies that calling reconcile_unresolved_rollback() after Redis recovers:
    1. Successfully writes the rollback generation to AUTHORITATIVE_GEN_KEY.
    2. Clears cluster_consistency_degraded to False.
    3. Marks unresolved_reconciliation['resolved'] = True.
    4. Restores cluster health status to healthy.
    """
    engine = HybridPolicyEngine()
    initial_gen = engine.current_generation_id
    srv = PolicyBroadcastService(worker_id="rollback_recovery_worker", policy_engine=engine)

    # Pre-set degraded rollback state
    srv.cluster_consistency_degraded = True
    srv.unresolved_reconciliation = {
        "previous_generation": initial_gen,
        "allocated_generation": initial_gen + 1,
        "rollback_error": "Simulated prior failure",
        "failed_at": "2026-11-28T12:00:00",
        "resolved": False
    }

    written_payloads = []

    class RecoveredRedis:
        def __init__(self):
            self.store = {
                AUTHORITATIVE_GEN_KEY: json.dumps({"generation_id": initial_gen + 1})
            }

        def lock(self, name, timeout=10.0, blocking_timeout=5.0):
            l = AsyncMock()
            l.acquire.return_value = True
            l.release.return_value = True
            return l

        async def set(self, key, val, nx=False):
            written_payloads.append((key, json.loads(val)))
            self.store[key] = val
            return True

        async def get(self, key):
            return self.store.get(key)

        def pipeline(self, transaction=True):
            class MockPipe:
                def __init__(pipe_self):
                    pipe_self.cmds = []

                async def watch(pipe_self, k): pass
                async def get(pipe_self, k): return self.store.get(k)
                def multi(pipe_self): pass
                def set(pipe_self, k, v): pipe_self.cmds.append((k, v))
                async def execute(pipe_self):
                    for k, v in pipe_self.cmds:
                        written_payloads.append((k, json.loads(v) if isinstance(v, str) else v))
                        self.store[k] = v
                    return [True]
                async def unwatch(pipe_self): pass
                async def reset(pipe_self): pipe_self.cmds.clear()

            return MockPipe()

    srv.redis_client = RecoveredRedis()

    recovered = await srv.reconcile_unresolved_rollback()

    assert recovered is True
    assert srv.cluster_consistency_degraded is False
    assert srv.unresolved_reconciliation["resolved"] is True
    assert len(written_payloads) == 1
    assert written_payloads[0][0] == AUTHORITATIVE_GEN_KEY
    assert written_payloads[0][1]["generation_id"] == initial_gen
    assert written_payloads[0][1]["reverted_due_to"] == "authoritative_rollback_recovery"


@pytest.mark.asyncio
async def test_cluster_health_remains_degraded_until_reconciled():
    """
    Verifies that get_health_status() reports is_healthy=False while rollback is unresolved,
    and returns to is_healthy=True once reconciled.
    """
    engine = HybridPolicyEngine()
    srv = PolicyBroadcastService(worker_id="health_check_worker", policy_engine=engine)
    srv._generation_ready_event.set()

    # Normal state
    with patch.object(PolicyBroadcastService, "is_configured", True):
        assert srv.get_health_status()["is_healthy"] is True

        # Degraded rollback state
        srv.cluster_consistency_degraded = True
        srv.unresolved_reconciliation = {
            "previous_generation": 1,
            "allocated_generation": 2,
            "rollback_error": "timeout",
            "resolved": False
        }
        assert srv.get_health_status()["is_healthy"] is False

        # Reconciled (with lock and atomic pipeline CAS support)
        class MockHealthRedis:
            def lock(self, name, timeout=10.0, blocking_timeout=5.0):
                l = AsyncMock()
                l.acquire.return_value = True
                l.release.return_value = True
                return l

            async def get(self, key):
                return json.dumps({"generation_id": 1})

            def pipeline(self, transaction=True):
                class MockP:
                    async def watch(self, k): pass
                    async def get(self, k): return json.dumps({"generation_id": 1})
                    def multi(self): pass
                    def set(self, k, v): pass
                    async def execute(self): return [True]
                    async def unwatch(self): pass
                    async def reset(self): pass
                return MockP()

        srv.redis_client = MockHealthRedis()
        await srv.reconcile_unresolved_rollback()
        assert srv.get_health_status()["is_healthy"] is True
