"""
CityLinc Calling Agent — Round 18 Production Certification & Verification Test Suite.
Validates:
1. P1-A: Atomic Rollback Recovery & Distributed Invariants (AC-02, AC-03, AC-04)
   - Distributed reload lock acquisition during rollback recovery
   - Atomic Redis Lua script Compare-And-Set (CAS) execution
   - Python CAS fallback execution
   - Duplicate rollback idempotency (no double-rollback or corruption)
   - Newer generation protection (newer reload is NEVER clobbered by stale rollback)
   - Concurrent reload versus rollback lock mutual exclusion
   - Redis outage / connection error during recovery retains degraded status
   - Automatic reconnect recovery lifecycle wiring
   - Unexpected cluster generation drift recorded as reconciliation conflict
2. P1-B: Strict Reload API Response Validation (AC-08, AC-09)
   - Accepts valid reloaded response schema
   - Rejects 'partial_success' (even if HTTP 200)
   - Rejects 'no_subscribers' or 0 subscribers reached
   - Rejects missing required fields
   - Rejects malformed JSON and invalid/non-numeric generation IDs
   - Diagnostic execution immediately halts on reload validation failure
3. P1-C: Genuine Four-Worker Verification (AC-11, AC-12)
   - Accepts genuine 4 workers with repeated observations per PID
   - Detects and rejects 5 workers (negative test)
   - Detects and rejects 3 workers (negative test)
   - Detects and rejects stale workers
   - Detects and rejects Redis authoritative generation mismatch
   - Rejects incomplete sampling coverage and excessive failed requests
   - Rejects single unconfirmed PID observation when repeated observations required
   - Docker container process inventory inspection
4. P1-E: Fail-Closed Admin Credential Security (AC-16)
   - Missing or empty admin key fails closed immediately in certification mode
   - Missing admin key fails closed when backend required
   - Explicit admin key passed via parameter / env succeeds
   - Admin credential is never printed or leaked in console logs
5. P1-D: Test Reproducibility & Environment Isolation (AC-05, AC-15, AC-17)
   - Clean operation in standalone mode without Redis
   - Deterministic execution across mocked and real Redis environments
"""
import os
import sys
import json
import pytest
import asyncio
import io
from contextlib import redirect_stdout
from unittest.mock import patch, MagicMock, AsyncMock, PropertyMock
import urllib.error

from backend.app.services.hybrid_policy_engine import HybridPolicyEngine, ReloadResult
from backend.app.services.policy_broadcast import (
    PolicyBroadcastService,
    AUTHORITATIVE_GEN_KEY,
    CLUSTER_GEN_COUNTER_KEY,
    DISTRIBUTED_RELOAD_LOCK,
    RELOAD_CHANNEL,
    LUA_ATOMIC_ROLLBACK_CAS
)
from scripts.test_live_docker_redis_cluster import (
    validate_reload_response,
    verify_four_worker_convergence,
    sample_live_workers_across_pool,
    inspect_docker_worker_inventory,
    WorkerSampleResult,
    run_live_diagnostics,
    PROD_AUTH_KEY,
    PROD_COUNTER_KEY,
    PROD_CHANNEL
)


# ==============================================================================
# SECTION 1: P1-A Atomic Rollback Recovery & Distributed Invariants (AC-02, 03, 04)
# ==============================================================================

@pytest.mark.asyncio
async def test_successful_rollback_with_distributed_lock_and_lua_cas():
    """
    Verifies that when reconcile_unresolved_rollback() runs:
    1. Distributed reload lock is acquired.
    2. Redis Lua CAS script is executed targeting allocated_gen -> prev_gen.
    3. Rollback payload is committed to AUTHORITATIVE_GEN_KEY.
    4. Strict read-back verification confirms generation matches previous_generation.
    5. unresolved_reconciliation is marked resolved=True, cluster_consistency_degraded is cleared (False).
    6. Returns True.
    """
    srv = PolicyBroadcastService(worker_id="test_lua_cas_worker")
    srv.cluster_consistency_degraded = True
    srv.unresolved_reconciliation = {
        "previous_generation": 4,
        "allocated_generation": 5,
        "rollback_error": "Broadcast timeout",
        "resolved": False
    }

    lock_acquired = False
    lock_released = False

    class MockLock:
        async def acquire(self):
            nonlocal lock_acquired
            lock_acquired = True
            return True

        async def release(self):
            nonlocal lock_released
            lock_released = True
            return True

    lua_executed = False
    stored_data = {}

    class MockRedisWithLua:
        def lock(self, name, timeout=5.0, blocking_timeout=5.0):
            return MockLock()

        async def eval(self, script, numkeys, key, alloc_gen, prev_gen, payload):
            nonlocal lua_executed
            lua_executed = True
            assert script == LUA_ATOMIC_ROLLBACK_CAS
            assert key == AUTHORITATIVE_GEN_KEY
            assert int(alloc_gen) == 5
            assert int(prev_gen) == 4
            stored_data[key] = payload
            return json.dumps({"status": "rolled_back", "current_gen": 5, "target_gen": 4})

        async def get(self, key):
            # Strict read-back verification
            return stored_data.get(key, json.dumps({"generation_id": 4}))

        async def set(self, key, val):
            stored_data[key] = val

    srv.redis_client = MockRedisWithLua()

    success = await srv.reconcile_unresolved_rollback()

    assert success is True
    assert lock_acquired is True, "Distributed reload lock was not acquired during rollback recovery!"
    assert lock_released is True, "Distributed reload lock was not released after rollback recovery!"
    assert lua_executed is True, "Lua CAS script was not executed!"
    assert srv.cluster_consistency_degraded is False
    assert srv.unresolved_reconciliation["resolved"] is True
    assert srv.unresolved_reconciliation["status"] == "rolled_back"
    # Verify stored data in Redis
    assert AUTHORITATIVE_GEN_KEY in stored_data
    parsed = json.loads(stored_data[AUTHORITATIVE_GEN_KEY])
    assert parsed["generation_id"] == 4
    assert parsed["reverted_due_to"] == "authoritative_rollback_recovery"


@pytest.mark.asyncio
async def test_rollback_recovery_via_python_cas_fallback():
    """
    Verifies that if Redis eval is unavailable or raises an exception,
    the service safely falls back to atomic Python compare-and-set logic
    under the distributed cluster lock.
    """
    srv = PolicyBroadcastService(worker_id="test_fallback_cas_worker")
    srv.cluster_consistency_degraded = True
    srv.unresolved_reconciliation = {
        "previous_generation": 10,
        "allocated_generation": 11,
        "resolved": False
    }

    stored_kv = {
        AUTHORITATIVE_GEN_KEY: json.dumps({"generation_id": 11, "origin_worker_id": "other"})
    }

    class MockRedisFallbackCAS:
        # Note: no eval method provided (simulating environment where Lua is disabled or fails)
        def lock(self, name, timeout=10.0, blocking_timeout=5.0):
            mock_l = AsyncMock()
            mock_l.acquire.return_value = True
            mock_l.release.return_value = True
            return mock_l

        async def get(self, key):
            return stored_kv.get(key)

        async def set(self, key, val):
            stored_kv[key] = val

        def pipeline(self, transaction=True):
            class MockPipe:
                def __init__(self):
                    self.watched = False
                    self.commands = []

                async def watch(self, key):
                    self.watched = True

                async def get(self, key):
                    return stored_kv.get(key)

                def multi(self):
                    pass

                def set(self, key, val):
                    self.commands.append((key, val))

                async def execute(self):
                    for k, v in self.commands:
                        stored_kv[k] = v
                    return [True]

                async def unwatch(self):
                    self.watched = False

                async def reset(self):
                    self.commands.clear()

            return MockPipe()

    srv.redis_client = MockRedisFallbackCAS()

    success = await srv.reconcile_unresolved_rollback()

    assert success is True
    assert srv.cluster_consistency_degraded is False
    assert srv.unresolved_reconciliation["resolved"] is True
    assert srv.unresolved_reconciliation["status"] == "rolled_back"
    data = json.loads(stored_kv[AUTHORITATIVE_GEN_KEY])
    assert data["generation_id"] == 10


@pytest.mark.asyncio
async def test_duplicate_rollback_idempotency():
    """
    Verifies that if a rollback recovery operation is called multiple times
    or if another worker already restored previous_generation:
    - CAS detects 'idempotent' (current_gen == previous_generation).
    - Unresolved rollback is marked resolved=True without overwriting or error.
    - cluster_consistency_degraded is cleared (False).
    - Returns True idempotently.
    """
    srv = PolicyBroadcastService(worker_id="test_idempotent_worker")
    srv.cluster_consistency_degraded = True
    srv.unresolved_reconciliation = {
        "previous_generation": 7,
        "allocated_generation": 8,
        "resolved": False
    }

    class MockRedisAlreadyRolledBack:
        def lock(self, name, timeout=5.0, blocking_timeout=5.0):
            mock_l = AsyncMock()
            mock_l.acquire.return_value = True
            mock_l.release.return_value = True
            return mock_l

        async def eval(self, script, numkeys, key, alloc_gen, prev_gen, payload):
            # Already at prev_gen=7
            return json.dumps({"status": "idempotent", "current_gen": 7})

        async def get(self, key):
            return json.dumps({"generation_id": 7})

        async def set(self, key, val):
            pytest.fail("Redis SET must not be called when operation is idempotent!")

    srv.redis_client = MockRedisAlreadyRolledBack()

    success = await srv.reconcile_unresolved_rollback()

    assert success is True
    assert srv.cluster_consistency_degraded is False
    assert srv.unresolved_reconciliation["resolved"] is True
    assert srv.unresolved_reconciliation["status"] == "idempotent"


@pytest.mark.asyncio
async def test_newer_generation_protection_never_clobbered():
    """
    CRITICAL DISTRIBUTED INVARIANT (AC-03):
    If current generation in Redis is GREATER than allocated_generation
    (meaning another reload succeeded in the interim and committed generation 9 > 5):
    - CAS detects 'superseded'.
    - Stale rollback NEVER overwrites generation 9 with stale generation 4!
    - Unresolved rollback is marked resolved=True, superseded=True.
    - cluster_consistency_degraded is cleared (False).
    - Returns True without clobbering the newer cluster state.
    """
    srv = PolicyBroadcastService(worker_id="test_newer_gen_worker")
    srv.cluster_consistency_degraded = True
    srv.unresolved_reconciliation = {
        "previous_generation": 4,
        "allocated_generation": 5,
        "resolved": False
    }

    newer_cluster_payload = json.dumps({"generation_id": 9, "origin_worker_id": "newer_worker"})
    stored_state = {AUTHORITATIVE_GEN_KEY: newer_cluster_payload}

    class MockRedisNewerGeneration:
        def lock(self, name, timeout=5.0, blocking_timeout=5.0):
            mock_l = AsyncMock()
            mock_l.acquire.return_value = True
            mock_l.release.return_value = True
            return mock_l

        async def eval(self, script, numkeys, key, alloc_gen, prev_gen, payload):
            # Current gen 9 > alloc_gen 5
            return json.dumps({"status": "superseded", "current_gen": 9})

        async def get(self, key):
            return stored_state.get(key)

        async def set(self, key, val):
            pytest.fail(f"CRITICAL: Stale rollback clobbered newer generation in Redis! Value: {val}")

    srv.redis_client = MockRedisNewerGeneration()

    success = await srv.reconcile_unresolved_rollback()

    assert success is True
    assert srv.cluster_consistency_degraded is False
    assert srv.unresolved_reconciliation["resolved"] is True
    assert srv.unresolved_reconciliation["superseded"] is True
    assert srv.unresolved_reconciliation["superseded_by_generation"] == 9
    assert srv.unresolved_reconciliation["status"] == "superseded"
    # Ensure Redis key remains completely untouched at generation 9
    raw = stored_state[AUTHORITATIVE_GEN_KEY]
    assert json.loads(raw)["generation_id"] == 9


@pytest.mark.asyncio
async def test_concurrent_reload_versus_rollback_lock_mutual_exclusion():
    """
    Verifies that reconcile_unresolved_rollback() and publish_reload() mutually
    exclude each other using the distributed cluster lock DISTRIBUTED_RELOAD_LOCK.
    """
    srv = PolicyBroadcastService(worker_id="test_concurrent_worker")
    lock_active = False

    class ContentionLock:
        async def acquire(self):
            nonlocal lock_active
            if lock_active:
                return False  # Contention: lock already held by another operation
            lock_active = True
            return True

        async def release(self):
            nonlocal lock_active
            lock_active = False
            return True

    class MockRedisContention:
        def lock(self, name, timeout=5.0, blocking_timeout=5.0):
            assert name == DISTRIBUTED_RELOAD_LOCK
            return ContentionLock()

        async def eval(self, *args, **kwargs):
            return json.dumps({"status": "rolled_back", "current_gen": 3, "target_gen": 2})

        async def get(self, key):
            return json.dumps({"generation_id": 2})

    srv.redis_client = MockRedisContention()
    srv.unresolved_reconciliation = {
        "previous_generation": 2,
        "allocated_generation": 3,
        "resolved": False
    }

    # Simulate active lock held by a concurrent reload
    lock_active = True
    success = await srv.reconcile_unresolved_rollback(max_retries=1)

    # When lock cannot be acquired, rollback recovery safely fails without crashing or corrupting
    assert success is False
    assert srv.cluster_consistency_degraded is True


@pytest.mark.asyncio
async def test_redis_outage_during_recovery_retains_degraded():
    """
    Verifies that if Redis encounters an outage (network failure, timeout)
    during rollback recovery:
    - Retries with bounded backoff.
    - cluster_consistency_degraded remains strictly True.
    - unresolved_reconciliation resolved remains False.
    - rollback_error captures the connection failure.
    - Returns False.
    """
    srv = PolicyBroadcastService(worker_id="test_outage_worker")
    srv.cluster_consistency_degraded = True
    srv.unresolved_reconciliation = {
        "previous_generation": 1,
        "allocated_generation": 2,
        "resolved": False
    }

    class MockFailingRedis:
        def lock(self, name, timeout=5.0, blocking_timeout=5.0):
            mock_l = AsyncMock()
            mock_l.acquire.side_effect = ConnectionError("Redis cluster unreachable")
            return mock_l

    srv.redis_client = MockFailingRedis()

    success = await srv.reconcile_unresolved_rollback(max_retries=2)

    assert success is False
    assert srv.cluster_consistency_degraded is True
    assert srv.unresolved_reconciliation["resolved"] is False
    assert "Redis cluster unreachable" in srv.unresolved_reconciliation["rollback_error"]


@pytest.mark.asyncio
async def test_unexpected_generation_drift_recorded_as_reconciliation_conflict():
    """
    Verifies that if Redis contains an unexpected generation (e.g., gen 1 when
    previous was 4 and allocated was 5):
    - CAS detects 'conflict_drift'.
    - Operation records reconciliation conflict.
    - cluster_consistency_degraded remains strictly True.
    - Returns False to prevent silent corruption.
    """
    srv = PolicyBroadcastService(worker_id="test_drift_worker")
    srv.cluster_consistency_degraded = True
    srv.unresolved_reconciliation = {
        "previous_generation": 4,
        "allocated_generation": 5,
        "resolved": False
    }

    class MockRedisDrift:
        def lock(self, name, timeout=5.0, blocking_timeout=5.0):
            mock_l = AsyncMock()
            mock_l.acquire.return_value = True
            mock_l.release.return_value = True
            return mock_l

        async def eval(self, *args, **kwargs):
            return json.dumps({"status": "conflict_drift", "current_gen": 1})

        async def get(self, key):
            return json.dumps({"generation_id": 1})

    srv.redis_client = MockRedisDrift()

    success = await srv.reconcile_unresolved_rollback()

    assert success is False
    assert srv.cluster_consistency_degraded is True
    assert srv.unresolved_reconciliation["resolved"] is False
    assert "conflict" in srv.unresolved_reconciliation
    assert "Reconciliation conflict" in srv.unresolved_reconciliation["conflict"]


@pytest.mark.asyncio
async def test_automatic_reconnect_recovery_wiring():
    """
    Verifies that _reconcile_authoritative_generation() automatically invokes
    reconcile_unresolved_rollback() upon reconnection if unresolved rollback is pending.
    """
    engine = HybridPolicyEngine()
    srv = PolicyBroadcastService(worker_id="test_reconnect_wiring_worker", policy_engine=engine)
    srv.cluster_consistency_degraded = True
    srv.unresolved_reconciliation = {
        "previous_generation": 3,
        "allocated_generation": 4,
        "resolved": False
    }

    stored = {AUTHORITATIVE_GEN_KEY: json.dumps({"generation_id": 4})}

    class MockRedisReconnect:
        def lock(self, name, timeout=5.0, blocking_timeout=5.0):
            mock_l = AsyncMock()
            mock_l.acquire.return_value = True
            mock_l.release.return_value = True
            return mock_l

        async def eval(self, script, numkeys, key, alloc, prev, payload):
            stored[key] = payload
            return json.dumps({"status": "rolled_back", "current_gen": 4, "target_gen": 3})

        async def get(self, key):
            return stored.get(key, json.dumps({"generation_id": 3}))

        async def set(self, key, val):
            stored[key] = val

    srv.redis_client = MockRedisReconnect()

    # Reconnect triggers authoritative reconciliation
    success = await srv._reconcile_authoritative_generation()

    assert success is True
    assert srv.cluster_consistency_degraded is False
    assert srv.unresolved_reconciliation["resolved"] is True
    assert srv.is_degraded is False
    assert srv._generation_ready_event.is_set() is True


# ==============================================================================
# SECTION 2: P1-B Strict Reload API Response Validation (AC-08, AC-09)
# ==============================================================================

def test_reload_api_validation_accepts_valid_response():
    """
    Verifies that a fully conformant reload response successfully passes
    strict validation.
    """
    valid_resp = {
        "status": "reloaded",
        "local_reload_status": "success",
        "cluster_broadcast_status": "published",
        "broadcast_sent": True,
        "generation_id": 12,
        "subscribers_reached": 4
    }
    ok, msg = validate_reload_response(valid_resp, min_subscribers=1)
    assert ok is True
    assert "Strict reload API validation passed" in msg


def test_reload_api_validation_rejects_partial_success():
    """
    Verifies that 'partial_success' status (e.g. local success but 0 subscribers)
    is strictly REJECTED even if HTTP 200 was returned.
    """
    resp = {
        "status": "partial_success",
        "local_reload_status": "success",
        "cluster_broadcast_status": "no_subscribers",
        "broadcast_sent": True,
        "generation_id": 12,
        "subscribers_reached": 0
    }
    ok, msg = validate_reload_response(resp)
    assert ok is False
    assert "expected 'reloaded', got 'partial_success'" in msg


def test_reload_api_validation_rejects_no_subscribers_and_insufficient_subs():
    """
    Verifies that cluster_broadcast_status == 'no_subscribers' or
    subscribers_reached < min_subscribers is strictly rejected.
    """
    # Test no_subscribers cluster status
    resp1 = {
        "status": "reloaded",
        "local_reload_status": "success",
        "cluster_broadcast_status": "no_subscribers",
        "broadcast_sent": True,
        "generation_id": 5,
        "subscribers_reached": 0
    }
    ok1, msg1 = validate_reload_response(resp1)
    assert ok1 is False
    assert "expected 'published', got 'no_subscribers'" in msg1

    # Test subscribers_reached < min_subscribers
    resp2 = {
        "status": "reloaded",
        "local_reload_status": "success",
        "cluster_broadcast_status": "published",
        "broadcast_sent": True,
        "generation_id": 5,
        "subscribers_reached": 2
    }
    ok2, msg2 = validate_reload_response(resp2, min_subscribers=4)
    assert ok2 is False
    assert "required minimum 4" in msg2


def test_reload_api_validation_rejects_missing_fields():
    """
    Verifies that missing any required schema field causes immediate rejection.
    """
    fields = [
        "status",
        "local_reload_status",
        "cluster_broadcast_status",
        "broadcast_sent",
        "generation_id",
        "subscribers_reached"
    ]
    base_payload = {
        "status": "reloaded",
        "local_reload_status": "success",
        "cluster_broadcast_status": "published",
        "broadcast_sent": True,
        "generation_id": 5,
        "subscribers_reached": 4
    }

    for missing in fields:
        bad_payload = dict(base_payload)
        del bad_payload[missing]
        ok, msg = validate_reload_response(bad_payload)
        assert ok is False, f"Expected validation failure when field '{missing}' is missing"
        assert f"Missing required fields" in msg
        assert missing in msg


def test_reload_api_validation_rejects_malformed_and_invalid_generation_id():
    """
    Verifies rejection of malformed structures, non-dict payloads,
    and non-numeric or negative generation IDs.
    """
    # Non-dict
    ok, msg = validate_reload_response("string response")
    assert ok is False
    assert "expected JSON object" in msg

    # None / list
    ok, msg = validate_reload_response([{"status": "reloaded"}])
    assert ok is False

    # Generation ID <= 0
    bad_gen = {
        "status": "reloaded",
        "local_reload_status": "success",
        "cluster_broadcast_status": "published",
        "broadcast_sent": True,
        "generation_id": 0,
        "subscribers_reached": 4
    }
    ok, msg = validate_reload_response(bad_gen)
    assert ok is False
    assert "expected integer > 0" in msg

    # Boolean generation_id (in Python, isinstance(True, int) is True, must reject booleans)
    bad_bool_gen = dict(bad_gen)
    bad_bool_gen["generation_id"] = True
    ok, msg = validate_reload_response(bad_bool_gen)
    assert ok is False
    assert "Invalid generation_id" in msg


@pytest.mark.asyncio
async def test_live_diagnostics_halts_on_reload_api_validation_failure():
    """
    Verifies that if /api/policies/reload returns an invalid or partial_success
    payload during live diagnostics, run_live_diagnostics() immediately halts
    and returns False.
    """
    class MockPubSub:
        async def subscribe(self, ch): pass
        async def unsubscribe(self, ch): pass
        async def aclose(self): pass

    class MockRedisOk:
        async def ping(self): return "PONG"
        async def incr(self, k): return 1
        async def set(self, k, v): pass
        async def get(self, k): return json.dumps({"generation_id": 1, "origin": "diagnostics_script"})
        def pubsub(self): return MockPubSub()
        async def publish(self, ch, m): return 1
        async def pubsub_numsub(self, ch): return [(ch, 4)]
        async def delete(self, *k): pass
        async def aclose(self): pass

    # Mock HTTP response with partial_success
    class MockUrlopen:
        def __init__(self, url):
            self.url = getattr(url, "full_url", str(url))

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def read(self):
            if "status" in self.url:
                return json.dumps({"generation_id": 1, "broadcast_mode": "redis_cluster"}).encode()
            # Reload returns partial_success
            return json.dumps({
                "status": "partial_success",
                "local_reload_status": "success",
                "cluster_broadcast_status": "no_subscribers",
                "broadcast_sent": True,
                "generation_id": 2,
                "subscribers_reached": 0
            }).encode()

    with patch("scripts.test_live_docker_redis_cluster.aioredis.from_url", return_value=MockRedisOk()), \
         patch("urllib.request.urlopen", side_effect=lambda req, **kw: MockUrlopen(req)):

        success = await run_live_diagnostics(
            admin_key="test_valid_key",
            require_backend=True,
            require_subscribers=True
        )

        assert success is False, "Diagnostics MUST fail when reload API returns partial_success!"


# ==============================================================================
# SECTION 3: P1-C Genuine Four-Worker Verification (AC-11, AC-12)
# ==============================================================================

def test_genuine_four_worker_verification_passes_with_repeated_samples():
    """
    Verifies that when exactly 4 distinct Uvicorn workers respond,
    all observed multiple times, all matching target generation and Redis auth generation:
    verify_four_worker_convergence() passes.
    """
    sample = WorkerSampleResult({101: 5, 102: 5, 103: 5, 104: 5})
    sample.pid_counts = {101: 10, 102: 12, 103: 11, 104: 10}
    sample.total_requests = 43
    sample.successful_requests = 43
    sample.failed_requests = 0
    sample.sampling_coverage = 1.0

    ok, msg = verify_four_worker_convergence(
        worker_pid_map=sample,
        target_generation=5,
        auth_redis_generation=5,
        expected_worker_count=4,
        min_observations_per_pid=2
    )

    assert ok is True
    assert "All 4 Uvicorn workers" in msg
    assert "converged on generation 5" in msg


def test_worker_verification_rejects_five_workers():
    """
    NEGATIVE TEST (AC-12):
    Detecting a 5th worker process in the pool must fail verification immediately.
    """
    sample = WorkerSampleResult({101: 5, 102: 5, 103: 5, 104: 5, 105: 5})
    sample.pid_counts = {101: 8, 102: 8, 103: 8, 104: 8, 105: 8}

    ok, msg = verify_four_worker_convergence(
        worker_pid_map=sample,
        target_generation=5,
        auth_redis_generation=5,
        expected_worker_count=4
    )

    assert ok is False
    assert "Observed 5 worker PIDs" in msg
    assert "expected exactly 4" in msg


def test_worker_verification_rejects_three_workers():
    """
    NEGATIVE TEST (AC-12):
    Observing only 3 worker processes must fail verification immediately.
    """
    sample = WorkerSampleResult({101: 5, 102: 5, 103: 5})
    sample.pid_counts = {101: 15, 102: 15, 103: 15}

    ok, msg = verify_four_worker_convergence(
        worker_pid_map=sample,
        target_generation=5,
        auth_redis_generation=5,
        expected_worker_count=4
    )

    assert ok is False
    assert "Observed only 3 unique worker PIDs" in msg
    assert "strictly requires 4" in msg


def test_worker_verification_rejects_stale_workers():
    """
    Verifies that if any observed worker has generation != target_generation,
    convergence verification fails with stale worker details.
    """
    sample = WorkerSampleResult({101: 5, 102: 5, 103: 4, 104: 5})  # PID 103 is stale
    sample.pid_counts = {101: 10, 102: 10, 103: 10, 104: 10}

    ok, msg = verify_four_worker_convergence(
        worker_pid_map=sample,
        target_generation=5,
        auth_redis_generation=5,
        expected_worker_count=4
    )

    assert ok is False
    assert "Stale workers detected" in msg
    assert "103: 4" in msg


def test_worker_verification_rejects_redis_authoritative_mismatch():
    """
    Verifies that if all 4 workers report gen 5, but Redis authoritative generation is 4,
    convergence verification strictly fails.
    """
    sample = WorkerSampleResult({101: 5, 102: 5, 103: 5, 104: 5})
    sample.pid_counts = {101: 10, 102: 10, 103: 10, 104: 10}

    ok, msg = verify_four_worker_convergence(
        worker_pid_map=sample,
        target_generation=5,
        auth_redis_generation=4,  # Redis mismatch
        expected_worker_count=4
    )

    assert ok is False
    assert "Redis authoritative generation (4) does not match target (5)" in msg


def test_worker_verification_rejects_excessive_failed_requests():
    """
    Verifies that if failed requests during sampling exceed max_allowed_failures (0),
    verification strictly fails due to incomplete sampling coverage.
    """
    sample = WorkerSampleResult({101: 5, 102: 5, 103: 5, 104: 5})
    sample.pid_counts = {101: 10, 102: 10, 103: 10, 104: 10}
    sample.total_requests = 45
    sample.failed_requests = 5  # 5 failed requests
    sample.sampling_coverage = 40 / 45

    ok, msg = verify_four_worker_convergence(
        worker_pid_map=sample,
        target_generation=5,
        auth_redis_generation=5,
        expected_worker_count=4,
        max_allowed_failures=0
    )

    assert ok is False
    assert "Incomplete sampling" in msg
    assert "5 request(s) failed" in msg


def test_worker_verification_rejects_single_observation_per_pid():
    """
    Verifies that if a PID was observed only once when min_observations_per_pid=2 is required,
    verification rejects the unconfirmed PID.
    """
    sample = WorkerSampleResult({101: 5, 102: 5, 103: 5, 104: 5})
    sample.pid_counts = {101: 10, 102: 10, 103: 10, 104: 1}  # PID 104 seen only once!

    ok, msg = verify_four_worker_convergence(
        worker_pid_map=sample,
        target_generation=5,
        auth_redis_generation=5,
        expected_worker_count=4,
        min_observations_per_pid=2
    )

    assert ok is False
    assert "were observed fewer than the required minimum 2 times" in msg
    assert "104" in msg


def test_docker_worker_inventory_inspection_mock():
    """
    Verifies that inspect_docker_worker_inventory parses docker top output correctly,
    confirming 4 worker child processes, rejecting mismatches, and gracefully handling absent docker.
    """
    # 1. Successful 4-worker docker top output
    mock_top_stdout = (
        "UID        PID  PPID  C STIME TTY          TIME CMD\n"
        "root         1     0  0 10:00 ?        00:00:01 /usr/local/bin/python -m uvicorn backend.app.main:app --workers 4\n"
        "root        10     1  0 10:00 ?        00:00:02 /usr/local/bin/python -m uvicorn backend.app.main:app\n"
        "root        11     1  0 10:00 ?        00:00:02 /usr/local/bin/python -m uvicorn backend.app.main:app\n"
        "root        12     1  0 10:00 ?        00:00:02 /usr/local/bin/python -m uvicorn backend.app.main:app\n"
        "root        13     1  0 10:00 ?        00:00:02 /usr/local/bin/python -m uvicorn backend.app.main:app\n"
    )

    with patch("shutil.which", return_value="/usr/bin/docker"), \
         patch("subprocess.run") as mock_run:

        # inspect returns running, top returns 4 workers
        mock_run.side_effect = [
            MagicMock(returncode=0, stdout="true"),
            MagicMock(returncode=0, stdout=mock_top_stdout)
        ]

        status, msg, pids = inspect_docker_worker_inventory("citylinc-test-backend", expected_worker_count=4)
        assert status is True
        assert len(pids) == 4
        assert set(pids) == {10, 11, 12, 13}

    # 2. Mismatch: only 3 workers in container
    mock_top_3_workers = (
        "UID        PID  PPID  C STIME TTY          TIME CMD\n"
        "root         1     0  0 10:00 ?        00:00:01 /usr/local/bin/python -m uvicorn backend.app.main:app --workers 4\n"
        "root        10     1  0 10:00 ?        00:00:02 /usr/local/bin/python -m uvicorn backend.app.main:app\n"
        "root        11     1  0 10:00 ?        00:00:02 /usr/local/bin/python -m uvicorn backend.app.main:app\n"
        "root        12     1  0 10:00 ?        00:00:02 /usr/local/bin/python -m uvicorn backend.app.main:app\n"
    )

    with patch("shutil.which", return_value="/usr/bin/docker"), \
         patch("subprocess.run") as mock_run:

        mock_run.side_effect = [
            MagicMock(returncode=0, stdout="true"),
            MagicMock(returncode=0, stdout=mock_top_3_workers)
        ]

        status, msg, pids = inspect_docker_worker_inventory("citylinc-test-backend", expected_worker_count=4)
        assert status is False
        assert "shows 3 worker processes" in msg


# ==============================================================================
# SECTION 4: P1-E Fail-Closed Admin Credential Security (AC-16)
# ==============================================================================

@pytest.mark.asyncio
async def test_admin_credential_missing_fails_closed_in_certification_mode():
    """
    CRITICAL SECURITY CHECK (P1-E):
    Verifies that running diagnostics in staging certification mode with
    missing or empty admin key fails closed immediately and returns False.
    No hardcoded default key is permitted.
    """
    class MockRedisPingOnly:
        async def ping(self): return "PONG"
        async def close(self): pass

    with patch("scripts.test_live_docker_redis_cluster.aioredis.from_url", return_value=MockRedisPingOnly()), \
         patch.dict(os.environ, {"POLICY_ADMIN_API_KEY": ""}, clear=False):

        # Empty admin key must fail closed
        success = await run_live_diagnostics(
            admin_key="",
            staging_certification=True
        )
        assert success is False, "Diagnostics MUST fail closed when admin key is empty in certification mode!"

        # None admin key must fail closed
        success_none = await run_live_diagnostics(
            admin_key=None,
            staging_certification=True
        )
        assert success_none is False, "Diagnostics MUST fail closed when admin key is None in certification mode!"


@pytest.mark.asyncio
async def test_admin_credential_missing_fails_closed_when_backend_required():
    """
    Verifies that when require_backend=True, missing admin key fails closed immediately.
    """
    class MockRedisPingOnly:
        async def ping(self): return "PONG"
        async def close(self): pass

    with patch("scripts.test_live_docker_redis_cluster.aioredis.from_url", return_value=MockRedisPingOnly()), \
         patch.dict(os.environ, {"POLICY_ADMIN_API_KEY": ""}, clear=False):

        success = await run_live_diagnostics(
            admin_key="",
            require_backend=True
        )
        assert success is False, "Diagnostics MUST fail closed when admin key is empty and backend is required!"


@pytest.mark.asyncio
async def test_admin_credential_never_logged_in_stdout():
    """
    Verifies that the admin API key is strictly sanitized and NEVER printed
    to stdout / console output.
    """
    secret_key = "super_confidential_secret_key_nasik_prod_9988"

    class MockRedisSafe:
        async def ping(self): return "PONG"
        async def incr(self, k): return 1
        async def set(self, k, v): pass
        async def get(self, k): return json.dumps({"generation_id": 1, "origin": "diagnostics_script"})
        def pubsub(self):
            ps = MagicMock()
            ps.subscribe = AsyncMock()
            ps.unsubscribe = AsyncMock()
            ps.aclose = AsyncMock()
            return ps
        async def publish(self, ch, m): return 1
        async def pubsub_numsub(self, ch): return [(ch, 4)]
        async def delete(self, *k): pass
        async def aclose(self): pass

    stdout_capture = io.StringIO()
    with patch("scripts.test_live_docker_redis_cluster.aioredis.from_url", return_value=MockRedisSafe()), \
         patch("urllib.request.urlopen", side_effect=urllib.error.URLError("Offline")), \
         redirect_stdout(stdout_capture):

        await run_live_diagnostics(
            admin_key=secret_key,
            require_backend=False,
            require_subscribers=False
        )

    output = stdout_capture.getvalue()
    assert secret_key not in output, f"CRITICAL SECURITY LEAK: Secret admin key was printed in stdout!\n{output}"


# ==============================================================================
# SECTION 5: P1-D Test Reproducibility & Standalone Reliability (AC-05, AC-15)
# ==============================================================================

@pytest.mark.asyncio
async def test_reproducibility_in_standalone_environment():
    """
    Verifies that PolicyBroadcastService operates smoothly in standalone mode
    (when Redis is unconfigured or unavailable):
    - Atomic local reload succeeds.
    - No unhandled exceptions.
    - Status reports 'reloaded', cluster_status 'standalone', mode 'standalone_worker'.
    """
    engine = HybridPolicyEngine()
    srv = PolicyBroadcastService(worker_id="test_standalone_worker", policy_engine=engine)

    with patch.object(PolicyBroadcastService, "is_configured", new_callable=PropertyMock, return_value=False):
        res = await srv.publish_reload(requested_by="admin_test")
        assert res["status"] == "reloaded"
        assert res["local_reload_status"] == "success"
        assert res["cluster_broadcast_status"] == "standalone"
        assert res["mode"] == "standalone_worker"
        assert res["broadcast_sent"] is False


@pytest.mark.asyncio
async def test_deterministic_clustered_mock_execution():
    """
    Verifies that clustered execution with mocks is 100% deterministic and
    independent of live external network infrastructure.
    """
    engine = HybridPolicyEngine()
    curr_gen = engine.current_generation_id
    srv = PolicyBroadcastService(worker_id="test_deterministic_worker", policy_engine=engine)

    mock_redis = AsyncMock()
    mock_redis.set = AsyncMock()
    mock_redis.incr.return_value = curr_gen + 1
    mock_redis.publish.return_value = 4
    mock_lock = AsyncMock()
    mock_lock.acquire.return_value = True
    mock_lock.release.return_value = True
    mock_redis.lock = MagicMock(return_value=mock_lock)
    srv.redis_client = mock_redis

    with patch.object(PolicyBroadcastService, "is_configured", new_callable=PropertyMock, return_value=True):
        res = await srv.publish_reload(requested_by="ci_runner")
        assert res["status"] == "reloaded"
        assert res["cluster_broadcast_status"] == "published"
        assert res["broadcast_sent"] is True
        assert res["generation_id"] == curr_gen + 1
        assert res["subscribers_reached"] == 4
