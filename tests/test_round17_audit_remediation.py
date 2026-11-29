"""
CityLinc Calling Agent — Round 17 Final Audit Remediation Test Suite.
Validates:
1. P1-1: Live Diagnostic False-Positive PASS Fix
   - Fails on zero subscribers when required
   - Fails on HTTP 401/403 or backend offline when required
   - Staging certification mode makes backend & subscribers mandatory
   - Skips offline backend safely only when not required
2. P1-2: Safe Diagnostic Redis Operations
   - Never overwrites canonical AUTHORITATIVE_GEN_KEY or COUNTER_KEY
   - Never publishes diagnostic payloads to production reload channel
   - Isolated keys and cleanup in finally:
   - Non-intrusive PUBSUB NUMSUB inspection
3. P1-3: Automatic Rollback Recovery Wiring
   - Automatically executed during reconciliation/reconnect lifecycle
   - Bounded retries with exponential backoff
   - Strict read-back verification before clearing cluster_consistency_degraded
4. P1-4: Exact Generation Equality Invariant
   - cluster_gen == current_gen -> Ready
   - cluster_gen > current_gen -> Forward reload
   - cluster_gen < current_gen -> Withhold readiness, mark DEGRADED, reject split-brain
"""
import os
import json
import pytest
import asyncio
from unittest.mock import patch, MagicMock, AsyncMock
import urllib.error

from backend.app.services.hybrid_policy_engine import HybridPolicyEngine, ReloadResult
from backend.app.services.policy_broadcast import (
    PolicyBroadcastService,
    AUTHORITATIVE_GEN_KEY,
    RELOAD_CHANNEL,
    CLUSTER_GEN_COUNTER_KEY
)
from scripts.test_live_docker_redis_cluster import (
    run_live_diagnostics,
    PROD_CHANNEL,
    PROD_AUTH_KEY,
    PROD_COUNTER_KEY
)


# ==============================================================================
# SECTION 1: Safe Diagnostic Redis Operations (P1-2)
# ==============================================================================

@pytest.mark.asyncio
async def test_diagnostic_redis_operations_safety_and_cleanup():
    """
    Verifies that running live diagnostics:
    1. NEVER writes to canonical PROD_AUTH_KEY.
    2. NEVER increments canonical PROD_COUNTER_KEY.
    3. NEVER publishes test messages to canonical PROD_CHANNEL.
    4. Cleans up temporary diagnostic keys in finally: block.
    """
    written_keys = {}
    published_channels = {}
    deleted_keys = []

    class MockPubSub:
        async def subscribe(self, channel):
            pass
        async def unsubscribe(self, channel):
            pass
        async def close(self):
            pass
        async def aclose(self):
            pass

    class SafeMockRedis:
        async def ping(self):
            return "PONG"

        async def incr(self, key):
            written_keys[key] = written_keys.get(key, 0) + 1
            return written_keys[key]

        async def set(self, key, val):
            written_keys[key] = val

        async def get(self, key):
            return written_keys.get(key)

        def pubsub(self):
            return MockPubSub()

        async def publish(self, channel, msg):
            published_channels[channel] = published_channels.get(channel, 0) + 1
            return 1

        async def pubsub_numsub(self, channel):
            # Non-intrusive probe
            return [(channel.encode() if isinstance(channel, str) else channel, 2)]

        async def delete(self, *keys):
            deleted_keys.extend(keys)

        async def close(self):
            pass
        async def aclose(self):
            pass

    mock_client = SafeMockRedis()

    with patch("scripts.test_live_docker_redis_cluster.aioredis.from_url", return_value=mock_client), \
         patch("urllib.request.urlopen", side_effect=urllib.error.URLError("Offline")):
        success = await run_live_diagnostics(
            redis_url="redis://mock:6379/0",
            require_backend=False,
            require_subscribers=False
        )

        assert success is True

        # Invariant 1: Canonical keys MUST NOT be touched
        assert PROD_AUTH_KEY not in written_keys, f"Diagnostic script contaminated {PROD_AUTH_KEY}!"
        assert PROD_COUNTER_KEY not in written_keys, f"Diagnostic script contaminated {PROD_COUNTER_KEY}!"
        assert PROD_CHANNEL not in published_channels, f"Diagnostic script published to {PROD_CHANNEL}!"

        # Invariant 2: Temporary keys used and cleaned up
        temp_written = [k for k in written_keys.keys() if "citylinc:diag:" in k]
        assert len(temp_written) >= 2, "Diagnostic did not use isolated temporary keys."
        for tk in temp_written:
            assert tk in deleted_keys, f"Temporary key {tk} was not cleaned up in finally block!"


# ==============================================================================
# SECTION 2: Live Diagnostic False-Positive PASS Remediation (P1-1)
# ==============================================================================

@pytest.mark.asyncio
async def test_diagnostic_fails_on_zero_subscribers_when_required():
    """
    Verifies that when require_subscribers is True, if Redis reports 0 active subscribers
    on PROD_CHANNEL, run_live_diagnostics() returns False.
    """
    class MockPubSub:
        async def subscribe(self, channel): pass
        async def unsubscribe(self, channel): pass
        async def aclose(self): pass

    class MockRedisZeroSubs:
        async def ping(self): return "PONG"
        async def incr(self, k): return 1
        async def set(self, k, v): pass
        async def get(self, k): return json.dumps({"generation_id": 1, "origin": "diagnostics_script"})
        def pubsub(self): return MockPubSub()
        async def publish(self, ch, m): return 1
        async def pubsub_numsub(self, ch):
            return [(ch, 0)]  # ZERO subscribers
        async def delete(self, *k): pass
        async def aclose(self): pass

    with patch("scripts.test_live_docker_redis_cluster.aioredis.from_url", return_value=MockRedisZeroSubs()):
        success = await run_live_diagnostics(
            require_subscribers=True,
            require_backend=False
        )
        assert success is False, "Diagnostic should FAIL when 0 subscribers are found and required!"


@pytest.mark.asyncio
async def test_diagnostic_fails_on_http_401_when_backend_required():
    """
    Verifies that if the backend returns HTTP 401 Unauthorized,
    run_live_diagnostics() returns False (non-zero exit code).
    """
    class MockRedisOk:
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

    http_401_error = urllib.error.HTTPError(
        url="http://127.0.0.1:8000/api/policies/status",
        code=401,
        msg="Unauthorized",
        hdrs={},
        fp=None
    )

    with patch("scripts.test_live_docker_redis_cluster.aioredis.from_url", return_value=MockRedisOk()), \
         patch("urllib.request.urlopen", side_effect=http_401_error):

        success = await run_live_diagnostics(
            require_backend=True,
            require_subscribers=False
        )
        assert success is False, "Diagnostic should FAIL when backend returns HTTP 401 with require_backend=True!"

        # Must also fail when require_backend is False (HTTP 401 is an explicit auth error)
        success_optional = await run_live_diagnostics(
            require_backend=False,
            require_subscribers=False
        )
        assert success_optional is False, "Diagnostic should FAIL on HTTP 401 even if backend is optional!"


@pytest.mark.asyncio
async def test_diagnostic_fails_on_backend_offline_when_backend_required():
    """
    Verifies that if the backend HTTP service is offline and require_backend is True,
    run_live_diagnostics() returns False.
    """
    class MockRedisOk:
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

    with patch("scripts.test_live_docker_redis_cluster.aioredis.from_url", return_value=MockRedisOk()), \
         patch("urllib.request.urlopen", side_effect=urllib.error.URLError("Connection refused")):

        success = await run_live_diagnostics(
            require_backend=True,
            require_subscribers=False
        )
        assert success is False, "Diagnostic should FAIL when backend is offline and require_backend=True!"


@pytest.mark.asyncio
async def test_diagnostic_staging_certification_enforces_mandatory_checks():
    """
    Verifies that staging_certification=True automatically enforces mandatory backend
    and subscriber verification.
    """
    class MockRedisOk:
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
        async def pubsub_numsub(self, ch): return [(ch, 0)]  # 0 subscribers
        async def delete(self, *k): pass
        async def aclose(self): pass

    with patch("scripts.test_live_docker_redis_cluster.aioredis.from_url", return_value=MockRedisOk()):
        # Staging certification mode must reject 0 subscribers
        success = await run_live_diagnostics(staging_certification=True)
        assert success is False, "Staging certification mode MUST fail when 0 subscribers are present!"


# ==============================================================================
# SECTION 3: Wire Automatic Rollback Recovery (P1-3)
# ==============================================================================

@pytest.mark.asyncio
async def test_automatic_rollback_recovery_on_reconcile():
    """
    Verifies that if an unresolved rollback is pending, _reconcile_authoritative_generation()
    AUTOMATICALLY executes reconcile_unresolved_rollback() with bounded retry and read-back verification.
    """
    engine = HybridPolicyEngine()
    srv = PolicyBroadcastService(worker_id="test_auto_rollback_worker", policy_engine=engine)

    # Simulate pending unresolved rollback from previous failure
    srv.cluster_consistency_degraded = True
    srv.unresolved_reconciliation = {
        "previous_generation": 4,
        "allocated_generation": 5,
        "rollback_error": "Connection reset",
        "resolved": False
    }

    stored_kv = {
        AUTHORITATIVE_GEN_KEY: json.dumps({"generation_id": 5})
    }

    class MockRedisWithRecovery:
        def lock(self, name, timeout=10.0, blocking_timeout=5.0):
            l = AsyncMock()
            l.acquire.return_value = True
            l.release.return_value = True
            return l

        async def get(self, key):
            return stored_kv.get(key)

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

    srv.redis_client = MockRedisWithRecovery()

    # Reconcile should automatically recover the unresolved rollback
    success = await srv._reconcile_authoritative_generation()

    assert success is True
    assert srv.cluster_consistency_degraded is False
    assert srv.unresolved_reconciliation["resolved"] is True
    # Verify key was written back to Redis
    assert AUTHORITATIVE_GEN_KEY in stored_kv
    data = json.loads(stored_kv[AUTHORITATIVE_GEN_KEY])
    assert data["generation_id"] == 4
    assert data["reverted_due_to"] == "authoritative_rollback_recovery"


@pytest.mark.asyncio
async def test_automatic_rollback_recovery_failure_retains_degraded():
    """
    Verifies that if Redis fails during automatic rollback recovery,
    the worker strictly remains degraded, readiness events are cleared, and False is returned.
    """
    engine = HybridPolicyEngine()
    srv = PolicyBroadcastService(worker_id="test_auto_rollback_fail_worker", policy_engine=engine)

    srv.cluster_consistency_degraded = True
    srv.unresolved_reconciliation = {
        "previous_generation": 4,
        "allocated_generation": 5,
        "rollback_error": "Initial failure",
        "resolved": False
    }

    mock_failing_redis = AsyncMock()
    mock_failing_redis.set.side_effect = ConnectionError("Redis cluster unreachable")
    srv.redis_client = mock_failing_redis

    success = await srv._reconcile_authoritative_generation(max_retries=2)

    assert success is False
    assert srv.cluster_consistency_degraded is True
    assert srv.is_degraded is True
    assert srv._generation_ready_event.is_set() is False
    assert "Automatic rollback recovery failed" in srv.last_error


@pytest.mark.asyncio
async def test_reconcile_unresolved_rollback_strict_readback_verification():
    """
    Verifies that reconcile_unresolved_rollback() verifies the written value via get().
    If get() returns mismatched data, recovery fails and remains degraded.
    """
    srv = PolicyBroadcastService(worker_id="test_readback_verify_worker")
    srv.cluster_consistency_degraded = True
    srv.unresolved_reconciliation = {
        "previous_generation": 2,
        "allocated_generation": 3,
        "resolved": False
    }

    stored_readback = {
        AUTHORITATIVE_GEN_KEY: json.dumps({"generation_id": 3})
    }

    class MockRedisReadbackMismatch:
        def lock(self, name, timeout=10.0, blocking_timeout=5.0):
            l = AsyncMock()
            l.acquire.return_value = True
            l.release.return_value = True
            return l

        async def get(self, key):
            # Read-back verification returns mismatched generation 999
            return json.dumps({"generation_id": 999})

        def pipeline(self, transaction=True):
            class MP:
                async def watch(self, k): pass
                async def get(self, k): return stored_readback.get(k)
                def multi(self): pass
                def set(self, k, v): pass
                async def execute(self): return [True]
                async def unwatch(self): pass
                async def reset(self): pass
            return MP()

    srv.redis_client = MockRedisReadbackMismatch()

    recovered = await srv.reconcile_unresolved_rollback(max_retries=1)

    assert recovered is False
    assert srv.cluster_consistency_degraded is True
    assert srv.unresolved_reconciliation["resolved"] is False
    assert "Verification mismatch" in srv.unresolved_reconciliation["rollback_error"]


# ==============================================================================
# SECTION 4: Exact Generation Equality Invariants (P1-4)
# ==============================================================================

@pytest.mark.asyncio
async def test_exact_generation_equality_when_cluster_matches():
    """
    Invariant A: cluster_gen == current_gen -> Ready, not degraded.
    """
    engine = HybridPolicyEngine()
    curr_gen = engine.current_generation_id
    srv = PolicyBroadcastService(worker_id="test_exact_match_worker", policy_engine=engine)

    mock_redis = AsyncMock()
    mock_redis.get.return_value = json.dumps({"generation_id": curr_gen})
    srv.redis_client = mock_redis

    success = await srv._reconcile_authoritative_generation()
    assert success is True
    assert srv._generation_ready_event.is_set() is True
    assert srv.is_degraded is False
    assert srv.last_error is None


@pytest.mark.asyncio
async def test_exact_generation_equality_when_cluster_ahead():
    """
    Invariant B: cluster_gen > current_gen -> Stale worker forward reconciles.
    """
    engine = HybridPolicyEngine()
    curr_gen = engine.current_generation_id
    target_gen = curr_gen + 1
    srv = PolicyBroadcastService(worker_id="test_forward_reconcile_worker", policy_engine=engine)

    mock_redis = AsyncMock()
    mock_redis.get.return_value = json.dumps({"generation_id": target_gen})
    srv.redis_client = mock_redis

    orig_reload = engine.reload_policies
    with patch.object(engine, "reload_policies", side_effect=lambda **kw: orig_reload(**kw)):
        success = await srv._reconcile_authoritative_generation()
        assert success is True
        assert engine.current_generation_id == target_gen
        assert srv._generation_ready_event.is_set() is True
        assert srv.is_degraded is False


@pytest.mark.asyncio
async def test_exact_generation_equality_when_local_ahead_of_cluster():
    """
    Invariant C (CRITICAL Round 17):
    cluster_gen < current_gen -> Local worker drifted ahead of cluster store!
    Must STRICTLY withhold readiness, clear events, mark worker DEGRADED, and log drift error.
    """
    engine = HybridPolicyEngine()
    # Advance engine to generation 10
    engine.reload_policies(target_generation=10)
    assert engine.current_generation_id == 10

    srv = PolicyBroadcastService(worker_id="test_drifted_worker", policy_engine=engine)

    # Redis cluster authoritative generation is only 5
    mock_redis = AsyncMock()
    mock_redis.get.return_value = json.dumps({"generation_id": 5})
    srv.redis_client = mock_redis

    success = await srv._reconcile_authoritative_generation()

    # STRICT FAIL-CLOSED ASSERTIONS
    assert success is False, "Drifted local worker should NOT succeed reconciliation!"
    assert srv.is_degraded is True
    assert srv._generation_ready_event.is_set() is False
    assert srv._ready_event.is_set() is False
    assert "Cluster generation drift detected" in srv.last_error
    assert "withholding readiness to prevent split-brain" in srv.last_error.lower()
