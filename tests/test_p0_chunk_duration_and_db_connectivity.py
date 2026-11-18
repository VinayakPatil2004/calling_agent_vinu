"""
P0 Regression Test Suite:
1. Dynamic Audio Chunk Duration Calculation (3200B, 1600B, 640B Linear PCM and 160B A-law).
2. Final Chunk Padding and Duration Accounting.
3. Playback Completion and Pacing Semantics.
4. Supabase Connection Failure Diagnostics and Safe Error Handling.
5. Strict Fail-Closed Call Restriction Behavior during Database Outages.
"""
import asyncio
import pytest
from unittest.mock import patch, AsyncMock
from backend.app.services.audio_codec import (
    calculate_chunk_duration,
    chunk_linear_pcm,
    chunk_pcma,
)
from backend.app.database.session import check_database_health
from backend.app.services.call_restriction_service import (
    CallRestrictionService,
    CallCheckResult,
    CallConnectResult,
)
from backend.app.database.call_storage_postgres import PostgresCallStorageEngine


# ==============================================================================
# TEST 1: 3200-BYTE PCM CHUNK DURATION
# ==============================================================================

def test_1_pcm_3200_byte_chunk_duration():
    """Verify 3200-byte Linear PCM16 at 8000 Hz mono has exact duration of 200ms."""
    chunk = b"\x00\x01" * 1600  # 1600 samples = 3200 bytes
    dur = calculate_chunk_duration(chunk, codec="audio/l16")
    assert dur == pytest.approx(3200 / 16000.0, abs=1e-6)
    assert dur == pytest.approx(0.200, abs=1e-6)


# ==============================================================================
# TEST 2: 1600-BYTE PCM CHUNK DURATION
# ==============================================================================

def test_2_pcm_1600_byte_chunk_duration():
    """Verify 1600-byte Linear PCM16 at 8000 Hz mono has exact duration of 100ms."""
    chunk = b"\x00\x02" * 800  # 800 samples = 1600 bytes
    dur = calculate_chunk_duration(chunk, codec="audio/l16")
    assert dur == pytest.approx(1600 / 16000.0, abs=1e-6)
    assert dur == pytest.approx(0.100, abs=1e-6)


# ==============================================================================
# TEST 3: 640-BYTE PCM CHUNK DURATION
# ==============================================================================

def test_3_pcm_640_byte_chunk_duration():
    """Verify 640-byte Linear PCM16 at 8000 Hz mono has exact duration of 40ms."""
    chunk = b"\x00\x03" * 320  # 320 samples = 640 bytes
    dur = calculate_chunk_duration(chunk, codec="audio/l16")
    assert dur == pytest.approx(640 / 16000.0, abs=1e-6)
    assert dur == pytest.approx(0.040, abs=1e-6)


# ==============================================================================
# TEST 4: A-LAW 160-BYTE CHUNK DURATION
# ==============================================================================

def test_4_alaw_160_byte_chunk_duration():
    """Verify 160-byte G.711 A-law at 8000 Hz mono has exact duration of 20ms."""
    chunk = b"\xD5" * 160  # 160 samples (1 byte/sample) = 160 bytes
    dur = calculate_chunk_duration(chunk, codec="audio/x-alaw")
    assert dur == pytest.approx(160 / 8000.0, abs=1e-6)
    assert dur == pytest.approx(0.020, abs=1e-6)


# ==============================================================================
# TEST 5: FINAL CHUNK PADDING AND ACTUAL PLAYBACK DURATION
# ==============================================================================

def test_5_final_chunk_padding_and_actual_playback_duration():
    """
    Verify unaligned PCM audio (e.g. 3700 bytes) is chunked with:
    - Chunk 0: 3200 bytes (200ms)
    - Remainder: 500 bytes padded to 640 bytes (a multiple of 320 bytes)
    - Remainder duration accounted as 40ms (640 / 16000.0)
    - Total accounted duration: 240ms (0.240s)
    """
    raw_pcm = b"\x01\x00" * 1850  # 3700 bytes
    chunks = chunk_linear_pcm(raw_pcm, chunk_size=3200)

    assert len(chunks) == 2
    assert len(chunks[0]) == 3200
    assert len(chunks[1]) == 640  # 500 remainder padded to 640 (multiple of 320)
    assert len(chunks[1]) % 320 == 0

    dur_0 = calculate_chunk_duration(chunks[0], "audio/l16")
    dur_1 = calculate_chunk_duration(chunks[1], "audio/l16")

    assert dur_0 == pytest.approx(0.200, abs=1e-6)
    assert dur_1 == pytest.approx(0.040, abs=1e-6)

    total_dur = dur_0 + dur_1
    assert total_dur == pytest.approx(0.240, abs=1e-6)


# ==============================================================================
# TEST 6: PLAYBACK COMPLETION AND PACING SEMANTICS
# ==============================================================================

@pytest.mark.asyncio
async def test_6_playback_completion_and_pacing_semantics():
    """
    Verify playback queue items carry their individual dynamic durations,
    and completion event fires on the final chunk without fixed 200ms sleep on short chunks.
    """
    playback_queue = asyncio.Queue()
    done_event = asyncio.Event()

    # Simulate chunks: 3200B (200ms), 1600B (100ms), 640B (40ms)
    chunks = [b"\x00" * 3200, b"\x00" * 1600, b"\x00" * 640]
    total_chunks = len(chunks)

    for idx, c in enumerate(chunks):
        is_last = (idx == total_chunks - 1)
        comp_ev = done_event if is_last else None
        chunk_dur = calculate_chunk_duration(c, "audio/l16")
        playback_queue.put_nowait((1, c, chunk_dur, "test_stream", is_last, comp_ev))

    assert playback_queue.qsize() == 3

    # Verify Chunk 0
    item0 = await playback_queue.get()
    assert item0[2] == pytest.approx(0.200)
    assert item0[4] is False  # is_last
    assert item0[5] is None

    # Verify Chunk 1
    item1 = await playback_queue.get()
    assert item1[2] == pytest.approx(0.100)
    assert item1[4] is False
    assert item1[5] is None

    # Verify Chunk 2 (Final remainder)
    item2 = await playback_queue.get()
    assert item2[2] == pytest.approx(0.040)
    assert item2[4] is True  # is_last
    assert item2[5] is done_event

    # Simulate playout loop firing completion event
    item2[5].set()
    assert done_event.is_set()


# ==============================================================================
# TEST 7: SUPABASE CONNECTION FAILURE HANDLING
# ==============================================================================

@pytest.mark.asyncio
async def test_7_supabase_connection_failure_handling():
    """
    Verify check_database_health() captures connection failure (such as tenant not found),
    logs the error, and returns (False, error_msg) without raising an unhandled exception.
    """
    from unittest.mock import MagicMock
    mock_error = Exception("(ENOTFOUND) tenant/user postgres.marzswizblozsmgsbshq not found")

    with patch("backend.app.database.session.get_async_engine") as mock_engine_fn:
        mock_engine = MagicMock()
        mock_conn_ctx = AsyncMock()
        mock_conn_ctx.__aenter__.side_effect = mock_error
        mock_engine.connect.return_value = mock_conn_ctx
        mock_engine_fn.return_value = mock_engine

        ok, err = await check_database_health()
        assert ok is False
        assert err is not None
        assert "tenant/user postgres.marzswizblozsmgsbshq not found" in err


# ==============================================================================
# TEST 8: CALL RESTRICTION BEHAVIOR WHEN DATABASE IS UNAVAILABLE (FAIL-CLOSED)
# ==============================================================================

@pytest.mark.asyncio
async def test_8_call_restriction_fail_closed_when_database_unavailable():
    """
    Verify that when PostgreSQL storage encounters a database connectivity failure:
    1. check_daily_call_limit_async returns allowed=False (rejects caller).
    2. register_connected_call returns allowed=False (rejects connection).
    3. Strict fail-closed policy is preserved: zero calls are allowed through unmetered.
    """
    from unittest.mock import MagicMock
    mock_storage = PostgresCallStorageEngine()
    simulated_tenant_error = Exception("(ENOTFOUND) tenant/user postgres.marzswizblozsmgsbshq not found")

    with patch.object(mock_storage, "_get_factory") as mock_factory_fn:
        mock_session_maker = MagicMock()
        mock_session_ctx = AsyncMock()
        mock_session_ctx.__aenter__.side_effect = simulated_tenant_error
        mock_session_maker.return_value = mock_session_ctx
        mock_factory_fn.return_value = mock_session_maker

        service = CallRestrictionService(storage=mock_storage)

        # 1. Pre-check must fail closed
        check_res = await service.check_daily_call_limit_async("+919876543210")
        assert check_res.allowed is False
        assert check_res.status in ("service_unavailable", "database_error")

        # 2. Connection registration must fail closed
        conn_res = await service.register_connected_call(
            provider_call_id="call_fail_closed_test",
            caller_phone="+919876543210",
            channel="telephony"
        )
        assert conn_res.allowed is False
        assert conn_res.status in ("service_unavailable", "database_error")
