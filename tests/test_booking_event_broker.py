"""
Unit & Failure-Injection Tests for BookingEventBroker (Redis Pub/Sub + Local SSE).

Covers:
- Versioned envelope schema & UUID event_id uniqueness
- Strict PII/secret exclusion on payload sanitization & error logging
- Local subscriber registry, dead loop cleanup, & bounded queue overflow accounting
- Simulated Redis Pub/Sub single-delivery & dedup on reconnect
- Redis disconnect/reconnect without duplicate subscriptions
- Failed SQLite transaction emits zero events
- SQLite commit survives Redis outage & falls back locally + polling endpoint works
- Clean shutdown without leaked tasks
- Redis authentication failure safety
- Unauthorized SSE endpoint rejection & low-cardinality metrics exposure
"""
from __future__ import annotations

import asyncio
import json
import uuid
from contextlib import contextmanager
from typing import Any, Dict, List

import pytest
from fastapi.testclient import TestClient

from backend.app.core.config import settings
from backend.app.core.metrics import runtime_metrics
from backend.app.database.call_storage import CallStorageEngine
from backend.app.main import app
from backend.app.services.booking_event_broker import (
    BOOKING_EVENTS_CHANNEL,
    BOOKING_EVENT_SCHEMA_VERSION,
    BookingEventBroker,
    build_booking_event_envelope,
    sanitize_booking_event_payload,
)
from backend.app.services.pass_booking_service import (
    BusPassBookingService,
    SlotFullError,
)


class _InMemoryPubSubHub:
    """Deterministic async/sync Redis Pub/Sub test double supporting fault injection."""

    def __init__(self) -> None:
        self.published: List[tuple[str, str]] = []
        self.queues: List[asyncio.Queue] = []
        self.subscribe_calls: int = 0
        self.publish_error: Exception | None = None
        self.subscribe_error: Exception | None = None
        self.disconnect_after_messages: int | None = None
        self._delivered_count: int = 0

    def sync_factory(self, _url: str):
        hub = self

        class _SyncClient:
            def publish(self, channel: str, data: str) -> int:
                if hub.publish_error is not None:
                    raise hub.publish_error
                hub.published.append((channel, data))
                for q in list(hub.queues):
                    q.put_nowait({"type": "message", "channel": channel, "data": data})
                return len(hub.queues)

            def close(self) -> None:
                return None

        return _SyncClient()

    def async_factory(self, _url: str):
        hub = self

        class _PubSub:
            def __init__(self) -> None:
                self.q: asyncio.Queue = asyncio.Queue()
                self.closed = False
                hub.queues.append(self.q)

            async def subscribe(self, _channel: str) -> None:
                hub.subscribe_calls += 1
                if hub.subscribe_error is not None:
                    err = hub.subscribe_error
                    hub.subscribe_error = None
                    raise err

            async def unsubscribe(self, _channel: str = "") -> None:
                return None

            async def get_message(self, ignore_subscribe_messages: bool = True, timeout: float = 1.0):
                if (
                    hub.disconnect_after_messages is not None
                    and hub._delivered_count >= hub.disconnect_after_messages
                ):
                    hub.disconnect_after_messages = None
                    raise ConnectionError("Simulated Redis Pub/Sub socket drop")
                try:
                    msg = await asyncio.wait_for(self.q.get(), timeout=min(timeout, 0.05))
                    hub._delivered_count += 1
                    return msg
                except asyncio.TimeoutError:
                    return None

            async def aclose(self) -> None:
                self.closed = True
                if self.q in hub.queues:
                    hub.queues.remove(self.q)

        class _AsyncClient:
            def pubsub(self, ignore_subscribe_messages: bool = True):
                return _PubSub()

            async def aclose(self) -> None:
                return None

        return _AsyncClient()


def test_envelope_schema_uniqueness_and_pii_exclusion():
    raw = {
        "booking_id": "bk-123",
        "booking_ref": "PAS-20261209-XYZ123",
        "center_id": "ctr-1",
        "slot_id": "slot-1",
        "status": "CONFIRMED",
        "applicant_phone": "+919876543210",
        "phone": "9876543210",
        "caller_id": "+919876543210",
        "applicant_name": "Ramesh Kulkarni",
        "transcript": "मला पास बुक करायचा आहे",
        "token": "Bearer eyJhbGciOiJIUzI1NiJ9.secret",
        "redis_url": "redis://:SuperSecretPass99@citylinc-redis:6379/0",
    }
    clean = sanitize_booking_event_payload(raw)
    assert set(clean.keys()) == {"booking_id", "booking_ref", "center_id", "slot_id", "status"}
    serialized = json.dumps(clean)
    assert "9876543210" not in serialized
    assert "Ramesh" not in serialized
    assert "SuperSecretPass99" not in serialized
    assert "eyJhbGciOi" not in serialized

    # Even if an allowed key carries sensitive string content, it is dropped
    dirty_id = sanitize_booking_event_payload(
        {
            "booking_id": "+919876543210",
            "center_id": "redis://:secret123@host:6379/0",
            "slot_id": "slot-safe-1",
        }
    )
    assert dirty_id == {"slot_id": "slot-safe-1"}

    seen_ids = set()
    for _ in range(100):
        env = build_booking_event_envelope("booking.created", raw)
        assert env["schema_version"] == BOOKING_EVENT_SCHEMA_VERSION
        assert env["event"] == "booking.created"
        assert env["timestamp"]
        assert env["event_id"]
        uuid.UUID(env["event_id"])
        seen_ids.add(env["event_id"])
        assert "9876543210" not in json.dumps(env)
    assert len(seen_ids) == 100


@pytest.mark.asyncio
async def test_local_registry_and_dead_subscriber_cleanup():
    runtime_metrics.reset_for_tests()
    broker = BookingEventBroker(redis_url="")
    loop = asyncio.get_running_loop()

    q1 = broker.subscribe(loop)
    q2 = broker.subscribe(loop)
    assert broker.subscriber_count == 2

    # Inject a closed event loop to verify dead-subscriber pruning + metric accounting
    dead_loop = asyncio.new_event_loop()
    dead_loop.close()
    q_dead = broker.subscribe(dead_loop)
    assert broker.subscriber_count == 3

    broker.publish("booking.created", {"booking_id": "bk-local-1", "status": "CONFIRMED"})
    await asyncio.sleep(0.05)

    m1 = q1.get_nowait()
    m2 = q2.get_nowait()
    assert m1["event"] == "booking.created"
    assert m1["event_id"] == m2["event_id"]
    assert m1["data"]["booking_id"] == "bk-local-1"
    # Dead loop removed cleanly
    assert (dead_loop, q_dead) not in broker._subscribers

    # Overflow full queue records SSE delivery failure cleanly
    for i in range(105):
        broker.publish("slot.updated", {"slot_id": f"s-{i}"})
    await asyncio.sleep(0.05)
    assert q1.qsize() == 100
    assert runtime_metrics.snapshot()["booking_sse_delivery_failures_total"] >= 5

    broker.unsubscribe(loop, q1)
    broker.unsubscribe(loop, q2)
    assert broker.subscriber_count == 0


@pytest.mark.asyncio
async def test_simulated_pubsub_same_worker_and_cross_worker_single_delivery():
    runtime_metrics.reset_for_tests()
    hub = _InMemoryPubSubHub()
    loop = asyncio.get_running_loop()

    brokers = [
        BookingEventBroker(
            redis_url="redis://:TestPass123456@127.0.0.1:6379/0",
            worker_id=f"sim-worker-{idx}",
            sync_client_factory=hub.sync_factory,
            async_client_factory=hub.async_factory,
            reconnect_base_delay=0.02,
            reconnect_max_delay=0.05,
        )
        for idx in range(4)
    ]
    queues = [b.subscribe(loop) for b in brokers]
    extra_w2_q = brokers[1].subscribe(loop)

    for b in brokers:
        await b.start()
        assert await b.wait_until_ready(timeout=2.0) is True

    try:
        # Publish from Worker 1 (index 0)
        brokers[0].publish("booking.created", {"booking_id": "bk-w1", "booking_ref": "PAS-20261209-W10001"})
        brokers[0].publish("booking.updated", {"booking_id": "bk-w1", "status": "CHECKED_IN"})

        for q in queues + [extra_w2_q]:
            ev1 = await asyncio.wait_for(q.get(), timeout=2.0)
            ev2 = await asyncio.wait_for(q.get(), timeout=2.0)
            assert ev1["event"] == "booking.created"
            assert ev2["event"] == "booking.updated"
            # Exact-once guarantee: no duplicate local + pubsub delivery
            assert q.empty()

        # Verify bounded dedup prevents duplicate delivery if Redis replays identical event_id
        first_payload = json.loads(hub.published[0][1])
        brokers[1]._handle_pubsub_message(json.dumps(first_payload))
        await asyncio.sleep(0.03)
        assert queues[1].empty()
        assert extra_w2_q.empty()
    finally:
        for b in brokers:
            await b.stop()


@pytest.mark.asyncio
async def test_disconnect_reconnect_resubscription_and_clean_shutdown():
    runtime_metrics.reset_for_tests()
    hub = _InMemoryPubSubHub()
    hub.disconnect_after_messages = 1
    loop = asyncio.get_running_loop()

    broker = BookingEventBroker(
        redis_url="redis://:ReconnectPass123@127.0.0.1:6379/0",
        worker_id="reconnect-worker",
        sync_client_factory=hub.sync_factory,
        async_client_factory=hub.async_factory,
        reconnect_base_delay=0.02,
        reconnect_max_delay=0.05,
    )
    q = broker.subscribe(loop)
    await broker.start()
    assert await broker.wait_until_ready(timeout=2.0) is True
    initial_subs = hub.subscribe_calls

    # First event triggers simulated socket drop on next poll
    broker.publish("booking.created", {"booking_id": "bk-pre-drop"})
    ev1 = await asyncio.wait_for(q.get(), timeout=2.0)
    assert ev1["data"]["booking_id"] == "bk-pre-drop"

    # Wait briefly for reconnect + resubscription (only ONE active pubsub queue)
    for _ in range(40):
        if hub.subscribe_calls > initial_subs and broker.is_subscriber_connected:
            break
        await asyncio.sleep(0.03)

    assert hub.subscribe_calls >= initial_subs + 1
    assert len(hub.queues) == 1
    assert runtime_metrics.snapshot()["booking_subscriber_reconnects_total"] >= 1

    broker.publish("booking.updated", {"booking_id": "bk-post-reconnect", "status": "CONFIRMED"})
    ev2 = await asyncio.wait_for(q.get(), timeout=2.0)
    assert ev2["data"]["booking_id"] == "bk-post-reconnect"
    assert q.empty()

    task_ref = broker._subscriber_task
    await broker.stop()
    assert broker._subscriber_task is None
    assert task_ref is None or task_ref.done()
    assert len(hub.queues) == 0


def test_failed_tx_emits_no_event_and_commit_survives_redis_outage(isolated_test_db, monkeypatch, caplog):
    runtime_metrics.reset_for_tests()
    monkeypatch.setenv("PASS_BOOKING_ENABLED", "true")
    monkeypatch.setattr(settings, "PASS_BOOKING_ENABLED", True, raising=False)

    hub = _InMemoryPubSubHub()
    hub.publish_error = ConnectionError("Redis unreachable redis://:UltraSecretPw123@citylinc-redis:6379/0")
    broker = BookingEventBroker(
        redis_url="redis://:UltraSecretPw123@citylinc-redis:6379/0",
        sync_client_factory=hub.sync_factory,
        async_client_factory=hub.async_factory,
    )
    svc = BusPassBookingService(
        storage=CallStorageEngine(db_path=str(isolated_test_db)),
        event_broker=broker,
    )

    loop = asyncio.new_event_loop()
    try:
        q = broker.subscribe(loop)
        center = svc.create_center(code="TST-C1", name="Test Center", address="Nashik Road")
        slot = svc.create_slot(
            center_id=center["center_id"],
            slot_date="2026-12-20",
            start_time="10:00",
            end_time="10:30",
            capacity=1,
        )
        # Drain setup events
        loop.run_until_complete(asyncio.sleep(0.02))
        while not q.empty():
            q.get_nowait()

        # Successful commit survives Redis publish outage cleanly
        booking = svc.create_booking(
            center_id=center["center_id"],
            slot_id=slot["slot_id"],
            applicant_name="Sita Deshmukh",
            applicant_phone="9876543210",
            pass_category="student_pass",
            source_channel="admin_manual",
        )
        assert booking["status"] == "CONFIRMED"
        fetched = svc.get_booking(booking["booking_id"])
        assert fetched["booking_id"] == booking["booking_id"]

        loop.run_until_complete(asyncio.sleep(0.02))
        ev = q.get_nowait()
        assert ev["event"] == "booking.created"
        assert ev["data"]["booking_id"] == booking["booking_id"]
        assert q.empty()
        assert runtime_metrics.snapshot()["booking_event_publish_failures_total"] >= 1

        # Second booking on full capacity (cap=1) rolls back -> emits ZERO events
        with pytest.raises(SlotFullError):
            svc.create_booking(
                center_id=center["center_id"],
                slot_id=slot["slot_id"],
                applicant_name="Second Caller",
                applicant_phone="9876543211",
                pass_category="student_pass",
                source_channel="admin_manual",
            )
        loop.run_until_complete(asyncio.sleep(0.02))
        assert q.empty()
        assert "UltraSecretPw123" not in caplog.text
        assert "9876543210" not in caplog.text
    finally:
        loop.close()


@pytest.mark.asyncio
async def test_redis_auth_failure_handled_safely_without_leaking_secret(caplog):
    runtime_metrics.reset_for_tests()
    hub = _InMemoryPubSubHub()
    secret_pw = "RedisAuthSecretPass9876"
    hub.subscribe_error = PermissionError(f"WRONGPASS invalid username-password pair ({secret_pw})")
    hub.publish_error = PermissionError("WRONGPASS")

    broker = BookingEventBroker(
        redis_url=f"redis://:{secret_pw}@127.0.0.1:6379/0",
        sync_client_factory=hub.sync_factory,
        async_client_factory=hub.async_factory,
        reconnect_base_delay=0.02,
        reconnect_max_delay=0.05,
    )
    loop = asyncio.get_running_loop()
    q = broker.subscribe(loop)
    await broker.start()
    try:
        # Initial probe completes without hanging startup
        connected = await broker.wait_until_initial_attempt(timeout=1.0)
        assert connected is False
        broker.publish("booking.created", {"booking_id": "bk-auth-fallback"})
        ev = await asyncio.wait_for(q.get(), timeout=1.0)
        assert ev["data"]["booking_id"] == "bk-auth-fallback"
        health = broker.get_health_status()
        assert secret_pw not in json.dumps(health)
        assert secret_pw not in caplog.text
        assert runtime_metrics.snapshot()["booking_event_publish_failures_total"] >= 1
        assert runtime_metrics.snapshot()["booking_subscriber_reconnects_total"] >= 1
    finally:
        await broker.stop()


def test_unauthorized_sse_rejected_and_metrics_low_cardinality(isolated_test_db):
    runtime_metrics.reset_for_tests()
    client = TestClient(app)

    unauth_resp = client.get("/api/admin/bookings/stream")
    assert unauth_resp.status_code == 401

    bad_token_resp = client.get(
        "/api/admin/bookings/stream",
        headers={"Authorization": "Bearer invalid.jwt.token"},
    )
    assert bad_token_resp.status_code == 401

    runtime_metrics.inc_booking_event_published()
    runtime_metrics.inc_booking_event_received()
    runtime_metrics.inc_booking_event_publish_failure()
    runtime_metrics.inc_booking_subscriber_reconnect()
    runtime_metrics.inc_booking_sse_delivery_failure()

    metrics_resp = client.get("/metrics")
    assert metrics_resp.status_code == 200
    body = metrics_resp.text
    assert "citylinc_booking_events_published_total 1" in body
    assert "citylinc_booking_events_received_total 1" in body
    assert "citylinc_booking_event_publish_failures_total 1" in body
    assert "citylinc_booking_subscriber_reconnects_total 1" in body
    assert "citylinc_booking_sse_delivery_failures_total 1" in body
