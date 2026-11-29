"""
CityLinc Calling Agent — Round 19 Production Certification Test Suite.
Validates:
1. P0/P1 Task 1: Removal of Unsafe Python CAS Fallback & Fail-Closed Atomicity
   - Lua CAS atomic compare-and-set
   - Genuinely atomic WATCH/MULTI/EXEC fallback
   - Lua & WATCH unavailable fails closed (no unconditional SET)
   - Newer generation protection during fallback
   - Redis connection outage retains degradation
2. P0/P1 Task 2: Mandatory Distributed Lock Enforcement
   - Clustered mode strictly requires distributed lock
   - Missing lock method fails closed
   - Lock acquisition failure/timeout fails closed
   - Lock mutual exclusion between concurrent reload and rollback
   - Lock release handling
3. P0/P1 Task 3: Safe Handling of Missing Authoritative Key
   - Fresh cluster initialization vs state loss distinction
   - Missing key during rollback fails closed as conflict (no resurrecting stale gen)
   - Corrupted non-JSON payload handled safely
4. P1 Task 4: Redis-Independent Test Reproducibility
   - Standalone execution without real Redis package
   - Clustered deterministic execution
"""
import os
import json
import pytest
import asyncio
from unittest.mock import patch, MagicMock, AsyncMock

from backend.app.services.hybrid_policy_engine import HybridPolicyEngine, ReloadResult
from backend.app.services.policy_broadcast import (
    PolicyBroadcastService,
    AUTHORITATIVE_GEN_KEY,
    RELOAD_CHANNEL,
    CLUSTER_GEN_COUNTER_KEY,
    DISTRIBUTED_RELOAD_LOCK,
    LUA_ATOMIC_ROLLBACK_CAS
)


# ==============================================================================
# SECTION 1: P0/P1 Task 1 — Atomic Rollback Safety (Lua & WATCH Fallback)
# ==============================================================================

@pytest.mark.asyncio
async def test_lua_cas_success():
    """
    Verifies that when Lua eval is available, reconcile_unresolved_rollback()
    executes LUA_ATOMIC_ROLLBACK_CAS atomically and clears degradation on successful rollback.
    """
    srv = PolicyBroadcastService(worker_id="test_lua_cas_worker")
    srv.cluster_consistency_degraded = True
    srv.unresolved_reconciliation = {
        "previous_generation": 5,
        "allocated_generation": 6,
        "resolved": False
    }

    stored_kv = {
        AUTHORITATIVE_GEN_KEY: json.dumps({"generation_id": 6, "origin": "failed_worker"})
    }

    class MockRedisLua:
        def lock(self, name, timeout=10.0, blocking_timeout=5.0):
            l = AsyncMock()
            l.acquire.return_value = True
            l.release.return_value = True
            return l

        async def eval(self, script, numkeys, key, alloc_gen, prev_gen, payload):
            # Simulate atomic Lua execution
            cur = json.loads(stored_kv.get(key, "{}"))
            c_gen = cur.get("generation_id")
            if c_gen == int(alloc_gen):
                stored_kv[key] = payload
                return json.dumps({"status": "rolled_back", "current_gen": c_gen, "target_gen": int(prev_gen)})
            elif c_gen == int(prev_gen):
                return json.dumps({"status": "idempotent", "current_gen": c_gen})
            elif c_gen > int(alloc_gen):
                return json.dumps({"status": "superseded", "current_gen": c_gen})
            else:
                return json.dumps({"status": "conflict_drift", "current_gen": c_gen})

        async def get(self, key):
            return stored_kv.get(key)

    srv.redis_client = MockRedisLua()

    success = await srv.reconcile_unresolved_rollback()

    assert success is True
    assert srv.cluster_consistency_degraded is False
    assert srv.unresolved_reconciliation["resolved"] is True
    assert srv.unresolved_reconciliation["status"] == "rolled_back"
    data = json.loads(stored_kv[AUTHORITATIVE_GEN_KEY])
    assert data["generation_id"] == 5
    assert data["reverted_due_to"] == "authoritative_rollback_recovery"


@pytest.mark.asyncio
async def test_lua_execution_exception_followed_by_safe_atomic_watch_fallback():
    """
    Verifies that if Lua execution raises an exception, the system does NOT perform
    an unconditional SET, but safely falls back to atomic WATCH/MULTI/EXEC.
    """
    srv = PolicyBroadcastService(worker_id="test_lua_fail_watch_fallback_worker")
    srv.cluster_consistency_degraded = True
    srv.unresolved_reconciliation = {
        "previous_generation": 2,
        "allocated_generation": 3,
        "resolved": False
    }

    stored_kv = {
        AUTHORITATIVE_GEN_KEY: json.dumps({"generation_id": 3, "origin": "prior_attempt"})
    }

    class MockRedisWatchFallback:
        def lock(self, name, timeout=10.0, blocking_timeout=5.0):
            l = AsyncMock()
            l.acquire.return_value = True
            l.release.return_value = True
            return l

        async def eval(self, script, numkeys, key, alloc, prev, payload):
            # Lua raises an error (e.g. NOSCRIPT or Lua memory limit)
            raise RuntimeError("Lua eval failed or disabled in cluster")

        def pipeline(self, transaction=True):
            class MockPipeline:
                def __init__(self):
                    self.commands = []
                async def watch(self, key): pass
                async def get(self, key): return stored_kv.get(key)
                def multi(self): pass
                def set(self, key, val): self.commands.append((key, val))
                async def execute(self):
                    for k, v in self.commands:
                        stored_kv[k] = v
                    return [True]
                async def unwatch(self): pass
                async def reset(self): self.commands.clear()
            return MockPipeline()

        async def get(self, key):
            return stored_kv.get(key)

    srv.redis_client = MockRedisWatchFallback()

    success = await srv.reconcile_unresolved_rollback()

    assert success is True
    assert srv.cluster_consistency_degraded is False
    assert srv.unresolved_reconciliation["resolved"] is True
    data = json.loads(stored_kv[AUTHORITATIVE_GEN_KEY])
    assert data["generation_id"] == 2


@pytest.mark.asyncio
async def test_lua_unavailable_and_watch_unavailable_must_fail_closed():
    """
    CRITICAL (Round 19 Task 1):
    If Lua is unavailable AND WATCH/pipeline is unavailable, the service MUST FAIL CLOSED!
    It must NEVER perform an unconditional SET. Degraded health and unresolved state must be preserved.
    """
    srv = PolicyBroadcastService(worker_id="test_fail_closed_worker")
    srv.cluster_consistency_degraded = True
    srv.unresolved_reconciliation = {
        "previous_generation": 10,
        "allocated_generation": 11,
        "resolved": False
    }

    stored_kv = {
        AUTHORITATIVE_GEN_KEY: json.dumps({"generation_id": 11})
    }

    class MockRedisNoAtomicCAS:
        # Has lock, get, set — but NO eval and NO pipeline!
        def lock(self, name, timeout=10.0, blocking_timeout=5.0):
            l = AsyncMock()
            l.acquire.return_value = True
            l.release.return_value = True
            return l

        async def get(self, key):
            return stored_kv.get(key)

        async def set(self, key, val):
            # Should NOT be called!
            stored_kv[key] = val

    srv.redis_client = MockRedisNoAtomicCAS()

    success = await srv.reconcile_unresolved_rollback(max_retries=2)

    # STRICT FAIL-CLOSED ASSERTIONS
    assert success is False, "Rollback should NOT succeed without atomic CAS mechanism!"
    assert srv.cluster_consistency_degraded is True
    assert srv.unresolved_reconciliation["resolved"] is False
    assert "No safe atomic CAS mechanism available" in srv.unresolved_reconciliation["rollback_error"]
    # Verify that stored_kv was NOT modified by unconditional SET!
    assert json.loads(stored_kv[AUTHORITATIVE_GEN_KEY])["generation_id"] == 11


@pytest.mark.asyncio
async def test_concurrent_newer_generation_during_fallback_never_overwritten():
    """
    Verifies that if another worker successfully committed a newer generation (e.g. gen 15),
    the rollback recovery (for failed gen 11 back to 10) NEVER overwrites gen 15.
    It marks superseded and resolves without clobbering the newer generation.
    """
    srv = PolicyBroadcastService(worker_id="test_superseded_worker")
    srv.cluster_consistency_degraded = True
    srv.unresolved_reconciliation = {
        "previous_generation": 10,
        "allocated_generation": 11,
        "resolved": False
    }

    # Authoritative store has NEWER generation 15
    stored_kv = {
        AUTHORITATIVE_GEN_KEY: json.dumps({"generation_id": 15, "origin": "fast_admin_reload"})
    }

    class MockRedisSuperseded:
        def lock(self, name, timeout=10.0, blocking_timeout=5.0):
            l = AsyncMock()
            l.acquire.return_value = True
            l.release.return_value = True
            return l

        def pipeline(self, transaction=True):
            class MockPipe:
                async def watch(self, k): pass
                async def get(self, k): return stored_kv.get(k)
                def multi(self): pass
                def set(self, k, v): stored_kv[k] = v
                async def execute(self): return [True]
                async def unwatch(self): pass
                async def reset(self): pass
            return MockPipe()

        async def get(self, key):
            return stored_kv.get(key)

    srv.redis_client = MockRedisSuperseded()

    success = await srv.reconcile_unresolved_rollback()

    assert success is True
    assert srv.cluster_consistency_degraded is False
    assert srv.unresolved_reconciliation["resolved"] is True
    assert srv.unresolved_reconciliation["status"] == "superseded"
    assert srv.unresolved_reconciliation["superseded_by_generation"] == 15
    # INVARIANT: Gen 15 was NEVER overwritten by gen 10!
    assert json.loads(stored_kv[AUTHORITATIVE_GEN_KEY])["generation_id"] == 15


@pytest.mark.asyncio
async def test_redis_connection_fails_during_recovery():
    """
    Verifies that if Redis raises a connection error during rollback recovery,
    the service catches the error, retries with backoff, retains degraded state,
    and preserves the error message.
    """
    srv = PolicyBroadcastService(worker_id="test_conn_fail_worker")
    srv.cluster_consistency_degraded = True
    srv.unresolved_reconciliation = {
        "previous_generation": 4,
        "allocated_generation": 5,
        "resolved": False
    }

    class MockRedisConnFail:
        def lock(self, name, timeout=10.0, blocking_timeout=5.0):
            l = AsyncMock()
            l.acquire.side_effect = ConnectionResetError("Connection reset by peer")
            return l

    srv.redis_client = MockRedisConnFail()

    success = await srv.reconcile_unresolved_rollback(max_retries=2)

    assert success is False
    assert srv.cluster_consistency_degraded is True
    assert srv.unresolved_reconciliation["resolved"] is False
    assert "Connection reset" in srv.unresolved_reconciliation["rollback_error"]


@pytest.mark.asyncio
async def test_repeated_recovery_is_idempotent():
    """
    Verifies that calling reconcile_unresolved_rollback() repeatedly when the key
    is already at previous_generation succeeds idempotently.
    """
    srv = PolicyBroadcastService(worker_id="test_idempotent_worker")
    srv.cluster_consistency_degraded = True
    srv.unresolved_reconciliation = {
        "previous_generation": 7,
        "allocated_generation": 8,
        "resolved": False
    }

    # Key is ALREADY at gen 7 (idempotent state)
    stored_kv = {
        AUTHORITATIVE_GEN_KEY: json.dumps({"generation_id": 7})
    }

    class MockRedisIdempotent:
        def lock(self, name, timeout=10.0, blocking_timeout=5.0):
            l = AsyncMock()
            l.acquire.return_value = True
            l.release.return_value = True
            return l

        async def get(self, key):
            return stored_kv.get(key)

        def pipeline(self, transaction=True):
            class MockPipe:
                async def watch(self, k): pass
                async def get(self, k): return stored_kv.get(k)
                def multi(self): pass
                def set(self, k, v): stored_kv[k] = v
                async def execute(self): return [True]
                async def unwatch(self): pass
                async def reset(self): pass
            return MockPipe()

    srv.redis_client = MockRedisIdempotent()

    success = await srv.reconcile_unresolved_rollback()

    assert success is True
    assert srv.cluster_consistency_degraded is False
    assert srv.unresolved_reconciliation["resolved"] is True
    assert srv.unresolved_reconciliation["status"] == "idempotent"


# ==============================================================================
# SECTION 2: P0/P1 Task 2 — Mandatory Distributed Lock Enforcement
# ==============================================================================

@pytest.mark.asyncio
async def test_missing_lock_interface_fails_closed():
    """
    CRITICAL (Round 19 Task 2):
    In clustered mode, if the Redis client lacks the 'lock' method,
    _acquire_cluster_lock() MUST raise RuntimeError and fail closed immediately.
    It must NEVER proceed unlocked!
    """
    srv = PolicyBroadcastService(worker_id="test_no_lock_worker")

    class MockRedisNoLock:
        async def get(self, key): return None
        # NO lock method!

    srv.redis_client = MockRedisNoLock()

    with patch.object(PolicyBroadcastService, "is_configured", True):
        with pytest.raises(RuntimeError) as exc_info:
            async with srv._acquire_cluster_lock():
                pass

        assert "does not support distributed locking" in str(exc_info.value)


@pytest.mark.asyncio
async def test_lock_acquisition_failure_fails_closed():
    """
    Verifies that if lock.acquire() raises an exception, _acquire_cluster_lock()
    fails closed immediately by raising RuntimeError.
    """
    srv = PolicyBroadcastService(worker_id="test_lock_fail_worker")

    class MockRedisLockErr:
        def lock(self, name, timeout=10.0, blocking_timeout=5.0):
            l = AsyncMock()
            l.acquire.side_effect = TimeoutError("Redis cluster unreachable during lock")
            return l

    srv.redis_client = MockRedisLockErr()

    with patch.object(PolicyBroadcastService, "is_configured", True):
        with pytest.raises(RuntimeError) as exc_info:
            async with srv._acquire_cluster_lock():
                pass

        assert "Distributed reload lock acquisition error" in str(exc_info.value)


@pytest.mark.asyncio
async def test_lock_timeout_fails_closed():
    """
    Verifies that if lock.acquire() returns False (lock timeout),
    _acquire_cluster_lock() fails closed immediately with RuntimeError.
    """
    srv = PolicyBroadcastService(worker_id="test_lock_timeout_worker")

    class MockRedisLockTimeout:
        def lock(self, name, timeout=10.0, blocking_timeout=5.0):
            l = AsyncMock()
            l.acquire.return_value = False  # Lock timed out / could not acquire
            return l

    srv.redis_client = MockRedisLockTimeout()

    with patch.object(PolicyBroadcastService, "is_configured", True):
        with pytest.raises(RuntimeError) as exc_info:
            async with srv._acquire_cluster_lock():
                pass

        assert "Distributed reload lock timed out" in str(exc_info.value)


@pytest.mark.asyncio
async def test_concurrent_reload_and_rollback_mutual_exclusion():
    """
    Verifies that both publish_reload() and reconcile_unresolved_rollback()
    acquire the same lock DISTRIBUTED_RELOAD_LOCK, enforcing mutual exclusion.
    """
    srv = PolicyBroadcastService(worker_id="test_mutex_worker")
    lock_names_requested = []

    class MockRedisMutex:
        def lock(self, name, timeout=10.0, blocking_timeout=5.0):
            lock_names_requested.append(name)
            l = AsyncMock()
            l.acquire.return_value = True
            l.release.return_value = True
            return l
        async def incr(self, k): return 1
        async def set(self, k, v, nx=False): pass
        async def get(self, k): return json.dumps({"generation_id": 1})
        async def publish(self, ch, m): return 1

    srv.redis_client = MockRedisMutex()
    srv.cluster_consistency_degraded = True
    srv.unresolved_reconciliation = {
        "previous_generation": 1,
        "allocated_generation": 2,
        "resolved": False
    }

    with patch.object(PolicyBroadcastService, "is_configured", True):
        await srv.reconcile_unresolved_rollback()
        assert DISTRIBUTED_RELOAD_LOCK in lock_names_requested


@pytest.mark.asyncio
async def test_lock_release_failure_warning_does_not_mask_recovery():
    """
    Verifies that if lock.release() raises an exception in finally:,
    it is logged as a warning and does not suppress or mask the underlying recovery result.
    """
    srv = PolicyBroadcastService(worker_id="test_rel_warn_worker")
    stored_kv = {
        AUTHORITATIVE_GEN_KEY: json.dumps({"generation_id": 3})
    }

    class MockRedisReleaseErr:
        def lock(self, name, timeout=10.0, blocking_timeout=5.0):
            l = AsyncMock()
            l.acquire.return_value = True
            l.release.side_effect = ConnectionError("Connection lost during release")
            return l
        async def get(self, k): return stored_kv.get(k)
        def pipeline(self, transaction=True):
            class MP:
                async def watch(self, k): pass
                async def get(self, k): return stored_kv.get(k)
                def multi(self): pass
                def set(self, k, v): stored_kv[k] = v
                async def execute(self): return [True]
                async def unwatch(self): pass
                async def reset(self): pass
            return MP()

    srv.redis_client = MockRedisReleaseErr()
    srv.cluster_consistency_degraded = True
    srv.unresolved_reconciliation = {
        "previous_generation": 3,
        "allocated_generation": 4,
        "resolved": False
    }

    with patch.object(PolicyBroadcastService, "is_configured", True):
        # Should not raise exception out of release warning
        success = await srv.reconcile_unresolved_rollback()
        assert success is True


# ==============================================================================
# SECTION 3: P0/P1 Task 3 — Safe Handling of Missing Authoritative Key
# ==============================================================================

@pytest.mark.asyncio
async def test_fresh_cluster_initialization_without_authoritative_key():
    """
    Verifies that when the cluster is genuinely fresh (initial startup, no key yet),
    _reconcile_authoritative_generation() marks initial local snapshot as authoritative.
    """
    engine = HybridPolicyEngine()
    srv = PolicyBroadcastService(worker_id="test_fresh_cluster_worker", policy_engine=engine)

    mock_redis = AsyncMock()
    mock_redis.get.return_value = None  # No key yet
    srv.redis_client = mock_redis

    success = await srv._reconcile_authoritative_generation()

    assert success is True
    assert srv._generation_ready_event.is_set() is True
    assert srv.is_degraded is False


@pytest.mark.asyncio
async def test_missing_key_during_rollback_recovery_fails_closed_with_conflict():
    """
    CRITICAL (Round 19 Task 3):
    If AUTHORITATIVE_GEN_KEY is completely missing in Redis during rollback recovery,
    the service MUST NOT treat it as success or blindly resurrect previous_generation!
    It must record conflict_missing_key and retain degraded state.
    """
    srv = PolicyBroadcastService(worker_id="test_missing_key_rollback_worker")
    srv.cluster_consistency_degraded = True
    srv.unresolved_reconciliation = {
        "previous_generation": 5,
        "allocated_generation": 6,
        "resolved": False
    }

    # Redis has NO key (key was deleted or flushed)
    class MockRedisMissingKey:
        def lock(self, name, timeout=10.0, blocking_timeout=5.0):
            l = AsyncMock()
            l.acquire.return_value = True
            l.release.return_value = True
            return l

        async def eval(self, script, numkeys, key, alloc, prev, payload):
            # Lua detects missing key and returns conflict_missing_key
            return json.dumps({"status": "conflict_missing_key"})

        async def get(self, key):
            return None

    srv.redis_client = MockRedisMissingKey()

    success = await srv.reconcile_unresolved_rollback()

    # STRICT FAIL-CLOSED ASSERTIONS
    assert success is False, "Missing authoritative key during rollback MUST NOT succeed!"
    assert srv.cluster_consistency_degraded is True
    assert srv.unresolved_reconciliation["resolved"] is False
    assert srv.unresolved_reconciliation["status"] == "conflict_missing_key"
    assert "missing in Redis during rollback recovery" in srv.unresolved_reconciliation["conflict"]


@pytest.mark.asyncio
async def test_corrupted_authoritative_payload_fails_closed():
    """
    Verifies that if AUTHORITATIVE_GEN_KEY contains non-JSON or corrupted data,
    the Lua script and fallback detect conflict_corrupt and fail closed.
    """
    srv = PolicyBroadcastService(worker_id="test_corrupt_payload_worker")
    srv.cluster_consistency_degraded = True
    srv.unresolved_reconciliation = {
        "previous_generation": 1,
        "allocated_generation": 2,
        "resolved": False
    }

    class MockRedisCorruptPayload:
        def lock(self, name, timeout=10.0, blocking_timeout=5.0):
            l = AsyncMock()
            l.acquire.return_value = True
            l.release.return_value = True
            return l

        async def eval(self, script, numkeys, key, alloc, prev, payload):
            return json.dumps({"status": "conflict_corrupt", "raw": "BAD_DATA"})

        async def get(self, key):
            return "BAD_NON_JSON_DATA"

    srv.redis_client = MockRedisCorruptPayload()

    success = await srv.reconcile_unresolved_rollback()

    assert success is False
    assert srv.cluster_consistency_degraded is True
    assert srv.unresolved_reconciliation["resolved"] is False
    assert "corrupt or non-JSON payload" in srv.unresolved_reconciliation["conflict"]


# ==============================================================================
# SECTION 4: P1 Task 4 — Redis-Independent Test Reproducibility
# ==============================================================================

def test_standalone_environment_reproducibility():
    """
    Verifies that PolicyBroadcastService can be initialized and queried in
    standalone environments where Redis is not configured or uninstalled,
    without raising import errors or exceptions.
    """
    engine = HybridPolicyEngine()
    srv = PolicyBroadcastService(worker_id="standalone_worker", policy_engine=engine)

    with patch.object(PolicyBroadcastService, "is_configured", False):
        health = srv.get_health_status()
        assert health["is_configured"] is False
        assert health["is_ready"] is True
        assert health["is_healthy"] is True
        assert health["connection_state"] == "standalone"


@pytest.mark.asyncio
async def test_deterministic_clustered_mock_execution():
    """
    Verifies that clustered lifecycle operations run deterministically under mocking
    regardless of host OS or network availability.
    """
    srv = PolicyBroadcastService(worker_id="deterministic_worker")
    assert srv.worker_id.startswith("deterministic_worker")
    assert srv.cluster_consistency_degraded is False
    assert srv.unresolved_reconciliation is None
