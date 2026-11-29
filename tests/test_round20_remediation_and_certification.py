"""
Round 20 Dedicated Autonomous Production Remediation & Certification Suite.
Validates:
1. Redis Exception Transparency: Original infrastructure exceptions (ConnectionResetError,
   TimeoutError, ConnectionError) are strictly preserved and never masked by generic messages.
2. Diagnostic Import & Mock Patch Compatibility: scripts.test_live_docker_redis_cluster
   is independently importable and patchable via aioredis.from_url even in environments
   where the real Redis package is absent.
3. Distributed Lock Enforcement: Mandatory distributed locking, mutual exclusion under contention,
   and fail-closed lock timeout.
4. Genuinely Atomic CAS: Lua primary CAS and WATCH/MULTI/EXEC optimistic pipeline fallback.
5. Missing Key Safety: Missing authoritative key fails closed with conflict_missing_key.
6. Docker Process Inventory: Confirms exact 4-worker detection with resource_tracker filtering.
7. Credential Masking & Standalone Determinism.
"""
import os
import sys
import json
import asyncio
import types
from unittest.mock import AsyncMock, patch, MagicMock
import pytest

from backend.app.services.policy_broadcast import (
    PolicyBroadcastService,
    AUTHORITATIVE_GEN_KEY,
    DISTRIBUTED_RELOAD_LOCK,
    LUA_ATOMIC_ROLLBACK_CAS
)
import scripts.test_live_docker_redis_cluster as diag


# ==============================================================================
# SECTION 1: REDIS EXCEPTION TRANSPARENCY & PRESERVATION
# ==============================================================================

@pytest.mark.asyncio
async def test_round20_redis_connection_reset_preserves_original_exception():
    """
    Verifies that when a Redis connection reset occurs during rollback recovery,
    the service captures and preserves the original 'Connection reset by peer' exception,
    maintains cluster_consistency_degraded=True, and does not mask the error.
    """
    srv = PolicyBroadcastService(worker_id="r20_conn_reset_worker")
    srv.cluster_consistency_degraded = True
    srv.unresolved_reconciliation = {
        "previous_generation": 4,
        "allocated_generation": 5,
        "resolved": False
    }

    class MockConnResetRedis:
        def lock(self, name, timeout=10.0, blocking_timeout=5.0):
            l = AsyncMock()
            l.acquire.side_effect = ConnectionResetError("Connection reset by peer")
            return l

    srv.redis_client = MockConnResetRedis()

    success = await srv.reconcile_unresolved_rollback(max_retries=2)

    assert success is False
    assert srv.cluster_consistency_degraded is True
    assert srv.unresolved_reconciliation["resolved"] is False
    err_str = srv.unresolved_reconciliation.get("rollback_error", "")
    assert "Connection reset by peer" in err_str, f"Expected 'Connection reset by peer' in error, got: {err_str}"


@pytest.mark.asyncio
async def test_round20_redis_timeout_during_cas_preserves_original_exception():
    """
    Verifies that when an operation inside the lock raises a TimeoutError,
    the recovery logic retries, fails closed, and preserves the original TimeoutError.
    """
    srv = PolicyBroadcastService(worker_id="r20_timeout_worker")
    srv.cluster_consistency_degraded = True
    srv.unresolved_reconciliation = {
        "previous_generation": 8,
        "allocated_generation": 9,
        "resolved": False
    }

    class MockTimeoutRedis:
        def lock(self, name, timeout=10.0, blocking_timeout=5.0):
            l = AsyncMock()
            l.acquire.return_value = True
            l.release.return_value = True
            return l

        async def eval(self, *args, **kwargs):
            raise TimeoutError("Redis socket read timeout during Lua eval")

    srv.redis_client = MockTimeoutRedis()

    success = await srv.reconcile_unresolved_rollback(max_retries=2)

    assert success is False
    assert srv.cluster_consistency_degraded is True
    assert srv.unresolved_reconciliation["resolved"] is False
    err_str = srv.unresolved_reconciliation.get("rollback_error", "")
    assert "Redis socket read timeout" in err_str, f"Expected timeout in error, got: {err_str}"


@pytest.mark.asyncio
async def test_round20_redis_unavailable_during_lock_acquisition_preserves_error():
    """
    Verifies that when Redis is completely unavailable during lock acquisition,
    the ConnectionError is preserved in rollback_error.
    """
    srv = PolicyBroadcastService(worker_id="r20_outage_worker")
    srv.cluster_consistency_degraded = True
    srv.unresolved_reconciliation = {
        "previous_generation": 1,
        "allocated_generation": 2,
        "resolved": False
    }

    class MockOutageRedis:
        def lock(self, name, timeout=10.0, blocking_timeout=5.0):
            l = AsyncMock()
            l.acquire.side_effect = ConnectionError("Redis cluster unreachable")
            return l

    srv.redis_client = MockOutageRedis()

    success = await srv.reconcile_unresolved_rollback(max_retries=2)

    assert success is False
    assert srv.cluster_consistency_degraded is True
    err_str = srv.unresolved_reconciliation.get("rollback_error", "")
    assert "Redis cluster unreachable" in err_str


# ==============================================================================
# SECTION 2: DIAGNOSTIC IMPORT & MOCK PATCH COMPATIBILITY
# ==============================================================================

def test_round20_diagnostic_module_exposes_patchable_aioredis_attribute():
    """
    Verifies that scripts.test_live_docker_redis_cluster exposes an aioredis attribute
    with from_url, enabling clean unittest.mock.patching regardless of whether
    the real redis package is installed.
    """
    assert hasattr(diag, "aioredis"), "Diagnostic module must expose aioredis attribute"
    assert hasattr(diag.aioredis, "from_url"), "aioredis attribute must expose from_url"


@pytest.mark.asyncio
async def test_round20_diagnostic_patch_aioredis_from_url_succeeds():
    """
    Verifies that patching scripts.test_live_docker_redis_cluster.aioredis.from_url
    executes without AttributeError and injects the mock client.
    """
    kv_store = {}
    mock_client = AsyncMock()
    mock_client.ping.return_value = True
    mock_client.incr.side_effect = [1, 2]
    async def mock_set(k, v): kv_store[k] = v; return True
    async def mock_get(k): return kv_store.get(k)
    mock_client.set.side_effect = mock_set
    mock_client.get.side_effect = mock_get
    mock_client.delete.return_value = 1
    mock_sub = AsyncMock()
    mock_sub.subscribe.return_value = None
    mock_sub.unsubscribe.return_value = None
    mock_sub.aclose.return_value = None
    mock_client.pubsub = MagicMock(return_value=mock_sub)
    mock_client.publish.return_value = 1
    mock_client.pubsub_numsub.return_value = [(diag.PROD_CHANNEL, 4)]

    with patch("scripts.test_live_docker_redis_cluster.aioredis.from_url", return_value=mock_client), \
         patch("urllib.request.urlopen", side_effect=Exception("Offline")):
        success = await diag.run_live_diagnostics(
            redis_url="redis://mock:6379/0",
            require_backend=False,
            require_subscribers=True,
            min_subscribers=4
        )
        assert success is True
        mock_client.ping.assert_called_once()


# ==============================================================================
# SECTION 3: DISTRIBUTED LOCK MUTUAL EXCLUSION & IS_CONFIGURED
# ==============================================================================

def test_round20_is_configured_true_with_mock_client_even_when_has_redis_false():
    """
    Verifies that PolicyBroadcastService.is_configured returns True whenever
    redis_client is provided, even if HAS_REDIS is False (in Redis-disabled test environments).
    """
    srv = PolicyBroadcastService(worker_id="r20_config_worker")
    srv.redis_client = AsyncMock()
    with patch("backend.app.services.policy_broadcast.HAS_REDIS", False):
        assert srv.is_configured is True


@pytest.mark.asyncio
async def test_round20_lock_mutual_exclusion_under_contention():
    """
    Verifies that when another process holds the distributed lock,
    reconcile_unresolved_rollback fails closed without modifying state.
    """
    srv = PolicyBroadcastService(worker_id="r20_contention_worker")
    srv.cluster_consistency_degraded = True
    srv.unresolved_reconciliation = {
        "previous_generation": 2,
        "allocated_generation": 3,
        "resolved": False
    }

    class ContentionMockLock:
        async def acquire(self):
            return False  # Lock busy / held by another process

    class MockRedisLockBusy:
        def lock(self, name, timeout=10.0, blocking_timeout=5.0):
            return ContentionMockLock()

    srv.redis_client = MockRedisLockBusy()

    success = await srv.reconcile_unresolved_rollback(max_retries=1)

    assert success is False
    assert srv.cluster_consistency_degraded is True
    assert srv.unresolved_reconciliation["resolved"] is False
    err_str = srv.unresolved_reconciliation.get("rollback_error", "")
    assert "lock timed out" in err_str.lower() or "acquisition error" in err_str.lower()


# ==============================================================================
# SECTION 4: ATOMIC CAS & MISSING KEY SAFETY
# ==============================================================================

@pytest.mark.asyncio
async def test_round20_watch_multi_exec_atomic_fallback_when_lua_disabled():
    """
    Verifies that if Lua eval is disabled/unsupported, rollback recovery
    uses WATCH/MULTI/EXEC optimistic transaction with strictly atomic state transition.
    """
    srv = PolicyBroadcastService(worker_id="r20_watch_worker")
    srv.cluster_consistency_degraded = True
    srv.unresolved_reconciliation = {
        "previous_generation": 10,
        "allocated_generation": 11,
        "resolved": False
    }

    stored_kv = {
        AUTHORITATIVE_GEN_KEY: json.dumps({"generation_id": 11, "origin": "failed_attempt"})
    }

    class MockWatchFallback:
        def lock(self, name, timeout=10.0, blocking_timeout=5.0):
            l = AsyncMock()
            l.acquire.return_value = True
            l.release.return_value = True
            return l

        async def eval(self, *args, **kwargs):
            raise RuntimeError("NOSCRIPT Lua script disabled in cluster")

        def pipeline(self, transaction=True):
            class MockPipe:
                def __init__(self):
                    self.commands = []
                async def watch(self, k): pass
                async def get(self, k): return stored_kv.get(k)
                def multi(self): pass
                def set(self, k, v): self.commands.append((k, v))
                async def execute(self):
                    for k, v in self.commands:
                        stored_kv[k] = v
                    return [True]
                async def unwatch(self): pass
                async def reset(self): self.commands.clear()
            return MockPipe()

        async def get(self, k):
            return stored_kv.get(k)

    srv.redis_client = MockWatchFallback()

    success = await srv.reconcile_unresolved_rollback()

    assert success is True
    assert srv.cluster_consistency_degraded is False
    assert srv.unresolved_reconciliation["resolved"] is True
    # Verify rollback was committed to generation 10
    committed = json.loads(stored_kv[AUTHORITATIVE_GEN_KEY])
    assert committed["generation_id"] == 10
    assert committed["reverted_due_to"] == "authoritative_rollback_recovery"


@pytest.mark.asyncio
async def test_round20_missing_key_during_rollback_recovery_fails_closed():
    """
    Verifies that if AUTHORITATIVE_GEN_KEY disappears during rollback recovery,
    the service detects state loss, refuses to overwrite blindly, and fails closed
    with conflict_missing_key.
    """
    srv = PolicyBroadcastService(worker_id="r20_missing_key_worker")
    srv.cluster_consistency_degraded = True
    srv.unresolved_reconciliation = {
        "previous_generation": 3,
        "allocated_generation": 4,
        "resolved": False
    }

    class MockMissingKeyRedis:
        def lock(self, name, timeout=10.0, blocking_timeout=5.0):
            l = AsyncMock()
            l.acquire.return_value = True
            l.release.return_value = True
            return l

        async def eval(self, script, numkeys, key, alloc, prev, payload):
            # Lua detects missing key and returns conflict_missing_key
            return json.dumps({"status": "conflict_missing_key", "current_gen": -1})

        async def get(self, key):
            return None

    srv.redis_client = MockMissingKeyRedis()

    success = await srv.reconcile_unresolved_rollback()

    assert success is False
    assert srv.cluster_consistency_degraded is True
    assert srv.unresolved_reconciliation["status"] == "conflict_missing_key"
    assert "missing" in srv.unresolved_reconciliation.get("rollback_error", "").lower()


# ==============================================================================
# SECTION 5: DOCKER PROCESS INVENTORY & RESOURCE TRACKER FILTERING
# ==============================================================================

def test_round20_docker_worker_inventory_filters_resource_tracker():
    """
    Verifies that inspect_docker_worker_inventory ignores Python's internal
    multiprocessing.resource_tracker process and correctly identifies exactly
    4 Uvicorn child workers.
    """
    mock_top_stdout = (
        "UID   PID   PPID  C STIME TTY TIME     CMD\n"
        "1000  100   1     1 10:00 ?   00:00:01 python -m uvicorn backend.app.main:app --workers 4\n"
        "1000  101   100   0 10:00 ?   00:00:00 /usr/local/bin/python -B -c from multiprocessing.resource_tracker import main;main(6)\n"
        "1000  102   100   2 10:00 ?   00:00:03 /usr/local/bin/python -B -c from multiprocessing.spawn import spawn_main; spawn_main(tracker_fd=7)\n"
        "1000  103   100   2 10:00 ?   00:00:03 /usr/local/bin/python -B -c from multiprocessing.spawn import spawn_main; spawn_main(tracker_fd=7)\n"
        "1000  104   100   2 10:00 ?   00:00:03 /usr/local/bin/python -B -c from multiprocessing.spawn import spawn_main; spawn_main(tracker_fd=7)\n"
        "1000  105   100   2 10:00 ?   00:00:03 /usr/local/bin/python -B -c from multiprocessing.spawn import spawn_main; spawn_main(tracker_fd=7)\n"
    )

    with patch("shutil.which", return_value="/usr/bin/docker"), \
         patch("subprocess.run") as mock_run:
        mock_run.side_effect = [
            # docker inspect
            MagicMock(returncode=0, stdout="true", stderr=""),
            # docker top
            MagicMock(returncode=0, stdout=mock_top_stdout, stderr="")
        ]

        ok, msg, pids = diag.inspect_docker_worker_inventory("citylinc-staging-backend", expected_worker_count=4)
        assert ok is True
        assert len(pids) == 4
        assert 101 not in pids, "resource_tracker PID 101 must be excluded from worker PIDs"
        assert pids == [102, 103, 104, 105]


def test_round20_credential_masking_in_diagnostic_output():
    """
    Verifies that Redis URLs containing passwords are sanitized and masked in logs.
    """
    raw_url = "redis://:super_secret_redis_pw_2026@citylinc-redis:6379/0"
    sanitized = diag._sanitize_url(raw_url)
    assert "super_secret_redis_pw_2026" not in sanitized
    assert "redis://:***@citylinc-redis:6379/0" in sanitized
