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
    chunk_pcm16,
    calculate_pcm16_rms
)
from backend.app.services.telephony_monitor import telephony_monitor
from backend.app.integrations.sarvam.stt import stt_client
from backend.app.integrations.sarvam.tts import tts_client
from backend.app.services.conversation_context import context_engine
from backend.app.services.number_formatter import format_text_for_speech
from backend.app.orchestrator.conversation_manager import conversation_manager
from backend.app.integrations.telephony.exotel_client import exotel_client
from backend.app.database.call_storage import call_storage

logger = logging.getLogger("citylinc.voicelink")

router = APIRouter(prefix="/api/telephony/exotel", tags=["VoiceLink Telephony"])


def wav_to_telephony_chunks(
    wav_bytes: bytes,
    encoding: str = "audio/x-raw",
    sample_rate: int = 8000
) -> List[bytes]:
    """Converts WAV bytes to telephony chunks matching carrier format (Exotel audio/x-raw or A-law)."""
    try:
        pcm, srate = wav_to_pcm(wav_bytes)
        if sample_rate == 8000 and srate == 16000:
            pcm_target = resample_16k_to_8k(pcm)
        elif sample_rate == 16000 and srate == 8000:
            pcm_target = resample_8k_to_16k(pcm)
        else:
            pcm_target = pcm

        enc = encoding.lower()
        if "alaw" in enc:
            pcma = linear_to_alaw(pcm_target)
            return chunk_pcma(pcma, chunk_size=320)
        else:
            # Exotel native format: audio/x-raw (16-bit linear PCM little-endian)
            # 640 bytes = 320 samples = 40ms @ 8kHz (multiple of 320 bytes)
            return chunk_pcm16(pcm_target, chunk_size=640)
    except Exception as e:
        logger.warning(f"[VoiceLinkWS] Error converting wav to telephony chunks: {e}")
        return []


def wav_to_pcma_chunks(wav_bytes: bytes, chunk_size: int = 320) -> List[bytes]:
    """Backward compatibility alias for tests."""
    return wav_to_telephony_chunks(wav_bytes, encoding="audio/x-alaw", sample_rate=8000)


async def stream_telephony_chunks_with_jitter_buffer(
    websocket: WebSocket,
    stream_sid: str,
    chunks: List[bytes],
    burst_count: int = 4,
    pacing_interval: float = 0.040
) -> None:
    """
    Phase 5 Action 5.3: Streams audio chunks to telephony carrier with initial
    jitter buffer priming burst and cumulative clock-drift compensation.
    Sends both stream_sid and streamSid for cross-carrier compatibility.
    """
    if not chunks or not stream_sid:
        return

    import time
    start_time = time.monotonic()

    for idx, chunk in enumerate(chunks):
        try:
            await websocket.send_json({
                "event": "media",
                "stream_sid": stream_sid,
                "streamSid": stream_sid,
                "media": {"payload": base64.b64encode(chunk).decode("ascii")}
            })
        except Exception:
            break

        if idx < burst_count:
            # Prime jitter buffer immediately
            continue

        target_time = start_time + ((idx - burst_count + 1) * pacing_interval)
        now = time.monotonic()
        sleep_delta = target_time - now
        if sleep_delta > 0.001:
            await asyncio.sleep(sleep_delta)


async def stream_pcma_chunks_with_jitter_buffer(
    websocket: WebSocket,
    stream_sid: str,
    chunks: List[bytes],
    burst_count: int = 5,
    pacing_interval: float = 0.040
) -> None:
    """Backward compatibility alias for tests."""
    await stream_telephony_chunks_with_jitter_buffer(
        websocket=websocket,
        stream_sid=stream_sid,
        chunks=chunks,
        burst_count=burst_count,
        pacing_interval=pacing_interval
    )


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
    """Safely extracts Query-params, JSON or Form-encoded webhook data."""
    payload: Dict[str, Any] = dict(request.query_params)
    ct = request.headers.get("content-type", "").lower()
    if "application/json" in ct:
        try:
            body = await request.json()
            if isinstance(body, dict):
                payload.update(body)
        except Exception:
            pass
    elif "form" in ct or "x-www-form-urlencoded" in ct or "multipart" in ct:
        try:
            form = await request.form()
            payload.update(dict(form))
        except Exception:
            pass
    return payload


# ==============================================================================
# 1. INCOMING CALL WEBHOOK
# ==============================================================================

@router.api_route("/incoming", methods=["GET", "POST"])
@router.get("/stream")
async def voicelink_incoming_call(
    request: Request,
    authorization: Optional[str] = Header(None)
):
    """
    VoiceLink Webhook URL for incoming calls.
    Supports both GET and POST (for Exotel Passthru Applet).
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
        payload.get("CallFrom") or
        payload.get("From") or
        payload.get("Caller") or
        payload.get("caller_id") or
        payload.get("phone") or
        payload.get("FromNumber") or
        request.query_params.get("CallFrom") or
        request.query_params.get("From")
    )
    provider_call_id = (
        payload.get("CallSid") or
        payload.get("call_id") or
        payload.get("CallId") or
        payload.get("sid") or
        request.query_params.get("CallSid") or
        f"vl_{int(time.time()*1000)}"
    )

    # Check caller against daily limit
    if raw_caller:
        check = call_restriction_service.check_daily_call_limit(raw_caller)
    else:
        # If carrier omits caller identity in webhook, permit connection
        check = CallCheckResult(
            allowed=True,
            status="allowed",
            connected_count=0,
            remaining_calls=3,
            normalized_phone=None,
            masked_phone=None,
            message=None
        )

    # Log incoming attempt
    if check.normalized_phone:
        call_restriction_service.storage.record_incoming_attempt(
            provider_call_id=provider_call_id,
            caller_hash=hash_phone_number(check.normalized_phone),
            caller_masked=check.masked_phone or "",
            ist_date=get_ist_business_date()
        )

    accept_h = request.headers.get("accept", "").lower()
    has_telephony_params = bool(
        payload.get("CallSid") or payload.get("CallFrom") or 
        payload.get("From") or payload.get("Caller") or payload.get("CallTo")
    )
    # Default to XML for Exotel/telephony callers unless explicitly purely json requested
    is_pure_json_requested = "application/json" in accept_h and not ("xml" in accept_h or "text/xml" in accept_h or "*/*" in accept_h)
    should_return_xml = (not is_pure_json_requested) or has_telephony_params

    host = request.headers.get("x-forwarded-host") or request.headers.get("host", "localhost:8000")
    full_wss_url = f"wss://{host}/api/telephony/exotel/stream"

    if check.allowed:
        logger.info(
            f"[VoiceLink] Inbound call ALLOWED: call_id={provider_call_id} | "
            f"caller={check.masked_phone} | Remaining={check.remaining_calls}"
        )
        # 1. Exotel Voicebot / Stream Applet Dynamic URL Handshake:
        # Exotel sends a GET request to the applet URL and strictly requires JSON: {"url": "wss://..."}
        if request.url.path.endswith("/stream"):
            logger.info(f"[VoiceLink] Exotel Voicebot dynamic handshake -> returning WebSocket URL: {full_wss_url}")
            return {
                "url": full_wss_url,
                "websocket_url": full_wss_url,
                "status": "allowed",
                "call_id": provider_call_id
            }

        # 2. Twilio/TwiML or VoiceLink XML webhook
        if should_return_xml:
            xml_resp = (
                f'<?xml version="1.0" encoding="UTF-8"?>\n'
                f'<Response>\n'
                f'    <Connect>\n'
                f'        <Stream url="{full_wss_url}"/>\n'
                f'    </Connect>\n'
                f'</Response>'
            )
            return Response(content=xml_resp, media_type="application/xml")

        return {
            "action": "connect",
            "url": full_wss_url,
            "status": "allowed",
            "call_id": provider_call_id,
            "caller": check.masked_phone,
            "connected_today": check.connected_count,
            "remaining_calls": check.remaining_calls,
            "stream_path": "/api/telephony/exotel/stream",
            "stream_url": full_wss_url,
            "websocket_url": full_wss_url
        }
    else:
        logger.warning(
            f"[VoiceLink] Inbound call REJECTED: call_id={provider_call_id} | "
            f"caller={check.masked_phone} | Status={check.status}"
        )
        if should_return_xml:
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
        # Capture Exotel audio recording URL if delivered in the status callback
        rec_url = payload.get("RecordingUrl") or payload.get("recording_url") or payload.get("RecordingURL")
        if rec_url and provider_call_id:
            call_storage.update_recording_url(provider_call_id, rec_url)
            logger.info(f"[VoiceLink] Saved recording URL from status event for {provider_call_id}: {rec_url}")

        # Trigger non-blocking autonomous post-call evaluation (Self-Learning Closed Loop)
        if provider_call_id:
            from backend.app.services.call_evaluator import call_evaluator
            asyncio.create_task(call_evaluator.evaluate_call_async(provider_call_id))

        return {
            "status": "processed",
            "event": "disconnected",
            "duration_seconds": disc_res.duration_seconds,
            "recording_url": rec_url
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
# 2B. RECORDING CALLBACK & DASHBOARD REST API
# ==============================================================================

@router.post("/recording")
async def voicelink_recording_callback(request: Request):
    """
    Exotel Asynchronous Recording Callback.
    Invoked by Exotel when call audio MP3 recording has finished processing.
    """
    payload = await _extract_request_payload(request)
    provider_call_id = payload.get("CallSid") or payload.get("call_id") or payload.get("CallId")
    rec_url = payload.get("RecordingUrl") or payload.get("recording_url") or payload.get("RecordingURL")
    if provider_call_id and rec_url:
        call_storage.update_recording_url(provider_call_id, rec_url)
        logger.info(f"[VoiceLink] Recording callback stored for {provider_call_id}: {rec_url}")
        return {"status": "saved", "call_id": provider_call_id, "recording_url": rec_url}
    return {"status": "ignored", "reason": "missing_call_id_or_url"}


@router.get("/calls")
async def get_recent_calls(limit: int = 50):
    """
    Returns recent telephony calls, aggregated metrics, and audio recording links
    for the supervisor monitoring dashboard.
    """
    calls = call_storage.get_recent_calls(limit=limit)
    metrics = call_storage.get_dashboard_metrics()
    return {"status": "success", "metrics": metrics, "calls": calls}


@router.get("/calls/{call_id}")
async def get_call_detail(call_id: str):
    """
    Returns full call metadata, turn-by-turn conversational transcript,
    and audio playback recording URL for an individual call.
    """
    detail = call_storage.get_call_details(call_id)
    if not detail:
        raise HTTPException(status_code=404, detail=f"Call record '{call_id}' not found.")
    return {"status": "success", "call": detail}


@router.get("/evaluations")
async def get_recent_call_evaluations(limit: int = 50):
    """Returns recent AI-evaluated call quality reports (Self-Learning Flywheel)."""
    evals = call_storage.get_recent_evaluations(limit=limit)
    return {"status": "success", "evaluations": evals}


@router.get("/evaluations/{call_id}")
async def get_single_call_evaluation(call_id: str):
    """Returns detailed breakdown and score for a specific evaluated call."""
    rep = call_storage.get_call_evaluation(call_id)
    if not rep:
        raise HTTPException(status_code=404, detail=f"No evaluation found for call '{call_id}'.")
    return {"status": "success", "evaluation": rep}


@router.get("/corrections")
async def get_learned_corrections():
    """Returns all dynamically learned semantic corrections currently active in memory."""
    corrs = call_storage.get_all_corrections()
    return {"status": "success", "count": len(corrs), "corrections": corrs}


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

    check = call_restriction_service.check_daily_call_limit(phone)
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
# 4. WEBSOCKET AUDIO STREAMING BRIDGE (/api/telephony/exotel/stream)
# ==============================================================================

@router.websocket("/stream")
async def voicelink_websocket_stream(websocket: WebSocket):
    """
    Dedicated VoiceLink / Exotel Telephony WebSocket Media Stream Endpoint.
    Supports:
    - Exotel native Linear PCM (audio/x-raw, 16-bit signed LE, 8000Hz or 16000Hz)
    - ITU-T G.711 A-law (audio/x-alaw, PCMA)
    - Energy-based Telephony Voice Activity Detection (RMS thresholding)
    - Non-blocking asynchronous audio playback with monotonic clock pacing
    - Barge-in interruption with instant playback cancellation and Exotel 'clear' event
    - Ambient/off-domain speech noise suppression
    - 180s hard timeout enforcement
    """
    await websocket.accept()
    logger.info("[VoiceLinkWS] Telephony carrier connected to /stream")

    call_id: Optional[str] = None
    stream_sid: Optional[str] = None
    caller_phone: Optional[str] = None
    call_registered = False
    call_start_time = time.time()

    # Carrier audio format negotiation (defaults to Exotel native audio/x-raw @ 8000Hz)
    carrier_encoding = "audio/x-raw"
    carrier_sample_rate = 8000

    # Inbound audio state & noise-resilient VAD
    inbound_pcm16k_buffer = bytearray()
    speech_active = False
    silence_frames = 0
    consecutive_voice_frames = 0
    barge_in_consecutive_frames = 0
    ambient_noise_rms = 250.0  # Adaptive baseline for telephone line
    playback_started_at = 0.0  # Timestamp when current bot playback began
    utterance_start_time = 0.0  # Timestamp when speech started (for 8s cap)
    was_interrupted = False
    session_context_id: Optional[str] = None
    current_call_lang: str = "mr-IN"
    active_playback_task: Optional[asyncio.Task] = None
    turn_counter = 0

    async def _enforce_carrier_timeout(cid: str):
        """Callback invoked by call_restriction_service when 180 seconds elapse."""
        try:
            logger.warning(f"[VoiceLinkWS] 180s duration limit reached for {cid}. Terminating carrier call.")
            if stream_sid:
                await websocket.send_json({
                    "event": "stop",
                    "stream_sid": stream_sid,
                    "streamSid": stream_sid
                })
            await websocket.close(code=4008, reason="Max call duration reached (180s)")
        except Exception as e:
            logger.debug(f"[VoiceLinkWS] Error during timeout close for {cid}: {e}")

    async def _play_text_to_caller(text_to_speak: str, lang: str = "mr-IN"):
        """Synthesizes text and streams chunks to caller in negotiated telephony format."""
        nonlocal playback_started_at, was_interrupted
        playback_started_at = time.time()
        was_interrupted = False
        try:
            tts_res = await tts_client.synthesize(
                text=text_to_speak,
                language_code=lang,
                output_audio_codec="wav"
            )
            b64_a = tts_res.get("audio_base64", "")
            if b64_a and stream_sid:
                chunks = wav_to_telephony_chunks(
                    base64.b64decode(b64_a),
                    encoding=carrier_encoding,
                    sample_rate=carrier_sample_rate
                )
                await stream_telephony_chunks_with_jitter_buffer(websocket, stream_sid, chunks)
            elif stream_sid:
                from backend.app.services.audio_cache import audio_cache
                matched_k = audio_cache.match_text_to_key(text_to_speak)
                raw_wav, _ = audio_cache.get_wav_audio(matched_k)
                chunks = wav_to_telephony_chunks(
                    raw_wav,
                    encoding=carrier_encoding,
                    sample_rate=carrier_sample_rate
                )
                await stream_telephony_chunks_with_jitter_buffer(websocket, stream_sid, chunks)
        except asyncio.CancelledError:
            logger.debug("[VoiceLinkWS] Outbound playback cancelled due to barge-in.")
        except Exception as e:
            logger.error(f"[VoiceLinkWS] Error during audio playback: {e}", exc_info=True)

    async def _send_instant_thinking_chime():
        """Sends an instant 160ms acoustic thinking chime over WebSocket while STT/Context process."""
        try:
            if stream_sid:
                from backend.app.services.audio_cache import audio_cache, SYSTEM_CHIME_FALLBACK
                raw_wav, _ = audio_cache.get_wav_audio(SYSTEM_CHIME_FALLBACK)
                if raw_wav:
                    # Slice to ~180ms so it provides instant feedback without delaying the spoken reply
                    chime_slice = raw_wav[:2880]
                    chunks = wav_to_telephony_chunks(chime_slice, encoding=carrier_encoding, sample_rate=carrier_sample_rate)
                    for chunk in chunks:
                        await websocket.send_json({
                            "event": "media",
                            "stream_sid": stream_sid,
                            "streamSid": stream_sid,
                            "media": {"payload": base64.b64encode(chunk).decode("ascii")}
                        })
        except Exception as e:
            logger.debug(f"[VoiceLinkWS] Instant thinking chime error: {e}")

    async def _handle_complete_utterance(audio_pcm: bytes, default_lang: str):
        """Processes collected caller utterance through STT -> Context Engine -> TTS with dynamic multilingual detection."""
        nonlocal was_interrupted, current_call_lang, turn_counter
        try:
            wav_payload = pcm_to_wav(audio_pcm, sample_rate=16000)
            # Use "unknown" so Sarvam Saaras v4 auto-detects language (Marathi, Hindi, or English)
            stt_res = await stt_client.transcribe(
                audio_bytes=wav_payload,
                language_code="unknown",
                mime_type="audio/wav"
            )
            raw_caller_text = stt_res.get("transcript", "").strip()
            sarvam_stt_lang = stt_res.get("language_code")

            from backend.app.services.citylinc_knowledge import normalize_stt_phonetics
            caller_text = normalize_stt_phonetics(raw_caller_text).strip()

            if not caller_text:
                if was_interrupted:
                    was_interrupted = False
                    prompt_text = "मी ऐकतो आहे, बोला." if current_call_lang == "mr-IN" else ("मैं सुन रहा हूँ, बोलिए।" if current_call_lang == "hi-IN" else "I'm listening, please speak.")
                    await _play_text_to_caller(prompt_text, lang=current_call_lang)
                return

            from backend.app.services.language_detector import language_detector

            # If call language is locked, preserve locked language and NEVER flip mid-call!
            active_ctx = context_engine.get_context(session_context_id or call_id)
            if active_ctx and active_ctx.language_locked:
                detected_lang = active_ctx.language
                current_call_lang = active_ctx.language
                logger.info(f"[VoiceLinkWS] Caller said (language LOCKED to {detected_lang}): '{caller_text}'")
            else:
                # Dynamically detect caller's language combining transcript text + STT acoustic language + session history
                det_result = language_detector.detect(
                    text=caller_text,
                    stt_language=sarvam_stt_lang,
                    context_language=current_call_lang
                )
                detected_lang = det_result.language
                current_call_lang = detected_lang
                logger.info(f"[VoiceLinkWS] Caller said ({detected_lang}, conf={det_result.confidence:.2f}): '{caller_text}'")

            # Broadcast caller speech to live web dashboard
            await telephony_monitor.broadcast({
                "type": "telephony_turn",
                "role": "user",
                "call_id": call_id,
                "caller": mask_phone_number(caller_phone),
                "text": caller_text,
                "language": detected_lang
            })

            # Route through context engine
            ctx_turn = context_engine.process_turn(session_context_id or call_id, caller_text, language=detected_lang)
            if ctx_turn.get("lang") and ctx_turn.get("lang") != current_call_lang:
                current_call_lang = ctx_turn.get("lang")
                detected_lang = current_call_lang

            if ctx_turn.get("ignore_playback", False):
                logger.info(f"[VoiceLinkWS] Silently ignoring ambient chatter: '{caller_text}'")
                if was_interrupted:
                    was_interrupted = False
                    prompt_text = "मी ऐकतो आहे, बोला." if current_call_lang == "mr-IN" else ("मैं सुन रहा हूँ, बोलिए।" if current_call_lang == "hi-IN" else "I'm listening, please speak.")
                    await _play_text_to_caller(prompt_text, lang=current_call_lang)
                return

            resp_source = "gtfs_transit_engine"
            if ctx_turn.get("handled_deterministically", True):
                reply = ctx_turn.get("response_text", "")
                speech_text = ctx_turn.get("speech_text") or format_text_for_speech(reply, lang=detected_lang)
                resp_source = "gtfs_transit_engine" if "route_search" in ctx_turn.get("intent", "") else "policy_template"
            else:
                from backend.app.services.response_orchestrator import response_orchestrator
                ctx_session = context_engine.get_context(session_context_id or call_id)
                llm_messages = []
                if ctx_session and ctx_session.last_response_text:
                    llm_messages.append({"role": "assistant", "content": ctx_session.last_response_text})
                llm_messages.append({"role": "user", "content": caller_text})

                orch_res = await response_orchestrator.orchestrate(
                    user_query=caller_text,
                    session_id=session_context_id or call_id,
                    language=detected_lang,
                    conversation_history=llm_messages
                )
                reply = orch_res.text
                speech_text = orch_res.speech_text
                resp_source = orch_res.response_source

            await _play_text_to_caller(speech_text, lang=detected_lang)

            # Save turn to durable database
            turn_counter += 1
            if call_id:
                call_storage.save_turn(
                    call_id=call_id,
                    turn_index=turn_counter,
                    role="assistant",
                    user_text=caller_text,
                    bot_response=reply,
                    speech_text=speech_text,
                    language=detected_lang,
                    intent=ctx_turn.get("intent"),
                    latency_ms=round((time.time() - playback_started_at) * 1000, 1) if playback_started_at else 0.0
                )
                call_storage.update_call_metadata(
                    provider_call_id=call_id,
                    stream_sid=stream_sid,
                    detected_language=detected_lang
                )

            # Broadcast assistant reply to live web dashboard
            await telephony_monitor.broadcast({
                "type": "telephony_turn",
                "role": "assistant",
                "call_id": call_id,
                "caller": mask_phone_number(caller_phone),
                "text": reply,
                "speech_text": speech_text,
                "language": detected_lang
            })

            # Check if this turn gracefully ended / terminated the call
            if ctx_turn.get("is_terminated", False):
                logger.info(f"[VoiceLinkWS] Call terminated gracefully by context engine for call_id={call_id}. Hanging up.")
                # Allow 1.8s for the goodbye audio playback to complete over the telephony channel
                await asyncio.sleep(1.8)
                call_duration = round(time.time() - call_start_time, 1) if call_start_time else 0.0
                await telephony_monitor.broadcast({
                    "type": "telephony_call_ended",
                    "call_id": call_id,
                    "caller": mask_phone_number(caller_phone),
                    "duration_seconds": call_duration
                })
                try:
                    if stream_sid:
                        await websocket.send_json({
                            "event": "stop",
                            "stream_sid": stream_sid,
                            "streamSid": stream_sid
                        })
                    await websocket.close(code=1000)
                except Exception:
                    pass
                return

        except asyncio.CancelledError:
            logger.debug("[VoiceLinkWS] Utterance handling cancelled.")
        except Exception as e:
            logger.error(f"[VoiceLinkWS] Error handling utterance: {e}", exc_info=True)
            if stream_sid:
                from backend.app.services.audio_cache import audio_cache, SYSTEM_SERVICE_UNAVAILABLE_MR
                raw_wav, _ = audio_cache.get_wav_audio(SYSTEM_SERVICE_UNAVAILABLE_MR)
                chunks = wav_to_telephony_chunks(raw_wav, encoding=carrier_encoding, sample_rate=carrier_sample_rate)
                await stream_telephony_chunks_with_jitter_buffer(websocket, stream_sid, chunks)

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
                stream_sid = event.get("stream_sid") or start_data.get("stream_sid") or f"stream_{int(time.time()*1000)}"
                call_id = start_data.get("call_sid") or start_data.get("call_id") or stream_sid
                caller_phone = start_data.get("from") or start_data.get("From") or start_data.get("caller")

                # Detect carrier audio format from start parameters
                media_format = start_data.get("media_format") or {}
                carrier_encoding = str(media_format.get("encoding") or "audio/x-raw").lower()
                carrier_sample_rate = int(media_format.get("sample_rate") or 8000)

                logger.info(
                    f"[VoiceLinkWS] Stream START: call_id={call_id} | stream_sid={stream_sid} | "
                    f"caller={mask_phone_number(caller_phone)} | encoding={carrier_encoding} | rate={carrier_sample_rate}"
                )

                # Pre-connection check against 3-call daily limit
                check = call_restriction_service.check_daily_call_limit(caller_phone)
                if not check.allowed:
                    logger.warning(f"[VoiceLinkWS] Caller {mask_phone_number(caller_phone)} exceeded 3-call daily limit!")
                    await _play_text_to_caller(DAILY_LIMIT_EXCEEDED_MESSAGE_MR, lang="mr-IN")
                    await websocket.send_json({"event": "stop", "stream_sid": stream_sid, "streamSid": stream_sid})
                    await websocket.close(code=4003, reason="Daily limit exceeded")
                    return

                # Register connected call with active duration watchdog
                reg = await call_restriction_service.register_connected_call(
                    provider_call_id=call_id,
                    caller_phone=caller_phone,
                    on_timeout_callback=_enforce_carrier_timeout
                )
                if not reg.allowed:
                    await websocket.send_json({"event": "stop", "stream_sid": stream_sid, "streamSid": stream_sid})
                    await websocket.close(code=4003, reason="Daily limit exceeded")
                    return

                call_registered = True
                session = conversation_manager.get_or_create_session(call_id, language="mr-IN")
                session_context_id = session.session_id

                # Cross-call returning caller memory (rolling 30-min window)
                returning_ctx = None
                if caller_phone:
                    returning_ctx = context_engine.attach_returning_context(caller_phone, session_context_id)

                active_ctx = context_engine.get_or_create_context(session_context_id, language="mr-IN")
                if caller_phone:
                    active_ctx.caller_phone = caller_phone

                if returning_ctx:
                    current_call_lang = returning_ctx.language or "mr-IN"
                    greeting_text = context_engine.generate_reconnection_greeting(returning_ctx, lang=current_call_lang)
                    greeting_intent = "reconnection_greeting"
                    logger.info(
                        f"[VoiceLinkWS] Returning caller recognized ({caller_phone}): "
                        f"resuming journey context '{returning_ctx.origin}' -> '{returning_ctx.destination}'"
                    )
                else:
                    current_call_lang = "mr-IN"
                    greeting_text = "नमस्कार! CityLinc नाशिक बस सेवेत आपले स्वागत आहे. तुम्हाला मराठी, इंग्रजी किंवा हिंदी, कोणत्या भाषेत बोलायचे आहे?"
                    greeting_intent = "language_selection_greeting"

                active_playback_task = asyncio.create_task(
                    _play_text_to_caller(greeting_text, lang=current_call_lang)
                )

                # Persist initial call metadata and greeting turn to database
                call_storage.update_call_metadata(call_id, stream_sid=stream_sid, detected_language=current_call_lang)
                call_storage.save_turn(
                    call_id=call_id,
                    turn_index=0,
                    role="assistant",
                    user_text="[Call Connected]",
                    bot_response=greeting_text,
                    speech_text=greeting_text,
                    language=current_call_lang,
                    intent=greeting_intent
                )

                # Broadcast live call started and initial greeting to web dashboard
                await telephony_monitor.broadcast({
                    "type": "telephony_call_started",
                    "call_id": call_id,
                    "caller": mask_phone_number(caller_phone),
                    "time": time.strftime("%H:%M:%S")
                })
                await telephony_monitor.broadcast({
                    "type": "telephony_turn",
                    "role": "assistant",
                    "call_id": call_id,
                    "caller": mask_phone_number(caller_phone),
                    "text": greeting_text,
                    "language": "mr-IN"
                })

            # ------------------------------------------------------------------
            # EVENT: MEDIA (Caller Audio Chunks)
            # ------------------------------------------------------------------
            elif event_type == "media":
                media_data = event.get("media", {})
                b64_payload = media_data.get("payload", "")
                if not b64_payload:
                    continue

                try:
                    raw_bytes = base64.b64decode(b64_payload)
                except Exception:
                    continue

                # Decode inbound carrier audio to 16kHz 16-bit linear PCM for Sarvam STT
                if "alaw" in carrier_encoding:
                    pcm8k = alaw_to_linear(raw_bytes)
                    pcm16k = resample_8k_to_16k(pcm8k)
                else:
                    # Exotel audio/x-raw: raw_bytes is already 16-bit Linear PCM
                    if carrier_sample_rate == 8000:
                        pcm16k = resample_8k_to_16k(raw_bytes)
                    else:
                        pcm16k = raw_bytes

                # Telephony Energy VAD with Hysteresis & Adaptive Noise Floor
                rms = calculate_pcm16_rms(pcm16k)
                bot_is_speaking = active_playback_task is not None and not active_playback_task.done()

                # Slowly adapt baseline ambient noise floor when neither party is speaking loudly
                if not speech_active and not bot_is_speaking:
                    ambient_noise_rms = 0.95 * ambient_noise_rms + 0.05 * min(rms, 600.0)

                # Dynamic voice threshold: adapts to room/street noise (min 580, or 1.8x ambient)
                effective_voice_threshold = max(580.0, ambient_noise_rms * 1.8)

                # --------------------------------------------------------------
                # CASE 1: BOT IS CURRENTLY SPEAKING (Barge-in Protection)
                # --------------------------------------------------------------
                if bot_is_speaking:
                    playback_duration = time.time() - playback_started_at
                    # GRACE PERIOD: 1.2s grace period stops mobile speaker echo from interrupting bot!
                    if playback_duration > 1.2:
                        # Require high sustained human speech (RMS > 1050 or 2.5x ambient)
                        barge_in_threshold = max(1050.0, ambient_noise_rms * 2.5)
                        if rms > barge_in_threshold:
                            barge_in_consecutive_frames += 1
                            # Must sustain loud speech for at least 7 consecutive frames (~280ms)
                            if barge_in_consecutive_frames >= 7:
                                logger.info(
                                    f"[VoiceLinkWS] Genuine human barge-in confirmed: "
                                    f"RMS={rms:.1f} > {barge_in_threshold:.1f} ({barge_in_consecutive_frames} frames)."
                                )
                                active_playback_task.cancel()
                                was_interrupted = True
                                barge_in_consecutive_frames = 0
                                try:
                                    await websocket.send_json({
                                        "event": "clear",
                                        "stream_sid": stream_sid,
                                        "streamSid": stream_sid
                                    })
                                except Exception:
                                    pass
                        else:
                            barge_in_consecutive_frames = 0
                    else:
                        barge_in_consecutive_frames = 0

                # --------------------------------------------------------------
                # CASE 2: BOT IS NOT SPEAKING (Standard Caller Speech Intake)
                # --------------------------------------------------------------
                else:
                    is_voice = rms > effective_voice_threshold

                    if is_voice:
                        consecutive_voice_frames += 1
                        # Require 3 consecutive voice frames (~120ms) to confirm genuine speech onset
                        if consecutive_voice_frames >= 3:
                            if not speech_active:
                                speech_active = True
                                utterance_start_time = time.time()
                                silence_frames = 0
                            inbound_pcm16k_buffer.extend(pcm16k)
                            silence_frames = 0
                    else:
                        consecutive_voice_frames = 0
                        if speech_active:
                            inbound_pcm16k_buffer.extend(pcm16k)
                            silence_frames += 1

                            # Utterance duration cap (8.0 seconds) to prevent getting stuck in constant noise
                            time_speaking = time.time() - utterance_start_time
                            is_max_duration = time_speaking >= 8.0

                            # End of utterance: 18 frames (~720ms) of silence OR 8s max duration
                            if silence_frames >= 18 or is_max_duration:
                                speech_active = False
                                silence_frames = 0
                                consecutive_voice_frames = 0

                                # Require at least ~0.4s of audio (12,800 bytes @ 16kHz 16-bit mono)
                                # to reject transient ambient noise bursts
                                if len(inbound_pcm16k_buffer) >= 12800:
                                    utterance_pcm = bytes(inbound_pcm16k_buffer)
                                    inbound_pcm16k_buffer.clear()
                                    # Send instant acoustic thinking chime (<50ms) to kill dead silence anxiety
                                    asyncio.create_task(_send_instant_thinking_chime())
                                    active_playback_task = asyncio.create_task(
                                        _handle_complete_utterance(utterance_pcm, current_call_lang)
                                    )
                                else:
                                    inbound_pcm16k_buffer.clear()

            # ------------------------------------------------------------------
            # EVENT: CLEAR / DTMF / BARGE-IN
            # ------------------------------------------------------------------
            elif event_type == "clear":
                logger.info(f"[VoiceLinkWS] Barge-in clear received for stream {stream_sid}")
                if active_playback_task and not active_playback_task.done():
                    active_playback_task.cancel()
                inbound_pcm16k_buffer.clear()
                speech_active = False
                silence_frames = 0

            # ------------------------------------------------------------------
            # EVENT: STOP (Call terminated by carrier)
            # ------------------------------------------------------------------
            elif event_type == "stop":
                logger.info(f"[VoiceLinkWS] Call STOP received from carrier: id={call_id}")
                if active_playback_task and not active_playback_task.done():
                    active_playback_task.cancel()
                break

    except WebSocketDisconnect:
        logger.info(f"[VoiceLinkWS] Carrier WebSocket disconnected: id={call_id}")
    except Exception as e:
        logger.error(f"[VoiceLinkWS] WebSocket exception for {call_id}: {e}", exc_info=True)
    finally:
        if call_id and call_registered:
            try:
                call_restriction_service.register_call_disconnect(
                    provider_call_id=call_id,
                    termination_reason="carrier_disconnect"
                )
                await telephony_monitor.broadcast({
                    "type": "telephony_call_ended",
                    "call_id": call_id,
                    "caller": mask_phone_number(caller_phone),
                    "time": time.strftime("%H:%M:%S")
                })
                # Trigger autonomous post-call evaluation (Self-Learning Closed Loop)
                from backend.app.services.call_evaluator import call_evaluator
                asyncio.create_task(call_evaluator.evaluate_call_async(call_id))
            except Exception as e:
                logger.error(f"[VoiceLinkWS] Disconnect registration error: {e}")

        if session_context_id:
            conversation_manager.remove_session(session_context_id)
            if caller_phone:
                context_engine.save_caller_memory(caller_phone, session_context_id)
            context_engine.clear_context(session_context_id)


# ==============================================================================
# 5. WEBSOCKET DASHBOARD TELEPHONY MONITOR (/api/telephony/exotel/monitor)
# ==============================================================================

@router.websocket("/monitor")
async def voicelink_monitor_websocket(websocket: WebSocket):
    """
    Dedicated Live Dashboard Telephony Monitor WebSocket.
    Allows web dashboard clients to observe active telephone calls in real-time.
    """
    await websocket.accept()
    await telephony_monitor.register(websocket)
    try:
        while True:
            data = await websocket.receive_text()
            if data == "ping":
                await websocket.send_text("pong")
    except WebSocketDisconnect:
        pass
    except Exception as e:
        logger.debug(f"[TelephonyMonitor] Viewer disconnect: {e}")
    finally:
        telephony_monitor.unregister(websocket)


# ==============================================================================
# 6. SUPERVISOR CONTINUOUS LEARNING & HUMAN-IN-THE-LOOP (HITL) API
# ==============================================================================

@router.get("/evaluations")
async def get_call_evaluations(limit: int = 50):
    """
    Supervisor Audit: Retrieves recent autonomous post-call evaluations.
    """
    evals = call_storage.get_recent_evaluations(limit=limit)
    return {
        "status": "success",
        "count": len(evals),
        "evaluations": evals
    }


@router.get("/evaluations/{call_id}")
async def get_call_evaluation_detail(call_id: str):
    """
    Supervisor Audit: Retrieves detailed evaluation report and breakdowns for a specific call.
    """
    ev = call_storage.get_call_evaluation(call_id)
    if not ev:
        raise HTTPException(status_code=404, detail=f"No evaluation report found for call {call_id}")
    return {
        "status": "success",
        "evaluation": ev
    }


@router.get("/corrections")
async def get_learned_corrections(status: Optional[str] = None):
    """
    Supervisor Audit: Returns learned semantic corrections, optionally filtered by status
    ('pending_approval', 'approved', 'rejected').
    """
    corrections = call_storage.get_all_semantic_corrections(status=status)
    return {
        "status": "success",
        "filter_status": status or "all",
        "count": len(corrections),
        "corrections": corrections
    }


@router.get("/corrections/pending")
async def get_pending_corrections():
    """
    Human-in-the-Loop Gate:
    Returns all candidate corrections mined by AI waiting for supervisor review and 1-click approval.
    """
    pending = call_storage.get_all_semantic_corrections(status="pending_approval")
    return {
        "status": "success",
        "pending_count": len(pending),
        "pending_corrections": pending
    }


@router.post("/corrections/{correction_id}/approve")
async def approve_candidate_correction(correction_id: str):
    """
    Human-in-the-Loop Gate:
    1-Click Supervisor Approval: Activates a candidate correction for live production use
    and immediately hot-reloads it into ContextEngine memory at 0ms latency.
    """
    ok = call_storage.approve_semantic_correction(correction_id)
    if not ok:
        raise HTTPException(status_code=404, detail=f"Correction with id or utterance '{correction_id}' not found")
    
    # Hot-reload into live in-memory cache
    loaded = context_engine.reload_semantic_corrections()
    return {
        "status": "success",
        "message": f"Correction '{correction_id}' approved and hot-reloaded into live production memory.",
        "active_approved_count": loaded
    }


@router.post("/corrections/{correction_id}/reject")
async def reject_candidate_correction(correction_id: str):
    """
    Human-in-the-Loop Gate:
    1-Click Supervisor Rejection: Discards an invalid/inappropriate AI-suggested correction.
    """
    ok = call_storage.reject_semantic_correction(correction_id)
    if not ok:
        raise HTTPException(status_code=404, detail=f"Correction with id or utterance '{correction_id}' not found")
    
    return {
        "status": "success",
        "message": f"Candidate correction '{correction_id}' successfully rejected and discarded."
    }


@router.post("/corrections/reload")
async def reload_learned_corrections():
    """
    Forces ContextEngine to reload all supervisor-approved semantic corrections into memory.
    """
    count = context_engine.reload_semantic_corrections()
    return {
        "status": "success",
        "message": f"Reloaded {count} approved corrections into memory",
        "loaded_count": count
    }



