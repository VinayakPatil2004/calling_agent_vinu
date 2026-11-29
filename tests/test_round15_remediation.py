"""
Test Suite for Round 15 Remediation:
Validates:
1. P1-1: Policy Engine reload failure detection, snapshot preservation, broadcast abort, and Redis authoritative key reconciliation.
2. P1-2: Strict 4-Worker Uvicorn Pool convergence verification logic.
"""
import json
import pytest
import asyncio
from pathlib import Path
from unittest.mock import patch, MagicMock

from backend.app.services.hybrid_policy_engine import HybridPolicyEngine, ReloadResult
from backend.app.services.policy_broadcast import (
    PolicyBroadcastService,
    AUTHORITATIVE_GEN_KEY,
    CLUSTER_GEN_COUNTER_KEY
)
from scripts.test_live_docker_redis_cluster import verify_four_worker_convergence


# ==============================================================================
# P1-1: Engine Reload Failure & Reconciliation Tests
# ==============================================================================

def test_engine_reload_exception_does_not_report_success(tmp_path: Path):
    """
    Verifies that when an unhandled exception or corrupt JSON occurs during reload:
    1. load_policies() returns a ReloadResult with success=False.
    2. engine.last_reload_error is set.
    3. Active policy snapshot and generation_id remain strictly intact.
    """
    engine = HybridPolicyEngine()
    initial_gen = engine.current_generation_id
    initial_count = len(engine.policies)
    assert initial_count >= 10

    # Write corrupt JSON to trigger JSONDecodeError
    corrupt_file = tmp_path / "corrupt_policies.json"
    corrupt_file.write_text("{ this is not valid json : [[{", encoding="utf-8")

    result = engine.reload_policies(custom_path=corrupt_file, target_generation=initial_gen + 1)

    assert isinstance(result, ReloadResult)
    assert result.success is False
    assert result.error is not None
    assert "Transactional reload failed" in result.error
    assert engine.last_reload_error is not None

    # Snapshot is preserved
    assert engine.current_generation_id == initial_gen
    assert len(engine.policies) == initial_count


def test_engine_reload_validation_failure_does_not_report_success(tmp_path: Path):
    """
    Verifies that when the policies file fails validation (e.g. < 10 valid policies):
    1. load_policies() returns ReloadResult with success=False.
    2. engine.last_reload_error specifies safety threshold violation.
    3. Active policy snapshot and generation_id remain strictly intact.
    """
    engine = HybridPolicyEngine()
    initial_gen = engine.current_generation_id
    initial_count = len(engine.policies)

    # Write only 2 valid policies (below MIN_REQUIRED_POLICIES = 10)
    shallow_file = tmp_path / "shallow_policies.json"
    shallow_data = {
        "policies": [
            {
                "id": "POL_TEST_001",
                "category": "pass_issuance",
                "verified": True,
                "status": "active",
                "effective_from": "2024-01-01",
                "expiry_date": "2030-12-31",
                "keywords": ["पास"],
                "question_variants": ["पास कुठे मिळेल?"],
                "answer": {"mr": "चाचणी उत्तर १", "en": "Test 1"}
            },
            {
                "id": "POL_TEST_002",
                "category": "pass_issuance",
                "verified": True,
                "status": "active",
                "effective_from": "2024-01-01",
                "expiry_date": "2030-12-31",
                "keywords": ["तिकीट"],
                "question_variants": ["तिकीट किती?"],
                "answer": {"mr": "चाचणी उत्तर २", "en": "Test 2"}
            }
        ]
    }
    shallow_file.write_text(json.dumps(shallow_data), encoding="utf-8")

    result = engine.reload_policies(custom_path=shallow_file, target_generation=initial_gen + 1)

    assert isinstance(result, ReloadResult)
    assert result.success is False
    assert result.error is not None
    assert "below safety threshold" in result.error
    assert engine.last_reload_error is not None

    # Snapshot preserved
    assert engine.current_generation_id == initial_gen
    assert len(engine.policies) == initial_count


@pytest.mark.asyncio
async def test_engine_generation_mismatch_blocks_broadcast():
    """
    Verifies that if the local engine reload fails to advance to allocated_gen:
    1. Broadcast is aborted (broadcast_sent=False, cluster_broadcast_status='aborted').
    2. Return status is 'failed' and local_reload_status is 'failed'.
    3. Zero Pub/Sub messages are sent.
    """
    engine = HybridPolicyEngine()
    initial_gen = engine.current_generation_id
    service = PolicyBroadcastService(worker_id="test_mismatch_worker", policy_engine=engine)

    published_messages = []
    reconciled_auth_keys = []

    class MockRedis:
        def lock(self, name, timeout=None, blocking_timeout=None):
            class MockLock:
                async def acquire(self): return True
                async def release(self): pass
            return MockLock()

        async def set(self, key, val, nx=False):
            if key == AUTHORITATIVE_GEN_KEY:
                reconciled_auth_keys.append(val)
            return True

        async def incr(self, key):
            return initial_gen + 1

        async def publish(self, channel, message):
            published_messages.append(message)
            return 1

    service.redis_client = MockRedis()

    # Mock engine.reload_policies to return failed ReloadResult
    mock_failed_result = ReloadResult(len(engine.policies), success=False, generation_id=initial_gen, error="Simulated engine failure")

    with patch.object(PolicyBroadcastService, "is_configured", True):
        with patch.object(engine, "reload_policies", return_value=mock_failed_result):
            res = await service.publish_reload(requested_by="admin_mismatch_test")

            assert res["status"] == "failed"
            assert res["local_reload_status"] == "failed"
            assert res["cluster_broadcast_status"] == "aborted"
            assert res["broadcast_sent"] is False
            assert len(published_messages) == 0, "Pub/sub broadcast occurred despite engine reload failure!"


@pytest.mark.asyncio
async def test_authoritative_generation_reconciliation_after_engine_failure():
    """
    Verifies that when local engine reload fails after allocating Redis generation:
    1. Redis AUTHORITATIVE_GEN_KEY is reconciled back to curr_local_gen.
    2. The reconciled payload includes 'reverted_due_to': 'local_engine_reload_failure'.
    3. No silent cluster drift occurs.
    """
    engine = HybridPolicyEngine()
    initial_gen = engine.current_generation_id
    service = PolicyBroadcastService(worker_id="test_reconcile_worker", policy_engine=engine)

    stored_auth_records = []

    class ReconcileTrackingRedis:
        def lock(self, name, timeout=None, blocking_timeout=None):
            class MockLock:
                async def acquire(self): return True
                async def release(self): pass
            return MockLock()

        async def set(self, key, val, nx=False):
            if key == AUTHORITATIVE_GEN_KEY:
                stored_auth_records.append(json.loads(val))
            return True

        async def incr(self, key):
            return initial_gen + 1

        async def publish(self, channel, message):
            return 1

    service.redis_client = ReconcileTrackingRedis()

    # Fail the engine reload
    mock_failed_result = ReloadResult(
        len(engine.policies),
        success=False,
        generation_id=initial_gen,
        error="Engine validation rejected: schema error"
    )

    with patch.object(PolicyBroadcastService, "is_configured", True):
        with patch.object(engine, "reload_policies", return_value=mock_failed_result):
            res = await service.publish_reload(requested_by="admin_reconcile_test")
            assert res["status"] == "failed"

    # Exactly 2 writes to AUTHORITATIVE_GEN_KEY:
    # 1. Pre-commit write with allocated generation (initial_gen + 1)
    # 2. Reconciliation write reverting back to initial_gen
    assert len(stored_auth_records) == 2, f"Expected 2 auth writes, got: {stored_auth_records}"
    assert stored_auth_records[0]["generation_id"] == initial_gen + 1
    assert stored_auth_records[1]["generation_id"] == initial_gen
    assert stored_auth_records[1]["reverted_due_to"] == "local_engine_reload_failure"


# ==============================================================================
# P1-2: Strict 4-Worker Uvicorn Pool Convergence Tests
# ==============================================================================

def test_four_worker_convergence_zero_workers():
    """Fails when no worker processes respond."""
    ok, msg = verify_four_worker_convergence(
        worker_pid_map={},
        target_generation=5,
        auth_redis_generation=5,
        expected_worker_count=4
    )
    assert ok is False
    assert "Zero worker processes responded" in msg


def test_four_worker_convergence_insufficient_workers():
    """Fails when only 1, 2, or 3 distinct PIDs respond."""
    # 3 workers
    worker_map_3 = {101: 5, 102: 5, 103: 5}
    ok, msg = verify_four_worker_convergence(
        worker_pid_map=worker_map_3,
        target_generation=5,
        auth_redis_generation=5,
        expected_worker_count=4
    )
    assert ok is False
    assert "Observed only 3 unique worker PIDs" in msg
    assert "strictly requires 4" in msg

    # 1 worker
    worker_map_1 = {101: 5}
    ok1, msg1 = verify_four_worker_convergence(
        worker_pid_map=worker_map_1,
        target_generation=5,
        auth_redis_generation=5,
        expected_worker_count=4
    )
    assert ok1 is False
    assert "Observed only 1 unique worker PIDs" in msg1


def test_four_worker_convergence_excess_workers():
    """Fails when more than 4 workers respond."""
    worker_map_5 = {101: 5, 102: 5, 103: 5, 104: 5, 105: 5}
    ok, msg = verify_four_worker_convergence(
        worker_pid_map=worker_map_5,
        target_generation=5,
        auth_redis_generation=5,
        expected_worker_count=4
    )
    assert ok is False
    assert "Observed 5 worker PIDs" in msg


def test_four_worker_convergence_stale_worker():
    """Fails when any worker has not converged to target generation."""
    worker_map_stale = {101: 5, 102: 5, 103: 4, 104: 5}
    ok, msg = verify_four_worker_convergence(
        worker_pid_map=worker_map_stale,
        target_generation=5,
        auth_redis_generation=5,
        expected_worker_count=4
    )
    assert ok is False
    assert "Stale workers detected" in msg
    assert "103: 4" in msg


def test_four_worker_convergence_redis_auth_mismatch():
    """Fails when Redis authoritative generation does not match target generation."""
    worker_map_ok = {101: 5, 102: 5, 103: 5, 104: 5}
    ok, msg = verify_four_worker_convergence(
        worker_pid_map=worker_map_ok,
        target_generation=5,
        auth_redis_generation=4,  # Stale Redis
        expected_worker_count=4
    )
    assert ok is False
    assert "Redis authoritative generation (4) does not match target (5)" in msg


def test_four_worker_convergence_success():
    """Succeeds when exactly 4 workers and Redis match target generation."""
    worker_map_ok = {101: 5, 102: 5, 103: 5, 104: 5}
    ok, msg = verify_four_worker_convergence(
        worker_pid_map=worker_map_ok,
        target_generation=5,
        auth_redis_generation=5,
        expected_worker_count=4
    )
    assert ok is True
    assert "All 4 Uvicorn workers" in msg
    assert "converged on generation 5" in msg
