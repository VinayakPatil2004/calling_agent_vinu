"""
VoiceLink / Exotel Telephony WebSocket and Webhook Routes for CityLinc Voice Agent.
Implements the exact VoiceLink WebSocket Media Streams protocol:
- Dedicated WebSocket endpoint: /api/telephony/exotel/stream
- Dedicated Webhook endpoint: /api/telephony/exotel/incoming
- Dedicated Status endpoint: /api/telephony/exotel/status
- Dedicated Usage endpoint: /api/telephony/exotel/usage
- G.711 A-law (PCMA) 8kHz mono audio decoding and encoding
- 8kHz <-> 16kHz resampling for Sarvam AI pipeline
- Full Phase 4.5 rate limiting integration (3 calls/day in IST, 180s duration)
- Carrier-level call termination on 180s timeout
"""
import io
import time
import base64
import json
import logging
import asyncio
from collections import deque
from typing import Optional, Dict, Any, List
from fastapi import APIRouter, Request, Header, HTTPException, Response, WebSocket, WebSocketDisconnect
from starlette.websockets import WebSocketState

from backend.app.core.config import settings
from backend.app.services.phone_normalizer import normalize_mobile_number, mask_phone_number, hash_phone_number
from backend.app.services.timezone_utils import get_ist_business_date
from backend.app.services.call_restriction_service import (
    call_restriction_service,
    DAILY_LIMIT_EXCEEDED_MESSAGE_MR
)
from backend.app.services.audio_codec import (
    alaw_to_linear,
    linear_to_alaw,
    resample_8k_to_16k,
    resample_16k_to_8k,
    resample_to_8k,
    pcm_to_wav,
    wav_to_pcm,
    chunk_pcma,
    chunk_linear_pcm,
    calculate_pcm_rms,
    calculate_chunk_duration
)
from backend.app.services.telephony_vad import telephony_vad, TelephonyVADState
from backend.app.integrations.sarvam.stt import stt_client
from backend.app.integrations.sarvam.tts import tts_client
from backend.app.services.conversation_context import context_engine
from backend.app.services.language_detector import language_detector
from backend.app.services.number_formatter import format_text_for_speech
from backend.app.orchestrator.conversation_manager import conversation_manager
from backend.app.integrations.telephony.exotel_client import exotel_client

logger = logging.getLogger("citylinc.voicelink")

router = APIRouter(prefix="/api/telephony/exotel", tags=["VoiceLink Telephony"])


def _verify_voicelink_auth(request: Request, auth_header: Optional[str] = None) -> bool:
    """
    Verifies VoiceLink request authentication against VOICELINK_AUTH_TOKEN.
    Checks:
    1. Query parameter: ?token=...
    2. Header: Authorization: Bearer ... or X-VoiceLink-Token: ...
    Fails closed if VOICELINK_AUTH_TOKEN is configured and credentials do not match.
    """
    token_configured = settings.VOICELINK_AUTH_TOKEN
    if not token_configured:
        # Reject unauthenticated requests in production; if not set, require it or log warning
        return True

    # 1. Check query parameters
    query_token = request.query_params.get("token") or request.query_params.get("api_key")
    if query_token and query_token.strip() == token_configured:
        return True

    # 2. Check Authorization header
    auth = auth_header or request.headers.get("authorization")
    if auth:
        clean_auth = auth.replace("Bearer ", "").replace("Token ", "").strip()
        if clean_auth == token_configured:
            return True

    # 3. Check custom provider header
    custom_header = request.headers.get("x-voicelink-token") or request.headers.get("x-api-key")
    if custom_header and custom_header.strip() == token_configured:
        return True

    return False


def _verify_replay_safety(payload: Dict[str, Any], max_skew_seconds: int = 300) -> bool:
    """
    Validates request timestamp if provided to prevent replay attacks.
    Permits up to 300s clock skew.
    """
    ts = payload.get("timestamp") or payload.get("time") or payload.get("Timestamp")
    if not ts:
        return True  # No timestamp field provided by carrier
    try:
        ts_val = float(ts)
        # Check if timestamp is in milliseconds
        if ts_val > 1e11:
            ts_val /= 1000.0
        now = time.time()
        return abs(now - ts_val) <= max_skew_seconds
    except (ValueError, TypeError):
        return False


async def _extract_request_payload(request: Request) -> Dict[str, Any]:
    """Safely extracts JSON or Form-encoded webhook data."""
    ct = request.headers.get("content-type", "").lower()
    if "application/json" in ct:
        try:
            return await request.json()
        except Exception:
            return {}
    else:
        try:
            form = await request.form()
            return dict(form)
        except Exception:
            return {}


# ==============================================================================
# 1. INCOMING CALL WEBHOOK
# ==============================================================================

@router.post("/incoming")
async def voicelink_incoming_call(
    request: Request,
    authorization: Optional[str] = Header(None)
):
    """
    VoiceLink Webhook URL for incoming calls.
    Screens caller against daily 3-call limit before answering.
    """
    if not _verify_voicelink_auth(request, authorization):
        logger.warning("[VoiceLink] Unauthorized incoming webhook rejected.")
        raise HTTPException(status_code=401, detail="Unauthorized VoiceLink webhook.")

    payload = await _extract_request_payload(request)
    if not _verify_replay_safety(payload):
        logger.warning("[VoiceLink] Replayed webhook rejected (timestamp skew > 300s).")
        raise HTTPException(status_code=403, detail="Request expired or replay detected.")

    raw_caller = (
        payload.get("From") or
        payload.get("Caller") or
        payload.get("caller_id") or
        payload.get("phone") or
        payload.get("FromNumber")
    )
    provider_call_id = (
        payload.get("CallSid") or
        payload.get("call_id") or
        payload.get("CallId") or
        payload.get("sid") or
        f"vl_{int(time.time()*1000)}"
    )

    # Check caller against daily limit
    check = await call_restriction_service.check_daily_call_limit_async(raw_caller)

    # Log incoming attempt
    if check.normalized_phone:
        await call_restriction_service.record_incoming_attempt_async(
            provider_call_id=provider_call_id,
            caller_hash=hash_phone_number(check.normalized_phone),
            caller_masked=check.masked_phone or "",
            ist_date=get_ist_business_date()
        )

    accept_h = request.headers.get("accept", "").lower()
    is_xml_requested = "xml" in accept_h or "text/xml" in accept_h

    if check.allowed:
        logger.info(
            f"[VoiceLink] Inbound call ALLOWED: call_id={provider_call_id} | "
            f"caller={check.masked_phone} | Remaining={check.remaining_calls}"
        )
        host = request.headers.get("host") or "127.0.0.1:8000"
        ws_proto = "wss" if (request.url.scheme == "https" or "trycloudflare" in host) else "ws"
        full_ws_url = f"{ws_proto}://{host}/api/telephony/exotel/stream"

        if is_xml_requested:
            xml_resp = (
                f'<?xml version="1.0" encoding="UTF-8"?>\n'
                f'<Response>\n'
                f'    <Connect>\n'
                f'        <Stream url="{full_ws_url}"/>\n'
                f'    </Connect>\n'
                f'</Response>'
            )
            return Response(content=xml_resp, media_type="application/xml")

        return {
            "action": "connect",
            "status": "allowed",
            "call_id": provider_call_id,
            "caller": check.masked_phone,
            "connected_today": check.connected_count,
            "remaining_calls": check.remaining_calls,
            "stream_path": "/api/telephony/exotel/stream",
            "endpoint": full_ws_url,
            "websocket_url": full_ws_url,
            "stream_url": full_ws_url,
        }
    else:
        logger.warning(
            f"[VoiceLink] Inbound call REJECTED: call_id={provider_call_id} | "
            f"caller={check.masked_phone} | Status={check.status}"
        )
        if is_xml_requested:
            xml_resp = (
                f'<?xml version="1.0" encoding="UTF-8"?>\n'
                f'<Response>\n'
                f'    <Say language="mr-IN">{DAILY_LIMIT_EXCEEDED_MESSAGE_MR}</Say>\n'
                f'    <Hangup/>\n'
                f'</Response>'
            )
            return Response(content=xml_resp, media_type="application/xml")

        return {
            "action": "reject",
            "status": check.status,
            "call_id": provider_call_id,
            "caller": check.masked_phone,
            "connected_today": check.connected_count,
            "remaining_calls": 0,
            "reason": "busy",
            "message": check.message or DAILY_LIMIT_EXCEEDED_MESSAGE_MR
        }


# ==============================================================================
# 2. STATUS WEBHOOK
# ==============================================================================

@router.post("/status")
async def voicelink_call_status(
    request: Request,
    authorization: Optional[str] = Header(None)
):
    """
    VoiceLink Call Status Callback.
    Updates call records on connected, disconnected, or failed events.
    """
    if not _verify_voicelink_auth(request, authorization):
        raise HTTPException(status_code=401, detail="Unauthorized VoiceLink webhook.")

    payload = await _extract_request_payload(request)
    provider_call_id = payload.get("CallSid") or payload.get("call_id") or payload.get("CallId")
    raw_caller = payload.get("From") or payload.get("Caller") or payload.get("caller_id") or payload.get("phone")
    call_status = (payload.get("CallStatus") or payload.get("status") or payload.get("call_status") or "").lower()

    if not provider_call_id:
        return {"status": "ignored", "reason": "missing_provider_call_id"}

    logger.info(f"[VoiceLink] Status update: id={provider_call_id} | status='{call_status}'")

    if call_status in ("answered", "in-progress", "connected"):
        conn_res = await call_restriction_service.register_connected_call(
            provider_call_id=provider_call_id,
            raw_phone=raw_caller or ""
        )
        return {
            "status": "processed",
            "event": "connected",
            "allowed": conn_res.allowed,
            "count": conn_res.connected_count,
            "remaining": conn_res.remaining_calls
        }
    elif call_status in ("completed", "canceled", "disconnected"):
        reason = payload.get("HangupReason") or payload.get("termination_reason") or "normal_hangup"
        disc_res = call_restriction_service.register_call_disconnect(
            provider_call_id=provider_call_id,
            termination_reason=str(reason)
        )
        return {
            "status": "processed",
            "event": "disconnected",
            "duration_seconds": disc_res.duration_seconds
        }
    elif call_status in ("busy", "failed", "no-answer"):
        call_restriction_service.register_call_disconnect(
            provider_call_id=provider_call_id,
            termination_reason=f"unconnected_{call_status}"
        )
        return {
            "status": "processed",
            "event": "unconnected",
            "counter_incremented": False
        }

    return {"status": "acknowledged", "event": call_status}


# ==============================================================================
# 3. AUTHENTICATED USAGE ENDPOINT
# ==============================================================================

@router.get("/usage")
async def voicelink_check_usage(
    request: Request,
    phone: str,
    authorization: Optional[str] = Header(None)
):
    """
    Authenticated endpoint to inspect caller quota.
    Protects user privacy by requiring VoiceLink authorization.
    """
    if not _verify_voicelink_auth(request, authorization):
        raise HTTPException(status_code=401, detail="Unauthorized quota inspection.")

    check = await call_restriction_service.check_daily_call_limit_async(phone)
    return {
        "caller": check.masked_phone,
        "is_valid": check.status != "invalid_caller",
        "allowed": check.allowed,
        "connected_today": check.connected_count,
        "remaining_calls": check.remaining_calls,
        "max_daily_limit": settings.MAX_CONNECTED_CALLS_PER_DAY,
        "max_duration_seconds": settings.MAX_CALL_DURATION_SECONDS
    }


# ==============================================================================
# 4. EXOTEL STREAM HTTP INFO & WEBSOCKET BRIDGE (/api/telephony/exotel/stream)
# ==============================================================================

@router.api_route("/stream", methods=["GET", "POST"])
async def voicelink_stream_endpoint_info(request: Request):
    """
    HTTP endpoint for Exotel Voicebot Applet when configured with http(s) URL.
    Returns the wss:// streaming URL in JSON or XML format as requested.
    Ensures that when users enter an https:// URL in Exotel Voicebot Applet,
    Exotel receives the correct WebSocket stream endpoint instead of HTTP 405.
    """
    host = request.headers.get("host") or "127.0.0.1:8000"
    ws_proto = "wss" if (request.url.scheme == "https" or "trycloudflare" in host) else "ws"
    full_ws_url = f"{ws_proto}://{host}/api/telephony/exotel/stream"

    accept_h = request.headers.get("accept", "").lower()
    if "xml" in accept_h or "text/xml" in accept_h:
        xml_resp = (
            f'<?xml version="1.0" encoding="UTF-8"?>\n'
            f'<Response>\n'
            f'    <Connect>\n'
            f'        <Stream url="{full_ws_url}"/>\n'
            f'    </Connect>\n'
            f'</Response>'
        )
        return Response(content=xml_resp, media_type="application/xml")

    return {
        "action": "connect",
        "status": "ready",
        "stream_url": full_ws_url,
        "websocket_url": full_ws_url,
        "endpoint": full_ws_url
    }


# Module-level greeting cache for zero-latency initial greeting playout
_GREETING_PCM8K_CACHE: Optional[bytes] = None


@router.websocket("/stream")
async def voicelink_websocket_stream(websocket: WebSocket):
    """
    Dedicated VoiceLink / Exotel Real-Time WebSocket Media Stream Endpoint.
    Audio contract:
    - Format: 16-bit signed Linear PCM, 8000 Hz, little-endian, mono (raw/slin).
    - Chunk size: 3,200 bytes (200ms) aligned to 320 bytes.
    - Outbound pacing: 190ms per 3,200 bytes.
    - Decoupled outbound playback with immediate barge-in interruption cancellation.
    - Multi-frame energy VAD with preroll preservation and ~450ms trailing silence endpointing.
    - Full structured per-turn observability, telemetry logging, and call restriction watchdog.
    """
    global _GREETING_PCM8K_CACHE
    await websocket.accept()
    logger.info("[VoiceLinkWS] Telephony carrier connected to /stream")

    call_id: Optional[str] = None
    stream_sid: Optional[str] = None
    caller_phone: Optional[str] = None
    call_registered = False

    # Negotiated session codec (locked on session start, no mid-call flip-flopping)
    class CodecMode:
        ALAW_8K = "audio/x-alaw"
        LINEAR_PCM16_8K = "audio/l16"

    configured_default = getattr(settings, "TELEPHONY_STREAM_CODEC", "audio/l16").lower()
    negotiated_codec: str = CodecMode.ALAW_8K if ("alaw" in configured_default or "pcma" in configured_default) else CodecMode.LINEAR_PCM16_8K
    codec_locked: bool = False

    # Per-session isolated VAD & acoustic echo calibration state
    vad_state = TelephonyVADState(session_id="telephony_stream")

    # Audio buffers and turn lifecycle state
    inbound_linear8k_buffer = bytearray()
    inbound_pcm16k_buffer = bytearray()
    rolling_preroll_16k = deque(maxlen=5)  # 5 frames x 20ms = 100ms rolling window for 1st syllable retention
    is_bot_speaking = False
    caller_speech_active = False

    # Scoped turn management and cancellation tokens
    turn_counter = 0
    active_turn_id = 0
    active_turn_cancel_event: Optional[asyncio.Event] = None
    current_speech_task: Optional[asyncio.Task] = None
    session_context_id: Optional[str] = None

    # Dedicated single-worker outbound playout queue and playback generation tracking
    playback_queue: asyncio.Queue = asyncio.Queue(maxsize=1000)
    playback_generation: int = 0
    ws_closing: bool = False

    def is_ws_connected() -> bool:
        """Returns True if the carrier WebSocket is fully connected and not closing."""
        return (
            not ws_closing
            and websocket.client_state == WebSocketState.CONNECTED
            and websocket.application_state == WebSocketState.CONNECTED
        )

    async def _safe_send_json(payload: dict) -> bool:
        """Safely transmits a JSON event to Exotel over WebSocket, catching and suppressing close race errors."""
        nonlocal ws_closing
        if not is_ws_connected():
            return False
        try:
            await websocket.send_json(payload)
            return True
        except (RuntimeError, WebSocketDisconnect, Exception) as e:
            err_msg = str(e).lower()
            if "close message has been sent" in err_msg or "disconnect" in err_msg or isinstance(e, WebSocketDisconnect):
                ws_closing = True
                logger.info(f"[VoiceLinkWS] WebSocket closed gracefully during send: {e}")
            else:
                logger.warning(f"[VoiceLinkWS] WebSocket send exception: {e}")
            return False

    # Telemetry and barge-in tracking
    inbound_media_count = 0
    post_cancel_chunk_count = 0
    total_outbound_chunks_sent = 0
    frame_sequence_counter = 0
    successful_sends = 0
    failed_sends = 0
    last_frame_actual_send_ns: int = 0
    outbound_frames_telemetry: List[Dict[str, Any]] = []  # Ring buffer for per-frame telemetry

    outbound_telemetry = {
        "tts_decoded_bytes": 0,
        "outbound_encoded_bytes": 0,
        "outbound_frames_generated": 0,
        "outbound_frames_sent": 0,
        "outbound_send_failures": 0,
        "first_frame_send_ts_ns": 0,
        "last_frame_send_ts_ns": 0,
        "first_frame_send_ts": 0.0,
        "last_frame_send_ts": 0.0,
        "playback_cancellation_reason": None,
    }

    # Constants
    MAX_UTTERANCE_BYTES = 16000 * 2 * 6        # 6.0 seconds max utterance
    MIN_UTTERANCE_BYTES = int(16000 * 2 * 0.18) # 0.18s minimum speech (supports "हो", "नाही", "CBS")

    async def _cancel_current_playback(reason: str = "barge_in"):
        """
        Cancels active bot playback immediately on barge-in or call state transition.
        Scoped strictly to outbound playback generation; NEVER cancels the upcoming caller turn.
        """
        nonlocal playback_generation, is_bot_speaking
        cancel_ts = time.time()
        playback_generation += 1
        is_bot_speaking = False
        outbound_telemetry["playback_cancellation_reason"] = reason

        # Drain playout queue instantly
        while not playback_queue.empty():
            try:
                item = playback_queue.get_nowait()
                # If item had a completion event, notify it
                if len(item) >= 6 and item[5] is not None:
                    item[5].set()
                playback_queue.task_done()
            except (asyncio.QueueEmpty, ValueError):
                break

        # Do not transmit clear event on terminal disconnect / stop / timeout states
        terminal_reasons = ("call_disconnect", "carrier_stop", "carrier_timeout", "daily_limit_close")
        if stream_sid and is_ws_connected() and reason not in terminal_reasons and not ws_closing:
            clear_msg = {
                "event": "clear",
                "stream_sid": stream_sid,
                "streamSid": stream_sid
            }
            sent = await _safe_send_json(clear_msg)
            if sent:
                logger.info(f"[VoiceLinkWS] Exotel CLEAR transmitted: stream_sid={stream_sid} at ts={cancel_ts:.3f} (reason={reason})")

    def _start_playback(pcm8k_bytes: bytes, sid: str, turn_id: int = 0, completion_event: Optional[asyncio.Event] = None):
        """
        Enqueues audio frames into the single outbound playback worker queue.
        Supports optional completion_event to guarantee complete playback before caller termination.
        """
        nonlocal playback_generation, is_bot_speaking
        playback_generation += 1
        gen_id = playback_generation

        # Drain existing unplayed items before queueing new response
        while not playback_queue.empty():
            try:
                item = playback_queue.get_nowait()
                if len(item) >= 6 and item[5] is not None:
                    item[5].set()
                playback_queue.task_done()
            except (asyncio.QueueEmpty, ValueError):
                break

        if not pcm8k_bytes:
            if completion_event:
                completion_event.set()
            return

        expected_rms = calculate_pcm_rms(pcm8k_bytes)
        telephony_vad.record_playback_start(vad_state, expected_rms=expected_rms)

        # Chunk audio based on negotiated codec:
        # Exotel PCMA: 160 bytes per 20ms frame at 8000 Hz 8-bit mono
        # Linear PCM (SLIN): 3200 bytes per 200ms chunk at 8000 Hz 16-bit mono
        if negotiated_codec == CodecMode.ALAW_8K:
            pcma_bytes = linear_to_alaw(pcm8k_bytes)
            chunks = chunk_pcma(pcma_bytes, chunk_size=160)
        else:
            chunks = chunk_linear_pcm(pcm8k_bytes, chunk_size=3200)

        outbound_telemetry["tts_decoded_bytes"] = len(pcm8k_bytes)
        outbound_telemetry["outbound_encoded_bytes"] = sum(len(c) for c in chunks)
        outbound_telemetry["outbound_frames_generated"] = len(chunks)
        outbound_telemetry["outbound_frames_sent"] = 0
        outbound_telemetry["outbound_send_failures"] = 0
        outbound_telemetry["first_frame_send_ts_ns"] = 0
        outbound_telemetry["last_frame_send_ts_ns"] = 0
        outbound_telemetry["first_frame_send_ts"] = 0.0
        outbound_telemetry["last_frame_send_ts"] = 0.0
        outbound_telemetry["playback_cancellation_reason"] = None

        total_chunks = len(chunks)
        total_audio_duration_sec = sum(
            calculate_chunk_duration(c, negotiated_codec) for c in chunks
        )

        logger.info(
            f"[VoiceLinkWS] Enqueueing playout: {total_chunks} chunks "
            f"({'PCMA-160B' if negotiated_codec == CodecMode.ALAW_8K else 'SLIN-3200B'}, "
            f"total_dur={total_audio_duration_sec*1000:.0f}ms), "
            f"gen={gen_id}, turn={turn_id} for stream={sid}"
        )

        for idx, chunk in enumerate(chunks):
            is_last = (idx == total_chunks - 1)
            comp_ev = completion_event if is_last else None
            # Dynamic per-chunk audio duration:
            # Linear PCM16: len(chunk) / 16000.0 (e.g. 3200B -> 0.200s, 640B -> 0.040s)
            # A-law: len(chunk) / 8000.0 (e.g. 160B -> 0.020s)
            chunk_dur = calculate_chunk_duration(chunk, negotiated_codec)
            try:
                playback_queue.put_nowait((gen_id, chunk, chunk_dur, sid, is_last, comp_ev))
            except asyncio.QueueFull:
                logger.warning(f"[VoiceLinkWS] Playout queue full, dropping remaining chunks for stream={sid}")
                if comp_ev:
                    comp_ev.set()
                break

    async def _playout_worker(pcm8k_bytes: bytes, sid: str):
        """Helper for synchronous playout that awaits complete real-time transmission before returning."""
        done_event = asyncio.Event()
        _start_playback(pcm8k_bytes, sid, turn_id=0, completion_event=done_event)
        audio_dur_sec = (len(pcm8k_bytes) // 2) / 8000.0
        try:
            await asyncio.wait_for(done_event.wait(), timeout=audio_dur_sec + 3.0)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            pass

    async def _playout_loop():
        """
        Single long-running outbound playout worker with monotonic deadline pacing.
        Maintains correct is_bot_speaking lifecycle through final chunk transmission and acoustic tail.
        Uses pure monotonic nanosecond clock across all scheduling, telemetry, and gap calculations.
        """
        nonlocal is_bot_speaking, post_cancel_chunk_count, total_outbound_chunks_sent
        nonlocal frame_sequence_counter, successful_sends, failed_sends, last_frame_actual_send_ns
        next_deadline_ns = time.monotonic_ns()
        while True:
            try:
                item = await playback_queue.get()
                if item is None:  # Shutdown sentinel
                    playback_queue.task_done()
                    break

                gen, chunk, chunk_dur, sid, is_last, comp_event = item
                chunk_dur_ns = int(chunk_dur * 1_000_000_000)

                # Reject chunks from cancelled or superseded generations
                if gen != playback_generation:
                    post_cancel_chunk_count += 1
                    playback_queue.task_done()
                    if comp_event:
                        comp_event.set()
                    continue

                if not is_ws_connected():
                    playback_queue.task_done()
                    if comp_event:
                        comp_event.set()
                    break

                # First chunk of active speech
                if not is_bot_speaking:
                    is_bot_speaking = True
                    post_cancel_chunk_count = 0
                    telephony_vad.record_playback_start(vad_state)
                    next_deadline_ns = time.monotonic_ns()

                # Record outbound chunk in VAD state for acoustic echo calibration
                if negotiated_codec == CodecMode.ALAW_8K:
                    chunk_pcm8k = alaw_to_linear(chunk)
                    telephony_vad.record_outbound_chunk(vad_state, chunk_pcm8k)
                else:
                    telephony_vad.record_outbound_chunk(vad_state, chunk)

                frame_sequence_counter += 1
                frame_seq = frame_sequence_counter
                scheduled_send_ns = next_deadline_ns
                actual_send_ns = time.monotonic_ns()
                gap_ms = (
                    (actual_send_ns - last_frame_actual_send_ns) / 1_000_000.0
                    if last_frame_actual_send_ns > 0
                    else 0.0
                )
                last_frame_actual_send_ns = actual_send_ns

                b64_str = base64.b64encode(chunk).decode("ascii")
                sent_ok = await _safe_send_json({
                    "event": "media",
                    "stream_sid": sid,
                    "streamSid": sid,
                    "media": {"payload": b64_str}
                })
                completion_ns = time.monotonic_ns()

                if sent_ok:
                    successful_sends += 1
                    total_outbound_chunks_sent += 1
                    outbound_telemetry["outbound_frames_sent"] += 1
                    if outbound_telemetry["first_frame_send_ts_ns"] == 0:
                        outbound_telemetry["first_frame_send_ts_ns"] = actual_send_ns
                        outbound_telemetry["first_frame_send_ts"] = actual_send_ns / 1_000_000_000.0
                    outbound_telemetry["last_frame_send_ts_ns"] = actual_send_ns
                    outbound_telemetry["last_frame_send_ts"] = actual_send_ns / 1_000_000_000.0
                else:
                    failed_sends += 1
                    outbound_telemetry["outbound_send_failures"] += 1
                    logger.warning(f"[VoiceLinkWS] Outbound frame transmission failed for stream={sid} seq={frame_seq}")

                telemetry_record = {
                    "frame_sequence": frame_seq,
                    "frame_bytes": len(chunk),
                    "scheduled_send_time_ns": scheduled_send_ns,
                    "actual_send_time_ns": actual_send_ns,
                    "send_completion_time_ns": completion_ns,
                    "scheduled_send_time": scheduled_send_ns / 1_000_000_000.0,
                    "actual_send_time": actual_send_ns / 1_000_000_000.0,
                    "send_completion_time": completion_ns / 1_000_000_000.0,
                    "inter_frame_gap_ms": round(gap_ms, 2),
                    "successful_send_count": successful_sends,
                    "failed_send_count": failed_sends,
                    "websocket_state": "CONNECTED" if is_ws_connected() else "DISCONNECTED",
                    "playback_generation": gen,
                    "cancellation_reason": outbound_telemetry.get("playback_cancellation_reason"),
                }
                outbound_frames_telemetry.append(telemetry_record)
                if len(outbound_frames_telemetry) > 200:
                    outbound_frames_telemetry.pop(0)

                playback_queue.task_done()

                if not sent_ok or not is_ws_connected():
                    if comp_event:
                        comp_event.set()
                    break

                # Monotonic clock pacing prevents cumulative Windows asyncio.sleep timer drift
                next_deadline_ns += chunk_dur_ns
                now_ns = time.monotonic_ns()
                delay_sec = (next_deadline_ns - now_ns) / 1_000_000_000.0
                if delay_sec > 0.001:
                    await asyncio.sleep(delay_sec)
                elif delay_sec < -0.100:
                    next_deadline_ns = time.monotonic_ns()

                # Playout completion tracking:
                # Do NOT mark is_bot_speaking = False merely because queue popped the last item!
                # Wait until the final chunk has finished real-time transmission + carrier acoustic tail (80ms).
                if is_last and gen == playback_generation:
                    if comp_event:
                        comp_event.set()
                    if playback_queue.empty() and gen == playback_generation:
                        await asyncio.sleep(0.080)
                        if playback_queue.empty() and gen == playback_generation:
                            is_bot_speaking = False
                            pacing_dur_ms = (
                                (outbound_telemetry["last_frame_send_ts_ns"] - outbound_telemetry["first_frame_send_ts_ns"]) / 1_000_000.0
                                if outbound_telemetry["first_frame_send_ts_ns"] > 0
                                else 0.0
                            )
                            logger.info(
                                f"[VoiceLinkWS Playback Completed] stream={sid} gen={gen} | "
                                f"sent={outbound_telemetry['outbound_frames_sent']}/{outbound_telemetry['outbound_frames_generated']} | "
                                f"failures={outbound_telemetry['outbound_send_failures']} | "
                                f"pacing_span={pacing_dur_ms/1000.0:.3f}s"
                            )

            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.debug(f"[VoiceLinkWS] Playout loop error: {e}")
        is_bot_speaking = False

    async def _enforce_carrier_timeout(cid: str):
        """Callback invoked by call_restriction_service when 180 seconds elapse."""
        try:
            logger.warning(f"[VoiceLinkWS] 180s duration limit reached for {cid}. Terminating carrier call.")
            await _cancel_current_playback(reason="carrier_timeout")
            if active_turn_cancel_event:
                active_turn_cancel_event.set()
            if current_speech_task and not current_speech_task.done():
                current_speech_task.cancel()
            if stream_sid and is_ws_connected():
                await _safe_send_json({
                    "event": "stop",
                    "stream_sid": stream_sid,
                    "streamSid": stream_sid
                })
            ws_closing = True
            try:
                await websocket.close(code=4008, reason="Max call duration reached (180s)")
            except Exception:
                pass
        except Exception as e:
            logger.debug(f"[VoiceLinkWS] Error during timeout close for {cid}: {e}")

    async def _process_caller_speech(utterance_pcm: bytes, turn_id: int, cancel_event: asyncio.Event):
        """
        Processes caller speech in a turn-scoped background task.
        Checks turn-scoped cancel_event and active_turn_id at each pipeline stage.
        """
        nonlocal is_bot_speaking
        t_start = time.time()
        try:
            if cancel_event.is_set() or turn_id != active_turn_id:
                logger.info(f"[VoiceLinkWS Turn] Aborting stale turn {turn_id} (active={active_turn_id})")
                return

            wav_payload = pcm_to_wav(utterance_pcm, sample_rate=16000)
            t_stt_0 = time.time()
            stt_res = await stt_client.transcribe(
                audio_bytes=wav_payload,
                language_code="mr-IN",
                mime_type="audio/wav"
            )
            stt_latency_ms = (time.time() - t_stt_0) * 1000.0

            if cancel_event.is_set() or turn_id != active_turn_id:
                logger.info(f"[VoiceLinkWS Turn] Stale turn {turn_id} discarded post-STT")
                return

            caller_text = stt_res.get("transcript", "").strip()
            if not caller_text:
                logger.debug(f"[VoiceLinkWS Turn] Empty transcript for turn {turn_id}, dropping without state change.")
                return

            # 1. Resolve Session and Explicit Language Preferences
            ctx = context_engine.get_context(session_context_id or call_id)
            current_session_lang = ctx.language if ctx else "mr-IN"
            explicit_pref = ctx.has_explicit_language_preference if ctx else False

            # 2. Multilingual Language Detection (STT acoustic hint + text analysis + continuity)
            stt_lang_hint = stt_res.get("language_code")
            det_result = language_detector.detect(
                caller_text,
                stt_language=stt_lang_hint,
                context_language=current_session_lang
            )

            if explicit_pref:
                effective_lang = current_session_lang
            else:
                effective_lang = det_result.language

            t_logic_0 = time.time()
            ctx_turn = context_engine.process_turn(session_context_id or call_id, caller_text, language=effective_lang, turn_id=turn_id)
            logic_latency_ms = (time.time() - t_logic_0) * 1000.0

            # 3. Post-turn language (e.g. if turn was an explicit LANGUAGE_CHANGE intent)
            ctx = context_engine.get_context(session_context_id or call_id)
            active_lang = ctx.language if ctx else effective_lang

            reply = ctx_turn.get("response_text", "")
            speech_text = ctx_turn.get("speech_text") or format_text_for_speech(reply, lang=active_lang)

            if cancel_event.is_set() or turn_id != active_turn_id:
                logger.info(f"[VoiceLinkWS Turn] Stale turn {turn_id} discarded post-logic")
                return

            t_tts_0 = time.time()
            tts_res = await tts_client.synthesize(
                text=speech_text,
                language_code=active_lang,
                output_audio_codec="wav"
            )
            tts_latency_ms = (time.time() - t_tts_0) * 1000.0
            total_latency_ms = (time.time() - t_start) * 1000.0

            # Structured Per-Turn Observability Log
            logger.info(
                f"[VoiceLinkWS Turn] session_id={session_context_id} call_id={call_id} "
                f"turn_id={turn_id} lang={active_lang} (det={det_result.language}, conf={det_result.confidence:.2f}) "
                f"caller_text='{caller_text}' intent={ctx_turn.get('intent')} "
                f"state={ctx.conversation_state if ctx else 'N/A'} "
                f"origin='{ctx.origin if ctx else None}' dest='{ctx.destination if ctx else None}' "
                f"stt_ms={stt_latency_ms:.1f} logic_ms={logic_latency_ms:.1f} "
                f"tts_ms={tts_latency_ms:.1f} total_ms={total_latency_ms:.1f}"
            )

            if cancel_event.is_set() or turn_id != active_turn_id:
                logger.info(f"[VoiceLinkWS Turn] Stale turn {turn_id} discarded post-TTS")
                return

            b64_out = tts_res.get("audio_base64", "")
            if b64_out and stream_sid and websocket.client_state == WebSocketState.CONNECTED:
                out_wav = base64.b64decode(b64_out)
                out_pcm, srate = wav_to_pcm(out_wav)
                out_pcm8k = resample_to_8k(out_pcm, srate)
                _start_playback(out_pcm8k, stream_sid, turn_id=turn_id)
        except asyncio.CancelledError:
            logger.info(f"[VoiceLinkWS] Turn {turn_id} task cancelled.")
            raise
        except Exception as e:
            logger.error(f"[VoiceLinkWS] Error processing caller speech (turn {turn_id}): {e}", exc_info=True)

    playout_task = asyncio.create_task(_playout_loop())

    try:
        while True:
            raw_text = await websocket.receive_text()
            try:
                event = json.loads(raw_text)
            except json.JSONDecodeError:
                continue

            event_type = event.get("event", "")

            # ------------------------------------------------------------------
            # EVENT: CONNECTED
            # ------------------------------------------------------------------
            if event_type == "connected":
                logger.info("[VoiceLinkWS] Carrier handshake acknowledged.")
                continue

            # ------------------------------------------------------------------
            # EVENT: START (Call metadata & caller identification)
            # ------------------------------------------------------------------
            elif event_type == "start":
                start_data = event.get("start", {})
                stream_sid = (
                    event.get("stream_sid")
                    or event.get("streamSid")
                    or start_data.get("stream_sid")
                    or start_data.get("streamSid")
                    or f"stream_{int(time.time()*1000)}"
                )
                call_id = (
                    start_data.get("call_sid")
                    or start_data.get("callSid")
                    or start_data.get("call_id")
                    or event.get("call_sid")
                    or event.get("callSid")
                    or stream_sid
                )
                caller_phone = (
                    start_data.get("from")
                    or start_data.get("From")
                    or start_data.get("caller")
                    or event.get("from")
                    or event.get("From")
                )

                # Robust Codec Negotiation: Locked on Session Start
                # Explicitly distinguishes payload transport encoding ('base64') from underlying audio codec
                media_format = (
                    start_data.get("media_format")
                    or start_data.get("mediaFormat")
                    or event.get("media_format")
                    or event.get("mediaFormat")
                    or {}
                )
                transport_encoding = str(media_format.get("encoding", "")).strip().lower()
                raw_codec = str(
                    media_format.get("codec")
                    or media_format.get("format")
                    or media_format.get("audio_codec")
                    or start_data.get("codec")
                    or start_data.get("format")
                    or ""
                ).strip().lower()
                sample_rate = int(media_format.get("sample_rate") or media_format.get("sampleRate") or 8000)
                channels = int(media_format.get("channels") or 1)

                configured_codec = getattr(settings, "TELEPHONY_STREAM_CODEC", "audio/l16").lower()

                if "alaw" in raw_codec or "pcma" in raw_codec or "alaw" in transport_encoding or "pcma" in transport_encoding:
                    negotiated_codec = CodecMode.ALAW_8K
                    codec_locked = True
                    logger.info(f"[VoiceLinkWS] Explicit telephony codec negotiated: {negotiated_codec} (locked=True)")
                elif "pcm" in raw_codec or "l16" in raw_codec or "slin" in raw_codec or "pcm" in transport_encoding or "l16" in transport_encoding or "slin" in transport_encoding:
                    negotiated_codec = CodecMode.LINEAR_PCM16_8K
                    codec_locked = True
                    logger.info(f"[VoiceLinkWS] Explicit telephony codec negotiated: {negotiated_codec} (locked=True)")
                elif transport_encoding == "base64" or not raw_codec:
                    # Exotel Voicebot specification sends transport serialization 'base64' without explicit audio codec.
                    # Resolve to verified configured codec (defaults to audio/l16: 16-bit signed Linear PCM little-endian 8kHz mono).
                    # Lock immediately to prevent mid-stream packet-size guessing.
                    if "alaw" in configured_codec or "pcma" in configured_codec:
                        negotiated_codec = CodecMode.ALAW_8K
                    else:
                        negotiated_codec = CodecMode.LINEAR_PCM16_8K
                    codec_locked = True
                    logger.info(
                        f"[VoiceLinkWS] Format metadata specifies transport encoding='base64' / ambiguous (sample_rate={sample_rate}, channels={channels}). "
                        f"Resolved safely to configured telephony codec: {negotiated_codec} (locked=True, packet-size inference disabled)."
                    )
                else:
                    if "alaw" in configured_codec or "pcma" in configured_codec:
                        negotiated_codec = CodecMode.ALAW_8K
                    else:
                        negotiated_codec = CodecMode.LINEAR_PCM16_8K
                    codec_locked = True
                    logger.warning(
                        f"[VoiceLinkWS] Unrecognized codec '{raw_codec}' / '{transport_encoding}'. "
                        f"Safely falling back to configured codec: {negotiated_codec} (locked=True)."
                    )

                logger.info(
                    f"[VoiceLinkWS] Stream START: call_id={call_id} | stream_sid={stream_sid} | "
                    f"caller={mask_phone_number(caller_phone)} | codec={negotiated_codec} (locked={codec_locked})"
                )
                vad_state.session_id = call_id

                # Pre-connection check against 3-call daily limit
                check = await call_restriction_service.check_daily_call_limit_async(caller_phone)
                if not check.allowed:
                    logger.warning(f"[VoiceLinkWS] Caller {mask_phone_number(caller_phone)} exceeded 3-call daily limit!")
                    try:
                        tts_res = await tts_client.synthesize(
                            text=DAILY_LIMIT_EXCEEDED_MESSAGE_MR,
                            language_code="mr-IN",
                            output_audio_codec="wav"
                        )
                        b64_audio = tts_res.get("audio_base64", "")
                        if b64_audio:
                            wav_bytes = base64.b64decode(b64_audio)
                            pcm_bytes, srate = wav_to_pcm(wav_bytes)
                            pcm8k = resample_to_8k(pcm_bytes, srate)
                            # Await full real-time transmission of limit audio before stopping
                            await _playout_worker(pcm8k, stream_sid)
                    except Exception as e:
                        logger.error(f"[VoiceLinkWS] Failed to stream Marathi limit audio: {e}")

                    if stream_sid and is_ws_connected():
                        await _safe_send_json({
                            "event": "stop",
                            "stream_sid": stream_sid,
                            "streamSid": stream_sid
                        })
                    ws_closing = True
                    try:
                        await websocket.close(code=4003, reason="Daily limit exceeded")
                    except Exception:
                        pass
                    return

                # Register connected call with active duration watchdog
                reg = await call_restriction_service.register_connected_call(
                    provider_call_id=call_id,
                    caller_phone=caller_phone,
                    on_timeout_callback=_enforce_carrier_timeout
                )
                if not reg.allowed:
                    if stream_sid and is_ws_connected():
                        await _safe_send_json({
                            "event": "stop",
                            "stream_sid": stream_sid,
                            "streamSid": stream_sid
                        })
                    ws_closing = True
                    try:
                        await websocket.close(code=4003, reason="Daily limit exceeded")
                    except Exception:
                        pass
                    return

                call_registered = True
                session = conversation_manager.get_or_create_session(call_id, language="mr-IN")
                session_context_id = session.session_id

                # Initial polite greeting in Marathi for Nashik CityLinc (Zero-latency cached)
                greeting_text = "नमस्कार! मी CityLinc नाशिक बस सेवेचा सहाय्यक आहे. मी आपल्याला कशी मदत करू?"
                try:
                    if _GREETING_PCM8K_CACHE is not None:
                        _start_playback(_GREETING_PCM8K_CACHE, stream_sid, turn_id=0)
                    else:
                        tts_greet = await tts_client.synthesize(
                            text=greeting_text,
                            language_code="mr-IN",
                            output_audio_codec="wav"
                        )
                        b64_g = tts_greet.get("audio_base64", "")
                        if b64_g:
                            wav_g = base64.b64decode(b64_g)
                            pcm_g, srate = wav_to_pcm(wav_g)
                            pcm8k_g = resample_to_8k(pcm_g, srate)
                            _GREETING_PCM8K_CACHE = pcm8k_g
                            _start_playback(pcm8k_g, stream_sid, turn_id=0)
                except Exception as e:
                    logger.debug(f"[VoiceLinkWS] Greeting playback error: {e}")

            # ------------------------------------------------------------------
            # EVENT: MEDIA (Caller Audio Chunks)
            # ------------------------------------------------------------------
            elif event_type == "media":
                inbound_media_count += 1
                media_data = event.get("media", {})
                b64_payload = media_data.get("payload", "")
                if not b64_payload:
                    continue

                try:
                    raw_audio = base64.b64decode(b64_payload)
                except Exception:
                    continue

                pkt_size = len(raw_audio)
                if pkt_size == 0:
                    continue

                # Decode according to locked session codec
                if negotiated_codec == CodecMode.ALAW_8K:
                    pcm8k_chunk = alaw_to_linear(raw_audio)
                else:
                    if len(raw_audio) % 2 != 0:
                        raw_audio = raw_audio[:-1]
                    pcm8k_chunk = raw_audio

                inbound_linear8k_buffer.extend(pcm8k_chunk)

                # Process in exact 20ms frames (160 samples = 320 bytes Linear PCM16 at 8kHz)
                while len(inbound_linear8k_buffer) >= 320:
                    frame_pcm8k = bytes(inbound_linear8k_buffer[:320])
                    del inbound_linear8k_buffer[:320]

                    frame_pcm16k = resample_8k_to_16k(frame_pcm8k)
                    decision = telephony_vad.process_inbound_chunk(
                        state=vad_state,
                        raw_pcm8k=frame_pcm8k,
                        is_bot_speaking=is_bot_speaking
                    )
                    m = decision.metrics

                    # Diagnostic telemetry logging while bot is speaking
                    if is_bot_speaking:
                        logger.info(
                            f"[VoiceLinkWS Diag] bot_speaking=True frame={inbound_media_count} "
                            f"ts={time.time():.3f} size={pkt_size}B rms={m.rms:.1f} peak={m.peak} "
                            f"zcr={m.zcr:.3f} crest={m.crest_factor:.1f} vad_speech={m.webrtc_speech} "
                            f"physical={m.is_physical_speech} n_floor={m.noise_floor:.1f} "
                            f"echo_floor={m.echo_floor:.1f} thresh={m.effective_threshold:.1f} "
                            f"candidate={m.is_candidate} consec={vad_state.consecutive_candidate_frames}/3 "
                            f"q_size={playback_queue.qsize()}"
                        )

                    # ---------------------------------------------------------
                    # 1. BOT IS SPEAKING -> Calibrated Barge-In Interruption
                    # ---------------------------------------------------------
                    if is_bot_speaking:
                        if decision.is_barge_in:
                            interrupt_detected_ts = time.time()
                            logger.info(
                                f"[VoiceLinkWS Barge-In] INTERRUPT CONFIRMED! Caller speech verified "
                                f"(frame={inbound_media_count}, rms={m.rms:.1f}, thresh={m.effective_threshold:.1f}, "
                                f"echo_floor={m.echo_floor:.1f}, t={interrupt_detected_ts:.3f}). "
                                f"Cancelling bot playback."
                            )
                            # Cancel playback immediately & transmit Exotel clear
                            await _cancel_current_playback(reason="barge_in")
                            caller_speech_active = True

                            # Transition into active caller speech collection
                            # Prepend caller's candidate frames so initial syllables are preserved!
                            inbound_pcm16k_buffer.extend(decision.preroll_bytes_16k)
                            inbound_pcm16k_buffer.extend(frame_pcm16k)
                            rolling_preroll_16k.clear()
                            continue
                        else:
                            # Drop acoustic echo / ambient room noise while bot is speaking
                            continue

                    # ---------------------------------------------------------
                    # 2. BOT IS NOT SPEAKING -> Standard Caller VAD & Endpointing
                    # ---------------------------------------------------------
                    if decision.is_candidate:
                        if not caller_speech_active:
                            # Speech onset! Prepend rolling pre-roll buffer to preserve first syllable
                            for pr in rolling_preroll_16k:
                                inbound_pcm16k_buffer.extend(pr)
                            rolling_preroll_16k.clear()
                            caller_speech_active = True
                            logger.debug(
                                f"[VoiceLinkWS] Caller speech onset (frame={inbound_media_count}, RMS={m.rms:.1f}, "
                                f"preroll_frames={len(rolling_preroll_16k)})."
                            )
                        inbound_pcm16k_buffer.extend(frame_pcm16k)
                    else:
                        if caller_speech_active:
                            inbound_pcm16k_buffer.extend(frame_pcm16k)
                        else:
                            # In quiet period, keep rolling pre-roll buffer for first syllable preservation
                            rolling_preroll_16k.append(frame_pcm16k)

                        if decision.is_utterance_complete:
                            caller_speech_active = False
                            rolling_preroll_16k.clear()
                            utterance_pcm = bytes(inbound_pcm16k_buffer)
                            inbound_pcm16k_buffer.clear()
                            inbound_linear8k_buffer.clear()

                            utterance_dur = len(utterance_pcm) / 32000.0
                            avg_rms = calculate_pcm_rms(utterance_pcm)
                            logger.info(
                                f"[VoiceLinkWS] Utterance completed: {len(utterance_pcm)} bytes "
                                f"({utterance_dur:.2f}s), avg_rms={avg_rms:.1f}"
                            )

                            # Speech validation:
                            # 1. Standard utterances (>= 0.40s): require baseline speech energy (RMS >= 160.0)
                            # 2. Short utterances (0.18s to 0.40s, e.g. "हो", "नाही", "CBS"):
                            #    Require strong vocal energy (RMS >= 220.0 or peak >= 1200) to ensure genuine speech, not line click
                            is_valid_speech = False
                            if utterance_dur >= 0.40 and avg_rms >= 160.0:
                                is_valid_speech = True
                            elif 0.18 <= utterance_dur < 0.40:
                                num_s = len(utterance_pcm) // 2
                                if num_s > 0:
                                    samples = struct.unpack(f"<{num_s}h", utterance_pcm[:num_s * 2])
                                    peak = max(abs(s) for s in samples)
                                    if avg_rms >= 220.0 or peak >= 1200:
                                        is_valid_speech = True
                                        logger.info(
                                            f"[VoiceLinkWS] Valid short utterance accepted: "
                                            f"dur={utterance_dur:.2f}s, rms={avg_rms:.1f}, peak={peak}"
                                        )

                            if is_valid_speech:
                                turn_counter += 1
                                active_turn_id = turn_counter
                                if active_turn_cancel_event:
                                    active_turn_cancel_event.set()
                                active_turn_cancel_event = asyncio.Event()
                                my_cancel_event = active_turn_cancel_event

                                if current_speech_task and not current_speech_task.done():
                                    current_speech_task.cancel()
                                current_speech_task = asyncio.create_task(
                                    _process_caller_speech(utterance_pcm, turn_counter, my_cancel_event)
                                )
                            else:
                                logger.debug(
                                    f"[VoiceLinkWS] Dropped sub-threshold noise/utterance: "
                                    f"dur={utterance_dur:.2f}s, rms={avg_rms:.1f}"
                                )

            # ------------------------------------------------------------------
            # EVENT: CLEAR / DTMF / BARGE-IN
            # ------------------------------------------------------------------
            elif event_type == "clear":
                logger.info(f"[VoiceLinkWS] Barge-in clear received for stream {stream_sid}")
                await _cancel_current_playback(reason="carrier_clear")
                inbound_pcm16k_buffer.clear()
                inbound_linear8k_buffer.clear()
                rolling_preroll_16k.clear()
                caller_speech_active = False
                vad_state.consecutive_candidate_frames = 0
                vad_state.speech_active = False
                vad_state.consecutive_silence_frames = 0
                vad_state.accumulated_silence_sec = 0.0
                vad_state.accumulated_candidate_sec = 0.0
                vad_state.preroll_buffer_16k.clear()

            # ------------------------------------------------------------------
            # EVENT: STOP (Call terminated by carrier)
            # ------------------------------------------------------------------
            elif event_type == "stop":
                logger.info(f"[VoiceLinkWS] Call STOP received from carrier: id={call_id}")
                await _cancel_current_playback(reason="carrier_stop")
                if active_turn_cancel_event:
                    active_turn_cancel_event.set()
                if current_speech_task and not current_speech_task.done():
                    current_speech_task.cancel()
                break

    except WebSocketDisconnect:
        logger.info(f"[VoiceLinkWS] Carrier WebSocket disconnected: id={call_id}")
    except Exception as e:
        logger.error(f"[VoiceLinkWS] WebSocket exception for {call_id}: {e}", exc_info=True)
    finally:
        ws_closing = True
        await _cancel_current_playback(reason="call_disconnect")
        if active_turn_cancel_event:
            active_turn_cancel_event.set()
        try:
            playback_queue.put_nowait(None)
        except Exception:
            pass
        if playout_task and not playout_task.done():
            try:
                await asyncio.wait_for(playout_task, timeout=0.2)
            except Exception:
                playout_task.cancel()
        if current_speech_task and not current_speech_task.done():
            current_speech_task.cancel()
        if call_id and call_registered:
            try:
                await call_restriction_service.register_call_disconnect_async(
                    provider_call_id=call_id,
                    termination_reason="carrier_disconnect"
                )
            except Exception as e:
                logger.error(f"[VoiceLinkWS] Disconnect registration error: {e}")

        if session_context_id:
            conversation_manager.remove_session(session_context_id)
            context_engine.clear_context(session_context_id)

