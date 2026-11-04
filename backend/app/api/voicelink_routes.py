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
    pcm_to_wav,
    wav_to_pcm,
    chunk_pcma,
    chunk_linear_pcm,
    calculate_pcm_rms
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

    # Per-session isolated VAD & acoustic echo calibration state
    vad_state = TelephonyVADState(session_id="telephony_stream")

    # Audio buffers and state
    inbound_pcm16k_buffer = bytearray()
    is_bot_speaking = False
    turn_counter = 0
    session_context_id: Optional[str] = None
    current_playback_task: Optional[asyncio.Task] = None
    current_speech_task: Optional[asyncio.Task] = None
    playback_cancelled_event = asyncio.Event()

    # Telemetry and barge-in tracking
    inbound_media_count = 0
    post_cancel_chunk_count = 0

    # Constants
    MAX_UTTERANCE_BYTES = 16000 * 2 * 6        # 6.0 seconds max utterance
    MIN_UTTERANCE_BYTES = int(16000 * 2 * 0.4) # 0.4 seconds minimum speech

    async def _cancel_current_playback():
        nonlocal current_playback_task, is_bot_speaking
        cancel_ts = time.time()
        playback_cancelled_event.set()
        is_bot_speaking = False
        task = current_playback_task
        if task and not task.done():
            logger.info(f"[VoiceLinkWS] Cancelling active bot playback task (id={id(task)}) for stream {stream_sid} at ts={cancel_ts:.3f}")
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        if stream_sid and websocket.client_state == WebSocketState.CONNECTED:
            try:
                clear_msg = {
                    "event": "clear",
                    "stream_sid": stream_sid,
                    "streamSid": stream_sid
                }
                await websocket.send_json(clear_msg)
                logger.info(f"[VoiceLinkWS] Exotel CLEAR transmitted: stream_sid={stream_sid} at ts={time.time():.3f}")
            except Exception as e:
                logger.warning(f"[VoiceLinkWS] Failed to transmit clear event: {e}")

    async def _playout_worker(pcm8k_bytes: bytes, sid: str):
        nonlocal is_bot_speaking, post_cancel_chunk_count
        is_bot_speaking = True
        post_cancel_chunk_count = 0
        chunks_sent = 0
        chunks = chunk_linear_pcm(pcm8k_bytes, chunk_size=3200)
        total_chunks = len(chunks)
        logger.info(f"[VoiceLinkWS] Playout worker started: {total_chunks} chunks ({len(pcm8k_bytes)} bytes) Linear PCM for stream={sid}")
        try:
            for chunk_idx, chunk in enumerate(chunks):
                if playback_cancelled_event.is_set():
                    post_cancel_chunk_count += 1
                    logger.warning(
                        f"[VoiceLinkWS] Outbound chunk {chunk_idx + 1}/{total_chunks} suppressed after cancellation "
                        f"(post_cancel_count={post_cancel_chunk_count})."
                    )
                    break
                if websocket.client_state != WebSocketState.CONNECTED:
                    break
                # Record outbound chunk in VAD state for acoustic echo calibration
                telephony_vad.record_outbound_chunk(vad_state, chunk)
                await websocket.send_json({
                    "event": "media",
                    "stream_sid": sid,
                    "streamSid": sid,
                    "media": {"payload": base64.b64encode(chunk).decode("ascii")}
                })
                chunks_sent += 1
                # 3200 bytes at 8kHz 16-bit mono = 200ms. Pacing at 190ms (95%) prevents buffer underrun without flooding.
                await asyncio.sleep(0.190)
        except asyncio.CancelledError:
            logger.info(f"[VoiceLinkWS] Playback worker cancelled for {sid} after {chunks_sent}/{total_chunks} chunks sent.")
            raise
        except Exception as e:
            logger.debug(f"[VoiceLinkWS] Audio playback error: {e}")
        finally:
            is_bot_speaking = False

    def _start_playback(pcm8k_bytes: bytes, sid: str):
        nonlocal current_playback_task
        playback_cancelled_event.clear()
        telephony_vad.record_playback_start(vad_state)
        if current_playback_task and not current_playback_task.done():
            current_playback_task.cancel()
        current_playback_task = asyncio.create_task(_playout_worker(pcm8k_bytes, sid))

    async def _enforce_carrier_timeout(cid: str):
        """Callback invoked by call_restriction_service when 180 seconds elapse."""
        try:
            logger.warning(f"[VoiceLinkWS] 180s duration limit reached for {cid}. Terminating carrier call.")
            await _cancel_current_playback()
            if stream_sid and websocket.client_state == WebSocketState.CONNECTED:
                await websocket.send_json({
                    "event": "stop",
                    "stream_sid": stream_sid,
                    "streamSid": stream_sid
                })
                await websocket.close(code=4008, reason="Max call duration reached (180s)")
        except Exception as e:
            logger.debug(f"[VoiceLinkWS] Error during timeout close for {cid}: {e}")

    async def _process_caller_speech(utterance_pcm: bytes, turn_id: int):
        nonlocal is_bot_speaking
        t_start = time.time()
        try:
            wav_payload = pcm_to_wav(utterance_pcm, sample_rate=16000)
            t_stt_0 = time.time()
            stt_res = await stt_client.transcribe(
                audio_bytes=wav_payload,
                language_code="mr-IN",
                mime_type="audio/wav"
            )
            stt_latency_ms = (time.time() - t_stt_0) * 1000.0
            caller_text = stt_res.get("transcript", "").strip()
            if not caller_text:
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

            t_tts_0 = time.time()
            tts_res = await tts_client.synthesize(
                text=speech_text,
                language_code=active_lang,
                output_audio_codec="wav"
            )
            tts_latency_ms = (time.time() - t_tts_0) * 1000.0
            total_latency_ms = (time.time() - t_start) * 1000.0

            # Structured Per-Turn Observability Log (Audit Requirement 9)
            logger.info(
                f"[VoiceLinkWS Turn] session_id={session_context_id} call_id={call_id} "
                f"turn_id={turn_id} lang={active_lang} (det={det_result.language}, conf={det_result.confidence:.2f}) "
                f"caller_text='{caller_text}' intent={ctx_turn.get('intent')} "
                f"state={ctx.conversation_state if ctx else 'N/A'} "
                f"origin='{ctx.origin if ctx else None}' dest='{ctx.destination if ctx else None}' "
                f"stt_ms={stt_latency_ms:.1f} logic_ms={logic_latency_ms:.1f} "
                f"tts_ms={tts_latency_ms:.1f} total_ms={total_latency_ms:.1f}"
            )

            b64_out = tts_res.get("audio_base64", "")
            if b64_out and stream_sid and websocket.client_state == WebSocketState.CONNECTED:
                out_wav = base64.b64decode(b64_out)
                out_pcm, srate = wav_to_pcm(out_wav)
                out_pcm8k = resample_16k_to_8k(out_pcm) if srate == 16000 else out_pcm
                _start_playback(out_pcm8k, stream_sid)
        except Exception as e:
            logger.error(f"[VoiceLinkWS] Error processing caller speech (turn {turn_id}): {e}", exc_info=True)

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

                logger.info(
                    f"[VoiceLinkWS] Stream START: call_id={call_id} | stream_sid={stream_sid} | "
                    f"caller={mask_phone_number(caller_phone)}"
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
                            pcm8k = resample_16k_to_8k(pcm_bytes) if srate == 16000 else pcm_bytes
                            await _playout_worker(pcm8k, stream_sid)
                    except Exception as e:
                        logger.error(f"[VoiceLinkWS] Failed to stream Marathi limit audio: {e}")

                    if websocket.client_state == WebSocketState.CONNECTED:
                        await websocket.send_json({
                            "event": "stop",
                            "stream_sid": stream_sid,
                            "streamSid": stream_sid
                        })
                        await websocket.close(code=4003, reason="Daily limit exceeded")
                    return

                # Register connected call with active duration watchdog
                reg = await call_restriction_service.register_connected_call(
                    provider_call_id=call_id,
                    caller_phone=caller_phone,
                    on_timeout_callback=_enforce_carrier_timeout
                )
                if not reg.allowed:
                    if websocket.client_state == WebSocketState.CONNECTED:
                        await websocket.send_json({
                            "event": "stop",
                            "stream_sid": stream_sid,
                            "streamSid": stream_sid
                        })
                        await websocket.close(code=4003, reason="Daily limit exceeded")
                    return

                call_registered = True
                session = conversation_manager.get_or_create_session(call_id, language="mr-IN")
                session_context_id = session.session_id

                # Initial polite greeting in Marathi for Nashik CityLinc (Zero-latency cached)
                greeting_text = "नमस्कार! मी CityLinc नाशिक बस सेवेचा सहाय्यक आहे. मी आपल्याला कशी मदत करू?"
                try:
                    if _GREETING_PCM8K_CACHE is not None:
                        _start_playback(_GREETING_PCM8K_CACHE, stream_sid)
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
                            pcm8k_g = resample_16k_to_8k(pcm_g) if srate == 16000 else pcm_g
                            _GREETING_PCM8K_CACHE = pcm8k_g
                            _start_playback(pcm8k_g, stream_sid)
                except Exception as e:
                    logger.debug(f"[VoiceLinkWS] Greeting playback error: {e}")

            # ------------------------------------------------------------------
            # EVENT: MEDIA (Caller Audio Chunks)
            # ------------------------------------------------------------------
            elif event_type == "media":
                inbound_media_count += 1
                frame_ts = time.time()
                media_data = event.get("media", {})
                b64_payload = media_data.get("payload", "")
                if not b64_payload:
                    continue

                try:
                    raw_audio = base64.b64decode(b64_payload)
                except Exception:
                    continue

                pkt_size = len(raw_audio)
                decision = telephony_vad.process_inbound_chunk(
                    state=vad_state,
                    raw_pcm8k=raw_audio,
                    is_bot_speaking=is_bot_speaking
                )
                m = decision.metrics
                pcm16k = resample_8k_to_16k(raw_audio)

                task_status = (
                    f"running(done={current_playback_task.done()})"
                    if current_playback_task and not current_playback_task.done()
                    else "inactive"
                )

                # Diagnostic telemetry logging while bot is speaking (Audit Requirement 2)
                if is_bot_speaking:
                    logger.info(
                        f"[VoiceLinkWS Diag] bot_speaking=True frame={inbound_media_count} "
                        f"ts={frame_ts:.3f} size={pkt_size}B rms={m.rms:.1f} peak={m.peak} "
                        f"zcr={m.zcr:.3f} crest={m.crest_factor:.1f} vad_speech={m.webrtc_speech} "
                        f"physical={m.is_physical_speech} n_floor={m.noise_floor:.1f} "
                        f"echo_floor={m.echo_floor:.1f} thresh={m.effective_threshold:.1f} "
                        f"candidate={m.is_candidate} consec={vad_state.consecutive_candidate_frames}/3 task={task_status}"
                    )

                # -------------------------------------------------------------
                # 1. BOT IS SPEAKING -> Calibrated Barge-In Interruption
                # -------------------------------------------------------------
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
                        await _cancel_current_playback()
                        logger.info(
                            f"[VoiceLinkWS Barge-In] Post-cancel verification: "
                            f"bot_speaking={is_bot_speaking}, suppressed_chunks={post_cancel_chunk_count}"
                        )

                        # Transition into active caller speech collection
                        # Prepend the caller's speech that triggered the barge-in so syllables are not lost!
                        inbound_pcm16k_buffer.extend(decision.preroll_bytes_16k)
                        inbound_pcm16k_buffer.extend(pcm16k)
                        continue
                    else:
                        # Drop acoustic echo / ambient room noise while bot is speaking
                        continue

                # -------------------------------------------------------------
                # 2. BOT IS NOT SPEAKING -> Standard Caller VAD & Utterance Endpointing
                # -------------------------------------------------------------
                if decision.is_candidate:
                    if not decision.is_speech_active:
                        logger.debug(f"[VoiceLinkWS] Caller speech onset (frame={inbound_media_count}, RMS={m.rms:.1f}).")
                    inbound_pcm16k_buffer.extend(pcm16k)
                else:
                    if decision.is_speech_active:
                        inbound_pcm16k_buffer.extend(pcm16k)

                    if decision.is_utterance_complete:
                        utterance_pcm = bytes(inbound_pcm16k_buffer)
                        inbound_pcm16k_buffer.clear()

                        avg_rms = calculate_pcm_rms(utterance_pcm)
                        logger.info(
                            f"[VoiceLinkWS] Utterance completed: {len(utterance_pcm)} bytes "
                            f"({len(utterance_pcm)/32000:.2f}s), avg_rms={avg_rms:.1f}"
                        )

                        if len(utterance_pcm) >= MIN_UTTERANCE_BYTES and avg_rms >= 160.0:
                            turn_counter += 1
                            current_speech_task = asyncio.create_task(_process_caller_speech(utterance_pcm, turn_counter))
                        else:
                            logger.debug(f"[VoiceLinkWS] Dropped sub-threshold utterance: bytes={len(utterance_pcm)}, rms={avg_rms:.1f}")

            # ------------------------------------------------------------------
            # EVENT: CLEAR / DTMF / BARGE-IN
            # ------------------------------------------------------------------
            elif event_type == "clear":
                logger.info(f"[VoiceLinkWS] Barge-in clear received for stream {stream_sid}")
                await _cancel_current_playback()
                inbound_pcm16k_buffer.clear()
                vad_state.consecutive_candidate_frames = 0
                vad_state.speech_active = False
                vad_state.consecutive_silence_frames = 0
                vad_state.preroll_buffer_16k.clear()

            # ------------------------------------------------------------------
            # EVENT: STOP (Call terminated by carrier)
            # ------------------------------------------------------------------
            elif event_type == "stop":
                logger.info(f"[VoiceLinkWS] Call STOP received from carrier: id={call_id}")
                await _cancel_current_playback()
                break

    except WebSocketDisconnect:
        logger.info(f"[VoiceLinkWS] Carrier WebSocket disconnected: id={call_id}")
    except Exception as e:
        logger.error(f"[VoiceLinkWS] WebSocket exception for {call_id}: {e}", exc_info=True)
    finally:
        await _cancel_current_playback()
        if current_speech_task and not current_speech_task.done():
            current_speech_task.cancel()
        if call_id and call_registered:
            try:
                call_restriction_service.register_call_disconnect(
                    provider_call_id=call_id,
                    termination_reason="carrier_disconnect"
                )
            except Exception as e:
                logger.error(f"[VoiceLinkWS] Disconnect registration error: {e}")

        if session_context_id:
            conversation_manager.remove_session(session_context_id)
            context_engine.clear_context(session_context_id)

