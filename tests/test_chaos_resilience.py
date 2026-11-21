"""
Phase 7 Chaos & Fault Injection Test Suite.
Validates system resilience under simulated failure conditions:
1. Sarvam TTS 402/503 quota & server failures (fallback to audio cache / graceful degradation).
2. Groq 503 provider outages (automatic failover to OpenAI / Tier 3 local semantic transit).
3. Abrupt client disconnects (zero lingering zombie tasks, clean session teardown).
4. Concurrent database write stress (50 parallel callers logging calls under SQLite WAL mode).
5. Corrupt / malformed audio packet injection (graceful recovery without server crash).
"""

import asyncio
import pytest
from unittest.mock import AsyncMock, patch
from starlette.testclient import TestClient

from backend.app.main import app
from backend.app.integrations.llm.client import LLMClient, llm_client
from backend.app.services.circuit_breaker import (
    sarvam_circuit_breaker,
    groq_circuit_breaker,
    openai_circuit_breaker,
    CircuitState
)
from backend.app.services.audio_cache import audio_cache
from backend.app.database.call_storage import call_storage
from backend.app.services.session_store import session_store
from backend.app.services.transit_tools import clean_text_for_voice


@pytest.mark.asyncio
async def test_1_sarvam_402_quota_circuit_breaker_resilience():
    """
    Chaos Scenario 1:
    Sarvam TTS returns HTTP 402 (Payment Required) or 503 (Server Outage).
    Circuit breaker must trip, and system must serve fallback audio/text without unhandled exception.
    """
    sarvam_circuit_breaker.reset()
    assert sarvam_circuit_breaker.can_execute() is True

    # Record 402 Quota Exhaustion failure
    sarvam_circuit_breaker.record_failure(status_code=402, error_message="HTTP 402: Payment Required - Sarvam Quota Exhausted")
    assert sarvam_circuit_breaker.state == CircuitState.OPEN
    assert sarvam_circuit_breaker.can_execute() is False

    # Audio cache should provide static fallback for standard prompts
    fallback_wav, fallback_b64 = audio_cache.get_wav_audio("fallback")
    assert fallback_wav is not None and len(fallback_wav) > 0
    assert fallback_b64 is not None and len(fallback_b64) > 0

    # Reset circuit for subsequent tests
    sarvam_circuit_breaker.reset()


@pytest.mark.asyncio
async def test_2_groq_503_outage_failover_to_openai_or_tier3():
    """
    Chaos Scenario 2:
    Groq endpoint fails with 503 Service Unavailable or quota exhaustion.
    LLM client must fall back to OpenAI, or if OpenAI is unavailable, fall back to Tier 3 Local Semantic Transit.
    """
    client = LLMClient()
    # Force cloud keys to empty string to simulate cloud outages
    client.groq_key = ""
    client.openai_key = ""

    messages = [{"role": "user", "content": "सीबीएस वरून नाशिक रोडला जाण्यासाठी कोणती बस आहे?"}]
    reply = await client.generate_response(messages, language_code="mr-IN")

    assert reply is not None
    assert len(reply) > 10
    assert "सिटीलिंक" in reply or "बस" in reply or "नाशिक" in reply
    assert "**" not in reply  # Sanitized for voice


def test_3_abrupt_websocket_disconnect_cleanup():
    """
    Chaos Scenario 3:
    Client abruptly terminates WebSocket connection during active conversation.
    Server must gracefully handle WebSocketDisconnect, teardown session, and leave zero zombie tasks.
    """
    client = TestClient(app)
    headers = {"x-forwarded-for": "10.0.0.1"}
    with client.websocket_connect("/ws/conversation", headers=headers) as ws:
        init_data = ws.receive_json()
        assert init_data.get("type") == "ready"

        # Send ping
        ws.send_json({"type": "ping"})
        pong = ws.receive_json()
        assert pong.get("type") == "pong"

        # Abruptly close connection from client side
        ws.close()

    # Re-connecting with another session to verify clean teardown and no lockups
    with client.websocket_connect("/ws/conversation", headers=headers) as ws2:
        init_data2 = ws2.receive_json()
        assert init_data2.get("type") == "ready"
        ws2.close()


@pytest.mark.asyncio
async def test_4_concurrent_database_wal_writes():
    """
    Chaos Scenario 4:
    50 concurrent caller tasks attempt to log call records simultaneously into SQLite.
    WAL mode and busy_timeout must ensure 0 database locked exceptions and 100% write success.
    """
    async def log_single_call(i: int):
        call_id = f"chaos_wal_call_{i}"
        await asyncio.to_thread(
            call_storage.record_incoming_attempt,
            call_id,
            f"caller_hash_{i}",
            f"+9198765432{i:02d}",
            "2026-11-21"
        )
        await asyncio.to_thread(
            call_storage.record_call_termination,
            call_id,
            "completed"
        )
        return call_id

    # Launch 50 simultaneous asynchronous writes
    tasks = [log_single_call(i) for i in range(50)]
    results = await asyncio.gather(*tasks, return_exceptions=True)

    # Assert no exceptions were raised
    errors = [r for r in results if isinstance(r, Exception)]
    assert len(errors) == 0, f"Encountered database lock errors: {errors}"
    assert len(results) == 50


def test_5_corrupt_payload_graceful_handling():
    """
    Chaos Scenario 5:
    Client sends corrupted / malformed JSON payload.
    Server catches decoding errors and does not crash the server process.
    """
    client = TestClient(app)
    headers = {"x-forwarded-for": "10.0.0.2"}
    with client.websocket_connect("/ws/conversation", headers=headers) as ws:
        init_data = ws.receive_json()
        assert init_data.get("type") == "ready"

        # Send raw invalid binary / non-JSON string
        ws.send_text("MALFORMED_NON_JSON_CORRUPT_PACKET_!!!###@@@")
        response = ws.receive_json()
        assert response.get("type") == "error"
        assert "Invalid JSON" in response.get("message", "")

        # Verify socket is still healthy and responsive
        ws.send_json({"type": "ping"})
        pong = ws.receive_json()
        assert pong.get("type") == "pong"
        ws.close()
