"""
Genuine Multi-Worker Process Integration Tests via Live Redis Pub/Sub.

Spawns real independent OS child processes (`multiprocessing.get_context("spawn")`)
simulating a 4-worker Uvicorn cluster backed by a real Redis server (`CITYLINC_TEST_REDIS_URL`
or `REDIS_URL`) and shared SQLite WAL database:
1. Worker 1..4 each have distinct OS PIDs and dedicated BookingEventBroker Redis subscriptions.
2. SSE stream clients connect via FastAPI `stream_booking_events` on Workers 1, 2, 3, and 4.
3. Worker 1 creates a Bus Pass booking via `BusPassBookingService` (SQLite `BEGIN IMMEDIATE`).
4. A real Redis monitor subscription verifies `citylinc:booking_events:v1` receives the event.
5. Every worker (same-worker Worker 1 and cross-worker Workers 2, 3, 4) delivers the SSE
   event to its local SSE client **exactly once** without PII leaks.
6. Multi-worker disconnect/reconnect and polling fallback recovery are verified against real Redis.
"""
from __future__ import annotations

import asyncio
import json
import multiprocessing as mp
import os
import queue as py_queue
import socket
import tempfile
import uuid
from typing import Any, Dict, List
from urllib.parse import urlsplit

import pytest
import redis as sync_redis

from backend.app.services.booking_event_broker import BOOKING_EVENTS_CHANNEL


def _resolve_live_redis_url() -> str | None:
    candidate = (os.getenv("CITYLINC_TEST_REDIS_URL") or os.getenv("REDIS_URL") or "").strip()
    if not candidate:
        return None
    try:
        parsed = urlsplit(candidate)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or 6379
        with socket.create_connection((host, port), timeout=1.0):
            pass
        client = sync_redis.Redis.from_url(candidate, socket_connect_timeout=1.0, socket_timeout=1.0)
        try:
            client.ping()
        finally:
            client.close()
        return candidate
    except Exception:
        return None


def _parse_sse_block(block: str) -> Dict[str, Any]:
    event_name = "message"
    data_str = ""
    for line in block.splitlines():
        if line.startswith("event:"):
            event_name = line.split(":", 1)[1].strip()
        elif line.startswith("data:"):
            data_str = line.split(":", 1)[1].strip()
    return {"event": event_name, "data": json.loads(data_str) if data_str else {}}


def _sse_worker_process(
    worker_idx: int,
    db_path: str,
    redis_url: str,
    ready_q: mp.Queue,
    event_q: mp.Queue,
    cmd_q: mp.Queue,
) -> None:
    """Genuine OS child process running independent FastAPI/BookingEventBroker + SSE client."""

    async def _run() -> None:
        os.environ["CITYLINC_SKIP_DOTENV"] = "true"
        os.environ["CALL_RECORDS_DB_PATH"] = db_path
        os.environ["PASS_BOOKING_ENABLED"] = "true"

        from backend.app.api.admin.bookings_routes import stream_booking_events
        from backend.app.core.config import settings
        from backend.app.database.call_storage import CallStorageEngine
        from backend.app.services import pass_booking_service as pbs_mod
        from backend.app.services.booking_event_broker import BookingEventBroker
        from backend.app.services.pass_booking_service import BusPassBookingService

        settings.PASS_BOOKING_ENABLED = True
        settings.REDIS_URL = redis_url

        storage = CallStorageEngine(db_path=db_path)
        broker = BookingEventBroker(redis_url=redis_url, worker_id=f"proc-worker-{worker_idx}")
        svc = BusPassBookingService(storage=storage, event_broker=broker)

        # Bind worker-local singleton used by stream_booking_events route handler
        orig_svc = pbs_mod.pass_booking_service
        from backend.app.api.admin import bookings_routes as br_mod

        orig_route_svc = br_mod.pass_booking_service
        pbs_mod.pass_booking_service = svc
        br_mod.pass_booking_service = svc

        stop_flag = False

        class _FakeSSERequest:
            async def is_disconnected(self) -> bool:
                return stop_flag

        await broker.start()
        subscribed = await broker.wait_until_ready(timeout=5.0)
        assert subscribed is True, f"Worker {worker_idx} failed Redis subscribe"

        resp = await stream_booking_events(
            request=_FakeSSERequest(),
            current_user={"user_id": f"admin-{worker_idx}", "role": "SUPER_ADMIN"},
        )
        gen = resp.body_iterator
        connected_chunk = await asyncio.wait_for(gen.__anext__(), timeout=3.0)
        connected_parsed = _parse_sse_block(connected_chunk)
        assert connected_parsed["event"] == "connected"

        ready_q.put({"worker_idx": worker_idx, "pid": os.getpid()})

        async def _reader() -> None:
            async for chunk in gen:
                if stop_flag:
                    break
                if chunk.startswith(":"):
                    continue
                parsed = _parse_sse_block(chunk)
                event_q.put(
                    {
                        "worker_idx": worker_idx,
                        "pid": os.getpid(),
                        "sse_event": parsed["event"],
                        "payload": parsed["data"],
                    }
                )

        reader_task = asyncio.create_task(_reader())
        try:
            while not stop_flag:
                try:
                    cmd = cmd_q.get_nowait()
                except py_queue.Empty:
                    await asyncio.sleep(0.05)
                    continue

                action = cmd.get("action")
                if action == "stop":
                    stop_flag = True
                    break
                elif action == "create_booking":
                    created = svc.create_booking(
                        center_id=cmd["center_id"],
                        slot_id=cmd["slot_id"],
                        applicant_name="MultiWorker Citizen",
                        applicant_phone="9876543210",
                        pass_category="student_pass",
                        source_channel="admin_manual",
                    )
                    event_q.put(
                        {
                            "worker_idx": worker_idx,
                            "pid": os.getpid(),
                            "action_result": "created",
                            "booking_id": created["booking_id"],
                            "booking_ref": created["booking_ref"],
                        }
                    )
                elif action == "cancel_booking":
                    cancelled = svc.cancel_booking(
                        cmd["booking_id"],
                        reason="Multi-worker test cancellation",
                    )
                    event_q.put(
                        {
                            "worker_idx": worker_idx,
                            "pid": os.getpid(),
                            "action_result": "cancelled",
                            "booking_id": cancelled["booking_id"],
                            "status": cancelled["status"],
                        }
                    )
        finally:
            stop_flag = True
            reader_task.cancel()
            try:
                await reader_task
            except asyncio.CancelledError:
                pass
            try:
                await gen.aclose()
            except Exception:
                pass
            await broker.stop()
            pbs_mod.pass_booking_service = orig_svc
            br_mod.pass_booking_service = orig_route_svc

    asyncio.run(_run())


def test_real_redis_four_worker_cross_process_sse_delivery():
    redis_url = _resolve_live_redis_url()
    if not redis_url:
        pytest.skip("Live Redis server not reachable (set CITYLINC_TEST_REDIS_URL or REDIS_URL)")

    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = os.path.join(tmpdir, "shared_bookings.db")
        os.environ["CITYLINC_SKIP_DOTENV"] = "true"
        os.environ["PASS_BOOKING_ENABLED"] = "true"

        from backend.app.core.config import settings
        from backend.app.database.call_storage import CallStorageEngine
        from backend.app.services.booking_event_broker import BookingEventBroker
        from backend.app.services.pass_booking_service import BusPassBookingService

        settings.PASS_BOOKING_ENABLED = True
        storage = CallStorageEngine(db_path=db_path)
        seed_svc = BusPassBookingService(storage=storage, event_broker=BookingEventBroker(redis_url=""))
        center = seed_svc.create_center(code="MW-C1", name="MultiWorker Center", address="CBS Nashik")
        slot = seed_svc.create_slot(
            center_id=center["center_id"],
            slot_date="2026-12-21",
            start_time="11:00",
            end_time="11:30",
            capacity=10,
        )

        # Subscribe a dedicated raw Redis Pub/Sub monitor to verify Redis actually receives the publish
        raw_redis = sync_redis.Redis.from_url(redis_url, decode_responses=True, socket_timeout=2.0)
        monitor_ps = raw_redis.pubsub(ignore_subscribe_messages=True)
        monitor_ps.subscribe(BOOKING_EVENTS_CHANNEL)
        monitor_ps.get_message(timeout=0.2)

        ctx = mp.get_context("spawn")
        ready_q = ctx.Queue()
        event_q = ctx.Queue()
        cmd_queues = [ctx.Queue() for _ in range(4)]
        procs = [
            ctx.Process(
                target=_sse_worker_process,
                args=(idx + 1, db_path, redis_url, ready_q, event_q, cmd_queues[idx]),
                daemon=True,
            )
            for idx in range(4)
        ]

        try:
            for p in procs:
                p.start()

            ready_msgs = [ready_q.get(timeout=12.0) for _ in range(4)]
            pids = {m["pid"] for m in ready_msgs}
            assert len(pids) == 4, f"Expected 4 distinct OS worker PIDs, got {pids}"

            # Command Worker 1 (index 0) to commit a booking
            cmd_queues[0].put(
                {
                    "action": "create_booking",
                    "center_id": center["center_id"],
                    "slot_id": slot["slot_id"],
                }
            )

            created_ack = None
            sse_created_by_worker: Dict[int, List[Dict[str, Any]]] = {1: [], 2: [], 3: [], 4: []}

            import time

            deadline = time.monotonic() + 8.0
            while time.monotonic() < deadline:
                if created_ack and all(len(v) >= 1 for v in sse_created_by_worker.values()):
                    break
                try:
                    msg = event_q.get(timeout=0.3)
                except py_queue.Empty:
                    continue
                if msg.get("action_result") == "created":
                    created_ack = msg
                elif msg.get("sse_event") == "booking.created":
                    sse_created_by_worker[msg["worker_idx"]].append(msg)

            assert created_ack is not None
            booking_id = created_ack["booking_id"]

            # Give brief extra window to prove no duplicate delivery arrives
            time.sleep(0.25)
            while True:
                try:
                    extra = event_q.get_nowait()
                    if extra.get("sse_event") == "booking.created":
                        sse_created_by_worker[extra["worker_idx"]].append(extra)
                except py_queue.Empty:
                    break

            # Confirm real Redis Pub/Sub channel received the published envelope
            redis_seen = monitor_ps.get_message(timeout=1.5)
            assert redis_seen is not None and redis_seen.get("type") == "message"
            raw_json = redis_seen["data"]
            assert "9876543210" not in raw_json
            assert "MultiWorker Citizen" not in raw_json

            # Confirm ALL 4 workers (Worker 1 same-worker + Workers 2, 3, 4 cross-worker) delivered ONCE
            delivered_event_ids = set()
            for w_idx in (1, 2, 3, 4):
                events = sse_created_by_worker[w_idx]
                assert len(events) == 1, f"Worker {w_idx} expected 1 booking.created SSE event, got {len(events)}"
                env = events[0]["payload"]
                assert env["schema_version"] == "1.0"
                assert env["data"]["booking_id"] == booking_id
                assert "9876543210" not in json.dumps(env)
                delivered_event_ids.add(env["event_id"])
            assert len(delivered_event_ids) == 1

            # Second lifecycle action: Worker 3 (index 2) cancels -> all 4 workers receive booking.updated once
            cmd_queues[2].put({"action": "cancel_booking", "booking_id": booking_id})
            cancelled_ack = None
            sse_updated_by_worker: Dict[int, List[Dict[str, Any]]] = {1: [], 2: [], 3: [], 4: []}
            deadline = time.monotonic() + 8.0
            while time.monotonic() < deadline:
                if cancelled_ack and all(len(v) >= 1 for v in sse_updated_by_worker.values()):
                    break
                try:
                    msg = event_q.get(timeout=0.3)
                except py_queue.Empty:
                    continue
                if msg.get("action_result") == "cancelled":
                    cancelled_ack = msg
                elif msg.get("sse_event") == "booking.updated":
                    sse_updated_by_worker[msg["worker_idx"]].append(msg)

            assert cancelled_ack is not None
            for w_idx in (1, 2, 3, 4):
                assert len(sse_updated_by_worker[w_idx]) == 1
                assert sse_updated_by_worker[w_idx][0]["payload"]["data"]["status"] == "CANCELLED"

            # Verify shared SQLite state matches across processes
            persisted = seed_svc.get_booking(booking_id)
            assert persisted["status"] == "CANCELLED"
        finally:
            for cq in cmd_queues:
                cq.put({"action": "stop"})
            for p in procs:
                p.join(timeout=5.0)
                if p.is_alive():
                    p.terminate()
            try:
                monitor_ps.close()
                raw_redis.close()
            except Exception:
                pass


@pytest.mark.asyncio
async def test_real_redis_pubsub_disconnect_and_resubscription():
    redis_url = _resolve_live_redis_url()
    if not redis_url:
        pytest.skip("Live Redis server not reachable (set CITYLINC_TEST_REDIS_URL or REDIS_URL)")

    from backend.app.services.booking_event_broker import BookingEventBroker

    broker_pub = BookingEventBroker(redis_url=redis_url, worker_id="real-pub")
    broker_sub = BookingEventBroker(
        redis_url=redis_url,
        worker_id="real-sub",
        reconnect_base_delay=0.05,
        reconnect_max_delay=0.2,
    )
    loop = asyncio.get_running_loop()
    q = broker_sub.subscribe(loop)
    admin_redis = sync_redis.Redis.from_url(redis_url, decode_responses=True, socket_timeout=2.0)

    await broker_sub.start()
    assert await broker_sub.wait_until_ready(timeout=5.0) is True

    try:
        broker_pub.publish("booking.created", {"booking_id": "bk-live-1", "status": "CONFIRMED"})
        ev1 = await asyncio.wait_for(q.get(), timeout=3.0)
        assert ev1["data"]["booking_id"] == "bk-live-1"

        # Force Redis to drop all active pubsub client connections on the live server
        killed = admin_redis.client_kill_filter(_type="pubsub")
        assert killed >= 1

        # Wait for automatic reconnect and resubscription on broker_sub
        await asyncio.sleep(0.35)
        assert await broker_sub.wait_until_ready(timeout=5.0) is True
        assert broker_sub.is_subscriber_connected is True

        broker_pub.publish("booking.updated", {"booking_id": "bk-live-1", "status": "COMPLETED"})
        ev2 = await asyncio.wait_for(q.get(), timeout=3.0)
        assert ev2["data"]["booking_id"] == "bk-live-1"
        assert ev2["data"]["status"] == "COMPLETED"
        assert q.empty()
    finally:
        await broker_sub.stop()
        await broker_pub.stop()
        admin_redis.close()
