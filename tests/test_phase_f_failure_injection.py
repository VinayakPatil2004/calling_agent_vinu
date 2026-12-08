"""
Phase F Controlled Failure-Injection Test Suite (F20 - F25).
Author: Agent Auditor-2 (@auditor-2)

Tests:
- F20: Redis offline fallback (ContextEngine standalone mode)
- F21: STT timeout & circuit-breaker fallback (Sarvam Saaras -> Free STT)
- F22: LLM timeout graceful fallback (ResponseOrchestrator -> Localized fallback)
- F23: TTS failure boundary (Sarvam -> Edge TTS -> Static Audio Chime)
- F24: Duplicate webhook idempotency (Status / Incoming webhook de-duplication)
- F25: Worker restart resilience (recover_active_call_timeouts & database sweep)
"""
import asyncio
import base64
import random
import time
import uuid
import httpx
import pytest
from unittest.mock import AsyncMock, patch, MagicMock
from fastapi.testclient import TestClient

from backend.app.main import app
from backend.app.core.config import settings
from backend.app.services.conversation_context import (
    ContextEngine,
    RedisConnectionManager,
    RedisStateMapping,
    SessionLockAcquisitionError,
    SessionTransitContext,
)
from backend.app.services.free_stt_service import free_stt_service
from backend.app.integrations.sarvam.stt import SarvamSTTClient
from backend.app.services.circuit_breaker import sarvam_circuit_breaker
from backend.app.services.response_orchestrator import response_orchestrator
from backend.app.integrations.sarvam.tts import SarvamTTSClient
from backend.app.services.edge_tts_service import edge_tts_service
from backend.app.services.call_restriction_service import call_restriction_service


# ----------------------------------------------------------------------
# F20: Redis Offline Fail-Closed Session Lock & Local Degraded Fallback
# ----------------------------------------------------------------------
def test_f20_redis_offline_fallback(monkeypatch):
    """
    F20: When Redis is configured but offline/unavailable, ContextEngine session mutations
    under session_lock must fail closed (raising SessionLockAcquisitionError without
    unreplicated mutation), while WebSocket channels recover gracefully.
    """
    t0 = time.perf_counter()
    # Provide an unreachable Redis port while Redis IS configured
    offline_engine = ContextEngine(redis_url="redis://127.0.0.1:54321/0")

    # Must report offline / degraded health status
    assert offline_engine.conn_manager.is_configured is True
    assert offline_engine.is_redis_available is False
    assert offline_engine.is_degraded is True
    health = offline_engine.get_health_status()
    assert health["mode"] == "standalone"
    assert health["redis_connected"] is False
    assert health["is_degraded"] is True

    sid = f"f20_offline_session_{uuid.uuid4().hex[:8]}"
    ctx = offline_engine.get_or_create_context(sid, language="mr-IN")
    assert ctx.session_id == sid
    baseline_version = ctx.version
    baseline_turn_count = ctx.turn_count

    # Active session_lock & process_turn MUST fail closed rather than falling back to local lock
    with pytest.raises(SessionLockAcquisitionError):
        with offline_engine.session_lock(sid, timeout=0.2):
            pass

    with pytest.raises(SessionLockAcquisitionError):
        offline_engine.process_turn(sid, "मला सीबीएस ते नाशिक रोड जायचं आहे.", language="mr-IN")

    # Session context must remain unchanged and NOT marked cluster-replicated
    unchanged_ctx = offline_engine.get_context(sid)
    assert unchanged_ctx is not None
    assert unchanged_ctx.version == baseline_version
    assert unchanged_ctx.turn_count == baseline_turn_count
    assert unchanged_ctx.origin is None
    assert unchanged_ctx.destination is None
    assert unchanged_ctx.recent_turns == []
    assert offline_engine.is_session_cluster_replicated(sid) is False

    # Verify API/channel controlled degraded recovery when SessionLockAcquisitionError occurs
    monkeypatch.setattr("backend.app.api.websocket_routes.context_engine", offline_engine)
    client = TestClient(app)
    with client.websocket_connect("/ws/conversation") as ws:
        ready = ws.receive_json()
        assert ready["type"] == "ready"
        ws_sid = ready["session_id"]

        ws.send_json({
            "type": "text",
            "text": "मला सीबीएस ते नाशिक रोड जायचं आहे.",
            "language": "mr-IN",
        })
        frames = []
        for _ in range(8):
            msg = ws.receive_json()
            frames.append(msg)
            if msg.get("type") == "status" and msg.get("status") == "listening":
                break

        assert any(
            f.get("type") == "error"
            and f.get("code") == "SESSION_LOCK_UNAVAILABLE"
            and "temporarily unavailable" in (f.get("message") or "")
            for f in frames
        )
        assert frames[-1] == {"type": "status", "status": "listening"}

        # Channel stays healthy and responsive after degraded recovery
        ws.send_json({"type": "ping"})
        pong = ws.receive_json()
        assert pong == {"type": "pong"}

    ws_ctx = offline_engine.get_context(ws_sid)
    assert ws_ctx is None or (ws_ctx.origin is None and ws_ctx.destination is None and ws_ctx.turn_count == 0)

    elapsed_ms = (time.perf_counter() - t0) * 1000
    print(f"\n[F20 SUCCESS] Redis offline fail-closed lock & channel recovery verified in {elapsed_ms:.2f}ms")


def test_f20b_redis_state_mapping_local_fallback_outside_active_lock(monkeypatch):
    """
    F20b: Preserves legitimate RedisStateMapping degraded local fallback outside an active
    configured-Redis session lock, plus unconfigured standalone ContextEngine operation.
    """
    t0 = time.perf_counter()
    bad_mgr = RedisConnectionManager(
        redis_url="redis://127.0.0.1:54321/0",
        socket_timeout=0.2,
        socket_connect_timeout=0.2,
    )
    assert bad_mgr.is_configured is True
    assert bad_mgr.is_available is False
    assert bad_mgr.is_degraded is True

    # 1. Unlocked RedisStateMapping falls back cleanly to local_unreplicated cache
    mapping = RedisStateMapping(prefix="citylinc:f20_unlocked:", conn_manager=bad_mgr)
    deg_sid = f"f20b_deg_{uuid.uuid4().hex[:8]}"
    mapping[deg_sid] = SessionTransitContext(session_id=deg_sid, origin="CBS", destination="Nashik Road")
    stored = mapping[deg_sid]
    assert stored.origin == "CBS"
    assert stored.destination == "Nashik Road"
    assert stored.metadata.get("is_degraded") is True
    assert stored.metadata.get("storage_mode") == "local_unreplicated"

    # 2. Genuine standalone mode (REDIS_URL unset) continues to operate without Redis
    monkeypatch.setattr(settings, "REDIS_URL", "")
    standalone_engine = ContextEngine(redis_url="")
    assert standalone_engine.conn_manager.is_configured is False
    assert standalone_engine.is_redis_available is False

    sid = f"f20b_standalone_{uuid.uuid4().hex[:8]}"
    ctx = standalone_engine.get_or_create_context(sid, language="mr-IN")
    assert ctx.session_id == sid
    turn = standalone_engine.process_turn(sid, "मला सीबीएस ते नाशिक रोड जायचं आहे.", language="mr-IN")
    assert turn["intent"] == "route_search"
    assert len(turn["response_text"]) > 10

    phone = "+919822001122"
    standalone_engine.save_caller_memory(phone, sid)
    assert phone in standalone_engine.caller_memory

    retrieved_ctx = standalone_engine.get_context(sid)
    assert retrieved_ctx is not None
    assert retrieved_ctx.origin is not None
    assert retrieved_ctx.destination is not None

    standalone_engine.clear_context(sid)
    assert standalone_engine.get_context(sid) is None

    elapsed_ms = (time.perf_counter() - t0) * 1000
    print(f"\n[F20b SUCCESS] Unlocked RedisStateMapping & unconfigured standalone fallback verified in {elapsed_ms:.2f}ms")


# ----------------------------------------------------------------------
# F21: STT Timeout Fallback
# ----------------------------------------------------------------------
@pytest.mark.asyncio
async def test_f21_stt_timeout_fallback():
    """F21: Verify STT timeout gracefully falls back to Free STT without crashing pipeline."""
    t0 = time.perf_counter()
    client = SarvamSTTClient(api_key="valid_test_key_12345")
    sarvam_circuit_breaker.reset()

    # Simulate timeout in HTTP request to Sarvam using httpx.ReadTimeout
    async def mock_timeout_post(*args, **kwargs):
        raise httpx.ReadTimeout("Sarvam STT gateway timed out after 4.0s")

    mock_free_res = {
        "transcript": "गंगापूर गाव ते सीबीएस बस",
        "language_code": "mr-IN",
        "provider": "google_free",
        "is_fallback": True
    }

    dummy_audio = b"RIFF" + b"\x00" * 3200

    with patch("httpx.AsyncClient.post", side_effect=mock_timeout_post):
        with patch.object(client, "_try_free_stt_fallback", AsyncMock(return_value=mock_free_res)):
            res = await client.transcribe(audio_bytes=dummy_audio, language_code="mr-IN")
            assert res is not None
            assert res["transcript"] == "गंगापूर गाव ते सीबीएस बस"
            assert res.get("provider") == "google_free"
            assert res.get("is_fallback") is True

    sarvam_circuit_breaker.reset()
    elapsed_ms = (time.perf_counter() - t0) * 1000
    print(f"\n[F21 SUCCESS] STT timeout fallback verified in {elapsed_ms:.2f}ms")


# ----------------------------------------------------------------------
# F22: LLM Timeout Fallback
# ----------------------------------------------------------------------
@pytest.mark.asyncio
async def test_f22_llm_timeout_fallback():
    """F22: Verify LLM timeout triggers localized polite fallback without unhandled exception."""
    t0 = time.perf_counter()
    sid = f"f22_llm_session_{uuid.uuid4().hex[:8]}"

    # Mock Gemini client to raise asyncio.TimeoutError
    with patch.object(
        response_orchestrator.gemini_client,
        "generate_response",
        AsyncMock(side_effect=asyncio.TimeoutError("Gemini 3.5 Flash timeout after 8000ms"))
    ):
        res = await response_orchestrator.orchestrate(
            user_query="नाशिक शहरातील पर्यटनासाठी काही खास टिप्स सांगा.",
            session_id=sid,
            language="mr-IN"
        )
        assert res is not None
        assert res.response_source in ("degraded_recovery", "fallback")
        assert res.handled_deterministically is True
        assert any(phrase in res.text for phrase in ("मी सिटीलिंक नाशिक बस सहाय्यक आहे", "तांत्रिक अडचणीमुळे"))
        assert len(res.speech_text) > 5

    elapsed_ms = (time.perf_counter() - t0) * 1000
    print(f"\n[F22 SUCCESS] LLM timeout fallback verified in {elapsed_ms:.2f}ms (latency: {res.latency_ms:.2f}ms)")


# ----------------------------------------------------------------------
# F23: TTS Failure Boundary
# ----------------------------------------------------------------------
@pytest.mark.asyncio
async def test_f23_tts_failure_boundary():
    """F23: Verify failure boundary cascades from Sarvam to Edge-TTS to static audio cache without crashing."""
    t0 = time.perf_counter()
    client = SarvamTTSClient(api_key="valid_dummy_key_12345")
    sarvam_circuit_breaker.reset()

    # Step 1: Sarvam fails with HTTP 500
    mock_resp = MagicMock()
    mock_resp.status_code = 500
    mock_resp.text = "Internal Server Error"

    # Step 2: Edge-TTS also fails (offline)
    mock_edge_fail = AsyncMock(return_value=None)

    with patch("httpx.AsyncClient.post", AsyncMock(return_value=mock_resp)):
        with patch.object(edge_tts_service, "synthesize", new=mock_edge_fail):
            res = await client.synthesize(text="नमस्कार", language_code="mr-IN")
            assert res is not None
            # Must cascade to static emergency chime fallback
            assert res.get("is_fallback") is True
            assert "matched_cache_key" in res
            assert len(res.get("audio_base64", "")) > 0

    sarvam_circuit_breaker.reset()
    elapsed_ms = (time.perf_counter() - t0) * 1000
    print(f"\n[F23 SUCCESS] TTS failure boundary verified in {elapsed_ms:.2f}ms (cache_key: {res.get('matched_cache_key')})")


# ----------------------------------------------------------------------
# F24: Duplicate Webhook Idempotency
# ----------------------------------------------------------------------
def test_f24_duplicate_webhook_idempotency():
    """F24: Verify duplicate carrier status webhooks are completely idempotent and do not corrupt call quota."""
    t0 = time.perf_counter()
    client = TestClient(app)
    uid = random.randint(10000000, 99999999)
    user = f"+9198{uid}"
    call_id = f"f24_call_{uid}"

    # 1. First status event: 'answered'
    res1 = client.post(
        "/api/telephony/exotel/status",
        json={"From": user, "CallSid": call_id, "status": "answered"}
    )
    assert res1.status_code == 200
    assert res1.json()["status"] == "processed"
    assert res1.json()["count"] == 1
    assert res1.json()["remaining"] == 2

    # 2. Duplicate status event: 'answered' with exact same CallSid
    res2 = client.post(
        "/api/telephony/exotel/status",
        json={"From": user, "CallSid": call_id, "status": "answered"}
    )
    assert res2.status_code == 200
    assert res2.json()["status"] == "processed"
    assert res2.json()["count"] == 1  # Crucial: did NOT increment to 2!
    assert res2.json()["remaining"] == 2

    # 3. Third duplicate: 'in-progress'
    res3 = client.post(
        "/api/telephony/exotel/status",
        json={"From": user, "CallSid": call_id, "status": "in-progress"}
    )
    assert res3.status_code == 200
    assert res3.json()["count"] == 1

    elapsed_ms = (time.perf_counter() - t0) * 1000
    print(f"\n[F24 SUCCESS] Duplicate webhook idempotency verified in {elapsed_ms:.2f}ms")


# ----------------------------------------------------------------------
# F25: Worker Restart Resilience
# ----------------------------------------------------------------------
@pytest.mark.asyncio
async def test_f25_worker_restart_resilience():
    """F25: Verify call_restriction_service recovers and cleans active call timeouts after process restart."""
    t0 = time.perf_counter()

    # Register an active call via official service API
    uid = random.randint(10000000, 99999999)
    user = f"+9198{uid}"
    expired_cid = f"f25_expired_call_{uid}"

    reg = await call_restriction_service.register_connected_call(
        provider_call_id=expired_cid,
        raw_phone=user
    )
    assert reg.allowed is True

    # Force the deadline_at in SQLite database to a past timestamp
    past_iso = "2020-01-01T00:00:00+00:00"
    with call_restriction_service.storage._get_connection() as conn:
        conn.execute(
            "UPDATE call_records SET deadline_at = ? WHERE provider_call_id = ?",
            (past_iso, expired_cid)
        )

    # Execute worker restart recovery routine
    recovered_count = call_restriction_service.recover_active_call_timeouts()
    assert recovered_count >= 1

    # Verify the expired call record was marked as terminated at limit
    rec = call_restriction_service.storage.get_call_record(expired_cid)
    assert rec["status"] == "timeout"
    assert rec["termination_reason"] == "max_duration_180s"

    elapsed_ms = (time.perf_counter() - t0) * 1000
    print(f"\n[F25 SUCCESS] Worker restart resilience verified in {elapsed_ms:.2f}ms (recovered: {recovered_count})")
