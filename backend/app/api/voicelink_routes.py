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
import os
import re
import hmac
import time
import base64
import binascii
import hashlib
import ipaddress
import json
import logging
import asyncio
import secrets
import threading
import urllib.parse
from typing import Optional, Dict, Any, List, Mapping, Tuple
from fastapi import (
    APIRouter,
    Depends,
    Header,
    HTTPException,
    Query,
    Request,
    Response,
    WebSocket,
    WebSocketDisconnect,
    status as http_status,
)

from backend.app.core.admin_auth import (
    extract_client_ip,
    mask_caller_identifier,
    mask_pii_text,
    record_admin_audit_log,
    require_roles,
)
from backend.app.core.config import settings
from backend.app.services.phone_normalizer import normalize_mobile_number, mask_phone_number, hash_phone_number
from backend.app.services.timezone_utils import get_ist_business_date
from backend.app.services.call_restriction_service import (
    CallCheckResult,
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
    decode_audio_to_pcm16,
    chunk_pcma,
    chunk_pcm16,
    calculate_pcm16_rms,
    analyze_pcm16_segment,
)
from backend.app.services.telephony_monitor import telephony_monitor
from backend.app.integrations.sarvam.stt import stt_client
from backend.app.integrations.sarvam.tts import tts_client
from backend.app.services.conversation_context import SessionLockAcquisitionError, context_engine
from backend.app.services.number_formatter import format_text_for_speech
from backend.app.services.voice_complaints import apply_voice_complaint_result, maybe_create_voice_complaint
from backend.app.services.voice_bookings import apply_voice_booking_result, maybe_commit_voice_booking
from backend.app.services.acoustic_tuner import calculate_adaptive_silence_threshold
from backend.app.orchestrator.conversation_manager import conversation_manager
from backend.app.services.session_store import (
    RedisSessionStore,
    SessionConflictError,
    SessionStoreUnavailableError,
    session_store,
)
from backend.app.integrations.telephony.exotel_client import exotel_client
from backend.app.database.call_storage import call_storage
from backend.app.core.logging import set_correlation_id, clear_correlation_id

logger = logging.getLogger("citylinc.voicelink")

_BARGE_IN_GRACE_SECONDS = 1.2
_POST_PLAYBACK_ECHO_COOLDOWN_SECONDS = 0.65

router = APIRouter(prefix="/api/telephony/exotel", tags=["VoiceLink Telephony"])


def wav_to_telephony_chunks(
    wav_bytes: bytes,
    encoding: str = "audio/x-raw",
    sample_rate: int = 8000
) -> List[bytes]:
    """Converts WAV or MP3 audio bytes to telephony chunks matching carrier format (Exotel audio/x-raw or A-law)."""
    try:
        pcm, srate = decode_audio_to_pcm16(wav_bytes, target_rate=16000)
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


_WS_TICKET_SIG_RE = re.compile(r"^[0-9a-f]{12}\.[0-9a-f]{32}$")
_WS_TICKET_NONCE_LOCK = threading.Lock()
_WS_TICKET_NONCES: Dict[str, float] = {}
_EXOTEL_MAX_QUERY_PARAMS = 3
_EXOTEL_MAX_URL_LENGTH = 256


def _is_auth_required() -> bool:
    """Returns True when telephony authentication must fail closed."""
    env_norm = (settings.ENVIRONMENT or "").strip().lower()
    return env_norm in ("production", "staging") or bool(getattr(settings, "WEBHOOK_AUTH_REQUIRED", False))


def _has_any_exotel_auth_configured() -> bool:
    """Returns True if at least one Exotel/VoiceLink authentication factor is configured."""
    basic_user = (getattr(settings, "EXOTEL_VOICEBOT_BASIC_USER", "") or "").strip()
    basic_pass = (getattr(settings, "EXOTEL_VOICEBOT_BASIC_PASS", "") or "").strip()
    basic_configured = bool(basic_user and (basic_pass or settings.effective_voicelink_auth_token))
    return bool(
        settings.effective_voicelink_auth_token
        or basic_configured
        or getattr(settings, "EXOTEL_ALLOWED_IPS", None)
        or (getattr(settings, "EXOTEL_WSS_TICKET_SECRET", "") or "").strip()
    )


def _is_exotel_ip_allowed(conn: Any) -> bool:
    """
    Validates source IP through trusted-proxy-aware extract_client_ip().
    Spoofed X-Forwarded-For values from untrusted peers are ignored by extract_client_ip().
    """
    allowed_entries = getattr(settings, "EXOTEL_ALLOWED_IPS", None) or []
    if not allowed_entries:
        return False
    client_ip_str = extract_client_ip(conn)
    if not client_ip_str:
        return False
    try:
        client_ip = ipaddress.ip_address(client_ip_str)
    except ValueError:
        return False
    for raw_entry in allowed_entries:
        entry = (raw_entry or "").strip()
        if not entry or entry in ("*", "0.0.0.0/0", "::/0"):
            continue
        try:
            net = ipaddress.ip_network(entry, strict=False)
            if net.prefixlen == 0:
                continue
            if client_ip in net:
                return True
        except ValueError:
            continue
    return False


def _verify_basic_auth_header(auth_header: Optional[str]) -> bool:
    """
    Verifies HTTP Basic Authentication (`Authorization: Basic <base64(user:pass)>`)
    using constant-time comparison without logging headers or credentials.
    """
    expected_user = (getattr(settings, "EXOTEL_VOICEBOT_BASIC_USER", "") or "").strip()
    expected_pass = (
        getattr(settings, "EXOTEL_VOICEBOT_BASIC_PASS", "") or settings.effective_voicelink_auth_token
    ).strip()
    if not expected_user or not expected_pass or not auth_header:
        return False

    parts = auth_header.strip().split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "basic":
        return False
    b64_token = parts[1].strip()
    if not b64_token:
        return False

    try:
        decoded_bytes = base64.b64decode(b64_token.encode("ascii"), validate=True)
        decoded = decoded_bytes.decode("utf-8")
    except (binascii.Error, UnicodeDecodeError, ValueError):
        return False

    user, sep, passwd = decoded.partition(":")
    if sep != ":":
        return False
    return hmac.compare_digest(user, expected_user) and hmac.compare_digest(passwd, expected_pass)


def _verify_bearer_or_custom_token(
    headers: Mapping[str, str],
    auth_header: Optional[str] = None,
) -> bool:
    """Verifies VoiceLink Bearer/Token or custom header tokens in constant time."""
    token_configured = settings.effective_voicelink_auth_token
    if not token_configured:
        return False

    raw_auth = auth_header if auth_header is not None else headers.get("authorization")
    if raw_auth:
        parts = raw_auth.strip().split(" ", 1)
        if len(parts) == 2 and parts[0].lower() in ("bearer", "token"):
            clean_auth = parts[1].strip()
            if clean_auth and hmac.compare_digest(clean_auth, token_configured):
                return True

    custom_header = (headers.get("x-voicelink-token") or headers.get("x-api-key") or "").strip()
    if custom_header and hmac.compare_digest(custom_header, token_configured):
        return True
    return False


def _get_replay_redis_client() -> Optional[Any]:
    """Resolves active Redis client for cross-worker WSS ticket replay protection."""
    if isinstance(session_store, RedisSessionStore):
        return getattr(session_store, "client", None)
    return getattr(context_engine, "redis_client", None)


def _record_ws_ticket_nonce_once(replay_digest: str, ttl_seconds: int) -> bool:
    """
    Atomically records a single-use WSS handshake ticket digest across workers.
    Fails closed in production/staging if atomic Redis replay protection is unavailable.
    Returns True only on first use; rejects replays.
    """
    bounded_ttl = max(1, int(ttl_seconds))
    env_norm = (settings.ENVIRONMENT or "").strip().lower()
    restricted_env = env_norm in ("production", "staging")
    redis_client = _get_replay_redis_client()

    if redis_client is not None:
        try:
            key = f"citylinc:exotel_ws_ticket:{replay_digest}"
            return bool(redis_client.set(key, "1", nx=True, ex=bounded_ttl))
        except Exception as exc:
            logger.error("[VoiceLinkWS] Redis ticket replay check error: %s", type(exc).__name__)
            if restricted_env:
                return False
    elif restricted_env:
        logger.error(
            "[VoiceLinkWS] Rejecting WSS ticket in %s mode: atomic Redis replay store unavailable.",
            env_norm,
        )
        return False

    # Process-local TTL fallback for development/test environments only.
    now = time.time()
    with _WS_TICKET_NONCE_LOCK:
        expired = [k for k, exp_ts in _WS_TICKET_NONCES.items() if exp_ts <= now]
        for k in expired:
            _WS_TICKET_NONCES.pop(k, None)
        if replay_digest in _WS_TICKET_NONCES:
            return False
        if len(_WS_TICKET_NONCES) >= 10000:
            oldest_key = next(iter(_WS_TICKET_NONCES))
            _WS_TICKET_NONCES.pop(oldest_key, None)
        _WS_TICKET_NONCES[replay_digest] = now + bounded_ttl
        return True


def _mint_exotel_ws_ticket(call_sid: str) -> Optional[Tuple[str, str]]:
    """
    Mints a short-lived, call-bound, single-use HMAC-SHA256 ticket for the
    dynamic resolver -> WSS handshake without placing permanent secrets in URLs.
    """
    secret = (settings.effective_exotel_wss_ticket_secret or "").strip()
    clean_sid = (call_sid or "").strip()
    if not secret or not clean_sid:
        return None
    ttl = max(30, min(300, int(getattr(settings, "EXOTEL_WS_TICKET_TTL_SECONDS", 120))))
    exp = str(int(time.time()) + ttl)
    nonce = secrets.token_hex(6)
    msg = f"{clean_sid}|{exp}|{nonce}".encode("utf-8")
    mac = hmac.new(secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()[:32]
    return exp, f"{nonce}.{mac}"


def _verify_and_consume_ws_ticket(
    call_sid: Optional[str],
    exp_raw: Optional[str],
    sig_raw: Optional[str],
) -> bool:
    """Validates HMAC signature, call_sid binding, expiry window, and single-use replay."""
    secret = (settings.effective_exotel_wss_ticket_secret or "").strip()
    clean_sid = (call_sid or "").strip()
    clean_exp = (exp_raw or "").strip()
    clean_sig = (sig_raw or "").strip().lower()

    if not secret or not clean_sid or not clean_exp.isdigit():
        return False
    if not _WS_TICKET_SIG_RE.match(clean_sig):
        return False

    ttl = max(30, min(300, int(getattr(settings, "EXOTEL_WS_TICKET_TTL_SECONDS", 120))))
    now = int(time.time())
    exp_int = int(clean_exp)
    if exp_int < now or exp_int > now + ttl + 30:
        return False

    nonce, _, mac = clean_sig.partition(".")
    msg = f"{clean_sid}|{clean_exp}|{nonce}".encode("utf-8")
    expected_mac = hmac.new(secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()[:32]
    if not hmac.compare_digest(mac, expected_mac):
        return False

    replay_digest = hashlib.sha256(msg).hexdigest()
    return _record_ws_ticket_nonce_once(replay_digest, (exp_int - now) + 30)


def _build_exotel_stream_url(host: str, call_sid: Optional[str]) -> str:
    """
    Constructs the dynamic WSS URL without caller PII or permanent secrets.
    Enforces Exotel's maximum 3 query parameters and 256-character URL limit.
    """
    base_url = f"wss://{host}/api/telephony/exotel/stream"
    stream_params: Dict[str, str] = {}
    if call_sid:
        stream_params["call_sid"] = call_sid
    ticket = _mint_exotel_ws_ticket(call_sid or "")
    if ticket is not None:
        exp, sig = ticket
        stream_params["exp"] = exp
        stream_params["sig"] = sig

    if len(stream_params) > _EXOTEL_MAX_QUERY_PARAMS:
        raise ValueError("Exotel stream URL exceeds maximum 3 custom query parameters.")
    query_str = urllib.parse.urlencode(stream_params)
    full_url = f"{base_url}?{query_str}" if query_str else base_url
    if len(full_url) > _EXOTEL_MAX_URL_LENGTH:
        raise ValueError(
            f"Exotel stream URL length ({len(full_url)}) exceeds 256-character carrier limit."
        )
    return full_url


def _verify_voicelink_auth(request: Request, auth_header: Optional[str] = None) -> bool:
    """
    Verifies HTTP VoiceLink / Exotel Dynamic Resolver requests.
    Supports:
    1. HTTP Basic Auth (`Authorization: Basic <base64>`)
    2. `Authorization: Bearer ...` / `Token ...` and `X-VoiceLink-Token` / `X-Api-Key`
    3. Trusted-proxy-aware Exotel IP allowlisting (`EXOTEL_ALLOWED_IPS`)
    4. Optional `?token=` / `?api_key=` ONLY when `WEBHOOK_QUERY_TOKEN_ENABLED` is True
    Production fails closed when auth is required and no valid factor passes.
    """
    auth_required = _is_auth_required()
    if not _has_any_exotel_auth_configured():
        if auth_required:
            logger.warning(
                "[VoiceLink] Rejecting unauthenticated webhook in %s mode: auth not configured.",
                (settings.ENVIRONMENT or "restricted").strip().lower(),
            )
            return False
        return True

    if _verify_bearer_or_custom_token(request.headers, auth_header=auth_header):
        return True

    if _verify_basic_auth_header(auth_header or request.headers.get("authorization")):
        return True

    if _is_exotel_ip_allowed(request):
        return True

    if getattr(settings, "WEBHOOK_QUERY_TOKEN_ENABLED", False) and settings.effective_voicelink_auth_token:
        query_token = (request.query_params.get("token") or request.query_params.get("api_key") or "").strip()
        if query_token and hmac.compare_digest(query_token, settings.effective_voicelink_auth_token):
            return True

    return False


def _verify_exotel_ws_auth(websocket: WebSocket) -> Tuple[bool, Optional[str], str]:
    """
    Authenticates Exotel/VoiceLink WebSocket connections BEFORE `websocket.accept()`.
    Never accepts permanent secrets in query parameters.
    Returns (authorized, bound_call_sid, auth_method).
    """
    auth_required = _is_auth_required()
    if not _has_any_exotel_auth_configured():
        if auth_required:
            return False, None, "unconfigured"
        return True, None, "open_dev"

    q_call_sid = (
        websocket.query_params.get("call_sid")
        or websocket.query_params.get("CallSid")
        or websocket.query_params.get("call_id")
        or websocket.query_params.get("CallId")
        or websocket.query_params.get("sid")
    )
    q_exp = websocket.query_params.get("exp")
    q_sig = websocket.query_params.get("sig")

    if q_exp is not None or q_sig is not None:
        if _verify_and_consume_ws_ticket(q_call_sid, q_exp, q_sig):
            return True, (q_call_sid or "").strip(), "wss_ticket"
        return False, None, "invalid_or_replayed_ticket"

    if _verify_basic_auth_header(websocket.headers.get("authorization")):
        return True, None, "basic_auth"

    if _verify_bearer_or_custom_token(websocket.headers):
        return True, None, "bearer_or_header"

    if _is_exotel_ip_allowed(websocket):
        return True, None, "ip_allowlist"

    return False, None, "rejected"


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
    is_dynamic_resolver = request.url.path.endswith("/stream")
    explicit_call_sid = (
        payload.get("CallSid")
        or payload.get("call_sid")
        or payload.get("call_id")
        or payload.get("CallId")
        or payload.get("sid")
        or request.query_params.get("CallSid")
        or request.query_params.get("call_sid")
    )
    if is_dynamic_resolver and not explicit_call_sid:
        logger.warning("[VoiceLink] Dynamic resolver rejected request missing CallSid.")
        raise HTTPException(
            status_code=http_status.HTTP_400_BAD_REQUEST,
            detail="Missing CallSid for Voicebot stream resolution.",
        )
    provider_call_id = explicit_call_sid or f"vl_{int(time.time()*1000)}"
    set_correlation_id(provider_call_id)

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

    # Log incoming attempt or pre-check rejection so rejected calls never remain 'initiated'
    if check.normalized_phone:
        if check.allowed:
            call_restriction_service.storage.record_incoming_attempt(
                provider_call_id=provider_call_id,
                caller_hash=hash_phone_number(check.normalized_phone),
                caller_masked=check.masked_phone or "",
                ist_date=get_ist_business_date()
            )
        else:
            rej_status = "rejected_limit" if check.status == "rejected_daily_limit" else "failed"
            rej_reason = "daily_limit_exceeded" if check.status == "rejected_daily_limit" else check.status
            call_restriction_service.storage.record_precheck_rejection(
                provider_call_id=provider_call_id,
                caller_hash=hash_phone_number(check.normalized_phone),
                caller_masked=check.masked_phone or "",
                ist_date=get_ist_business_date(),
                termination_reason=rej_reason,
                status=rej_status,
            )
    elif not check.allowed:
        call_restriction_service.storage.record_precheck_rejection(
            provider_call_id=provider_call_id,
            caller_hash=hash_phone_number(str(raw_caller or provider_call_id)),
            caller_masked="invalid",
            ist_date=get_ist_business_date(),
            termination_reason=check.status or "invalid_caller",
            status="failed",
        )

    accept_h = request.headers.get("accept", "").lower()
    content_type_h = request.headers.get("content-type", "").lower()

    # Determine response format via content negotiation:
    # 1. Explicit XML in Accept header -> XML
    # 2. Explicit JSON in Accept header or Content-Type: application/json -> JSON
    # 3. Form-urlencoded webhook POST from carrier (Exotel/Twilio) without JSON request -> XML
    is_explicit_xml = "application/xml" in accept_h or "text/xml" in accept_h
    is_explicit_json = "application/json" in accept_h or "application/json" in content_type_h
    is_form_post = "x-www-form-urlencoded" in content_type_h or "multipart/form-data" in content_type_h

    if is_explicit_xml:
        should_return_xml = True
    elif is_explicit_json:
        should_return_xml = False
    elif is_form_post:
        should_return_xml = True
    else:
        # Default fallback
        should_return_xml = "xml" in accept_h

    host = request.headers.get("x-forwarded-host") or request.headers.get("host", "localhost:8000")
    stream_url_with_params = _build_exotel_stream_url(host, provider_call_id)

    if check.allowed:
        logger.info(
            f"[VoiceLink] Inbound call ALLOWED: call_id={provider_call_id} | "
            f"caller={check.masked_phone} | Remaining={check.remaining_calls}"
        )

        # Phase H2: Pre-warm session context in Redis across cluster workers
        try:
            from backend.app.services.conversation_context import context_engine
            from backend.app.orchestrator.conversation_manager import conversation_manager

            # 1. Pre-warm UnifiedSession and persist caller metadata across workers
            prewarmed_session = conversation_manager.get_or_create_session(provider_call_id, language="mr-IN")

            def _apply_prewarm(sess):
                if check.normalized_phone:
                    sess.caller_phone = check.normalized_phone
                    sess.metadata["caller_phone"] = check.normalized_phone
                sess.metadata["webhook_prewarmed_at"] = time.time()
                sess.metadata["provider_call_id"] = provider_call_id

            prewarmed_session, _ = conversation_manager.mutate_and_save(
                prewarmed_session,
                _apply_prewarm,
            )

            # 2. Pre-warm SessionTransitContext
            active_ctx = context_engine.get_or_create_context(provider_call_id, language="mr-IN")
            if check.normalized_phone:
                active_ctx.caller_phone = check.normalized_phone
                returning_ctx = context_engine.attach_returning_context(check.normalized_phone, provider_call_id)
                if returning_ctx:
                    active_ctx.inherit_from(returning_ctx)
                    logger.info(
                        f"[VoiceLink] Pre-warmed returning caller memory for {check.masked_phone} "
                        f"on session={provider_call_id} (journey: {returning_ctx.origin} -> {returning_ctx.destination})"
                    )
            context_engine.sessions[provider_call_id] = active_ctx
            logger.info(f"[VoiceLink] Pre-warmed cluster session context for call_id={provider_call_id}")
        except (SessionStoreUnavailableError, SessionConflictError):
            logger.warning(
                f"[VoiceLink] Non-blocking session pre-warming skipped for call_id={provider_call_id}: "
                "session store unavailable or conflicted."
            )
        except Exception as pw_err:
            logger.warning(f"[VoiceLink] Non-blocking session pre-warming failed: {pw_err}")

        # 1. Exotel Voicebot / Stream Applet Dynamic URL Handshake:
        # Exotel sends a GET request to the applet URL and strictly requires JSON: {"url": "wss://..."}
        if request.url.path.endswith("/stream"):
            logger.info(
                "[VoiceLink] Exotel Voicebot dynamic handshake allowed for call_id=%s | caller=%s",
                provider_call_id,
                check.masked_phone or "none",
            )
            return {
                "url": stream_url_with_params,
                "websocket_url": stream_url_with_params,
                "status": "allowed",
                "call_id": provider_call_id
            }

        # 2. Twilio/TwiML or VoiceLink XML webhook
        if should_return_xml:
            xml_resp = (
                f'<?xml version="1.0" encoding="UTF-8"?>\n'
                f'<Response>\n'
                f'    <Connect>\n'
                f'        <Stream url="{stream_url_with_params}"/>\n'
                f'    </Connect>\n'
                f'</Response>'
            )
            return Response(content=xml_resp, media_type="application/xml")

        return {
            "action": "connect",
            "url": stream_url_with_params,
            "status": "allowed",
            "call_id": provider_call_id,
            "caller": check.masked_phone,
            "connected_today": check.connected_count,
            "remaining_calls": check.remaining_calls,
            "stream_path": "/api/telephony/exotel/stream",
            "stream_url": stream_url_with_params,
            "websocket_url": stream_url_with_params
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

    set_correlation_id(provider_call_id)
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
    authorized, ticket_call_sid, auth_method = _verify_exotel_ws_auth(websocket)
    if not authorized:
        logger.warning(
            "[VoiceLinkWS] Unauthorized WebSocket handshake rejected before accept (reason=%s).",
            auth_method,
        )
        await websocket.close(code=1008, reason="Unauthorized")
        return

    await websocket.accept()
    logger.info("[VoiceLinkWS] Telephony carrier connected to /stream (auth=%s)", auth_method)

    call_id: Optional[str] = None
    stream_sid: Optional[str] = None
    caller_phone: Optional[str] = None
    call_registered = False
    call_start_time = time.time()
    start_event_received = False
    pre_start_pcm16k_buffer = bytearray()

    # Phase H2: Inherit CallSid from authenticated ticket or connection query parameters
    query_call_id = (
        ticket_call_sid
        or websocket.query_params.get("call_sid")
        or websocket.query_params.get("CallSid")
        or websocket.query_params.get("call_id")
        or websocket.query_params.get("CallId")
        or websocket.query_params.get("sid")
    )
    if query_call_id:
        call_id = query_call_id.strip()
        set_correlation_id(call_id)
        logger.info(f"[VoiceLinkWS] Bound CallSid at handshake: {call_id}")

        # Recover pre-warmed caller identity from Redis/session store without exposing it in WSS URL
        try:
            prewarmed_sess = conversation_manager.get_session(call_id)
            if prewarmed_sess and getattr(prewarmed_sess, "caller_phone", None):
                caller_phone = prewarmed_sess.caller_phone
        except Exception:
            pass
        if not caller_phone:
            try:
                prewarmed_ctx = context_engine.get_context(call_id)
                if prewarmed_ctx and getattr(prewarmed_ctx, "caller_phone", None):
                    caller_phone = prewarmed_ctx.caller_phone
            except Exception:
                pass

    # Legacy query caller fallback preserved only for non-ticket open local development tests
    if not caller_phone and not ticket_call_sid and not _is_auth_required():
        query_caller = (
            websocket.query_params.get("caller")
            or websocket.query_params.get("From")
            or websocket.query_params.get("from")
            or websocket.query_params.get("phone")
        )
        if query_caller:
            from backend.app.services.phone_normalizer import normalize_mobile_number
            is_val, norm_phone, _ = normalize_mobile_number(query_caller.replace(" ", "+"))
            caller_phone = norm_phone if is_val and norm_phone else query_caller

    # Carrier audio format negotiation (defaults to Exotel native audio/x-raw @ 8000Hz)
    carrier_encoding = "audio/x-raw"
    carrier_sample_rate = 8000

    # Inbound audio state & noise-resilient VAD
    inbound_pcm16k_buffer = bytearray()
    speech_active = False
    silence_frames = 0
    consecutive_voice_frames = 0
    voiced_pcm_bytes = 0
    barge_in_consecutive_frames = 0
    ambient_noise_rms = 250.0  # Adaptive baseline for telephone line
    playback_started_at = 0.0  # Timestamp when current bot playback began
    playback_ended_at = 0.0    # Timestamp when last bot playback finished (post-TTS echo guard)
    utterance_start_time = 0.0  # Timestamp when speech started (for 8s cap)
    was_interrupted = False
    session_context_id: Optional[str] = None
    current_call_lang: str = "mr-IN"
    active_playback_task: Optional[asyncio.Task] = None
    active_chime_task: Optional[asyncio.Task] = None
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
        """Synthesizes text and streams chunks to caller in negotiated telephony format with hardened fallback."""
        nonlocal playback_started_at, playback_ended_at, was_interrupted
        playback_started_at = time.time()
        was_interrupted = False
        chunks: List[bytes] = []
        try:
            tts_res = await tts_client.synthesize(
                text=text_to_speak,
                language_code=lang,
                output_audio_codec="wav"
            )
            b64_a = tts_res.get("audio_base64", "")
            if b64_a:
                try:
                    wav_bytes = base64.b64decode(b64_a)
                    chunks = wav_to_telephony_chunks(
                        wav_bytes,
                        encoding=carrier_encoding,
                        sample_rate=carrier_sample_rate
                    )
                except Exception as dec_err:
                    logger.warning(f"[VoiceLinkWS] Failed to decode/chunk synthesized WAV: {dec_err}")
                    chunks = []

            # Hardened TTS fallback: if synthesis produced empty or unchunkable audio, use pre-rendered audio cache
            if not chunks and stream_sid:
                from backend.app.services.audio_cache import audio_cache, SYSTEM_SERVICE_UNAVAILABLE_MR
                matched_k = audio_cache.match_text_to_key(text_to_speak)
                raw_wav, _ = audio_cache.get_wav_audio(matched_k or SYSTEM_SERVICE_UNAVAILABLE_MR)
                if raw_wav:
                    chunks = wav_to_telephony_chunks(
                        raw_wav,
                        encoding=carrier_encoding,
                        sample_rate=carrier_sample_rate
                    )

            if chunks and stream_sid:
                playback_started_at = time.time()
                await stream_telephony_chunks_with_jitter_buffer(websocket, stream_sid, chunks)
            elif stream_sid:
                logger.warning(
                    "[VoiceLinkWS] Could not produce telephony chunks for text: '%s...'",
                    mask_pii_text(text_to_speak[:50]),
                )
        except asyncio.CancelledError:
            logger.debug("[VoiceLinkWS] Outbound playback cancelled due to barge-in.")
        except Exception as e:
            logger.error(f"[VoiceLinkWS] Error during audio playback: {e}", exc_info=True)
        finally:
            if not was_interrupted:
                playback_ended_at = time.time()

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
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.debug(f"[VoiceLinkWS] Instant thinking chime error: {e}")

    async def _play_degraded_technical_recovery(lang_code: str) -> None:
        if not stream_sid:
            return
        try:
            from backend.app.services.response_orchestrator import DEGRADED_TECHNICAL_ERROR_PROMPTS
            recovery_prompt = DEGRADED_TECHNICAL_ERROR_PROMPTS.get(lang_code, DEGRADED_TECHNICAL_ERROR_PROMPTS["mr-IN"])
            await _play_text_to_caller(recovery_prompt, lang=lang_code)
        except Exception as play_err:
            logger.warning(f"[VoiceLinkWS] Recovery prompt speech failed, falling back to static audio: {play_err}")
            from backend.app.services.audio_cache import audio_cache, SYSTEM_SERVICE_UNAVAILABLE_MR
            raw_wav, _ = audio_cache.get_wav_audio(SYSTEM_SERVICE_UNAVAILABLE_MR)
            if raw_wav:
                chunks = wav_to_telephony_chunks(raw_wav, encoding=carrier_encoding, sample_rate=carrier_sample_rate)
                if chunks:
                    await stream_telephony_chunks_with_jitter_buffer(websocket, stream_sid, chunks)

    async def _handle_complete_utterance(audio_pcm: bytes, default_lang: str, echo_suspect: bool = False):
        """Processes collected caller utterance through STT -> Context Engine -> TTS with dynamic multilingual detection and language locking."""
        nonlocal was_interrupted, current_call_lang, turn_counter
        try:
            # 0. Pre-STT Speech Quality Gate: reject silence, DC hum, static, and brief noise bursts
            active_ctx = context_engine.get_context(session_context_id or call_id)
            min_vad_rms = max(550.0, ambient_noise_rms * 1.65)
            speech_metrics = analyze_pcm16_segment(
                audio_pcm,
                sample_rate=16000,
                voice_rms_threshold=min_vad_rms,
                min_voiced_ms=140.0,
            )
            echo_rejected = bool(echo_suspect and speech_metrics["voiced_ac_rms"] < max(1100.0, ambient_noise_rms * 2.5))
            if not speech_metrics["is_probable_speech"] or echo_rejected:
                reason = "post_tts_echo" if echo_rejected else speech_metrics["reason"]
                logger.info(
                    "[VoiceLinkVAD] Dropped audio segment before STT (reason=%s dur=%.1fms voiced=%.1fms ac_rms=%.1f zcr=%.4f)",
                    reason,
                    speech_metrics["duration_ms"],
                    speech_metrics["voiced_ms"],
                    speech_metrics["ac_rms"],
                    speech_metrics["zcr"],
                )
                if was_interrupted:
                    was_interrupted = False
                return

            logger.info(
                "[VoiceLinkVAD] Accepted audio segment for STT (dur=%.1fms voiced=%.1fms ac_rms=%.1f zcr=%.4f)",
                speech_metrics["duration_ms"],
                speech_metrics["voiced_ms"],
                speech_metrics["voiced_ac_rms"],
                speech_metrics["zcr"],
            )

            # 1. Enforce language locking on mr-IN for Marathi calls to eliminate Tamil hallucinations
            is_locked = bool(active_ctx and getattr(active_ctx, "language_locked", False))
            ctx_lang = (getattr(active_ctx, "language", None) or current_call_lang)

            if is_locked and ctx_lang == "mr-IN":
                stt_target_lang = "mr-IN"
            elif is_locked and ctx_lang in ("hi-IN", "en-IN"):
                stt_target_lang = ctx_lang
            elif current_call_lang == "mr-IN":
                # Operating in Marathi: constrain STT to mr-IN to eliminate Tamil acoustic hallucinations
                stt_target_lang = "mr-IN"
            else:
                stt_target_lang = "unknown"

            wav_payload = pcm_to_wav(audio_pcm, sample_rate=16000)
            stt_res = await stt_client.transcribe(
                audio_bytes=wav_payload,
                language_code=stt_target_lang,
                mime_type="audio/wav"
            )
            raw_caller_text = stt_res.get("transcript", "").strip()
            sarvam_stt_lang = stt_res.get("language_code")
            stt_confidence = stt_res.get("confidence")

            # 2. Defend against Tamil hallucinations:
            # Detect Tamil script (\u0B80-\u0BFF) or Tamil language code ("ta-IN", "ta", "tamil")
            is_tamil = (
                sarvam_stt_lang in ("ta-IN", "ta", "tamil") or
                bool(re.search(r'[\u0B80-\u0BFF]', raw_caller_text))
            )
            if is_tamil:
                logger.warning(
                    f"[VoiceLinkWS] Tamil hallucination suppressed (STT lang={sarvam_stt_lang}, "
                    f"raw='{mask_pii_text(raw_caller_text)}'). Clamping language to mr-IN."
                )
                sarvam_stt_lang = "mr-IN"
                raw_caller_text = re.sub(r'[\u0B80-\u0BFF]+', '', raw_caller_text).strip()

            from backend.app.services.citylinc_knowledge import normalize_stt_phonetics
            caller_text = normalize_stt_phonetics(raw_caller_text).strip()

            # 3. Guard against low-confidence / weak-audio single-word STT hallucinations ("हो", "ओके", "बला")
            norm_tok = re.sub(r"[\u0964\u0965.,!?;:\"'“”‘’]+", "", caller_text).strip().lower()
            is_short_hallucination_candidate = norm_tok in {"हो", "होय", "ओके", "अं", "हं", "बला", "yes", "ok", "okay", "hmm", "hm"}
            weak_confidence = (stt_confidence is not None and float(stt_confidence) < 0.45 and len(caller_text.split()) <= 2)
            borderline_audio = (speech_metrics["voiced_ms"] < 180.0 and speech_metrics["voiced_ac_rms"] < 750.0)
            if caller_text and (weak_confidence or (is_short_hallucination_candidate and borderline_audio)):
                logger.info(
                    "[VoiceLinkSTT] Suppressed low-confidence/borderline short hallucination (tok_len=%d conf=%s voiced=%.1fms ac_rms=%.1f)",
                    len(norm_tok),
                    stt_confidence,
                    speech_metrics["voiced_ms"],
                    speech_metrics["voiced_ac_rms"],
                )
                caller_text = ""

            if not caller_text:
                if was_interrupted:
                    was_interrupted = False
                    prompt_text = "मी ऐकतो आहे, बोला." if current_call_lang == "mr-IN" else ("मैं सुन रहा हूँ, बोलिए।" if current_call_lang == "hi-IN" else "I'm listening, please speak.")
                    await _play_text_to_caller(prompt_text, lang=current_call_lang)
                return

            from backend.app.services.language_detector import language_detector

            # If call language is locked, preserve locked language and NEVER flip mid-call!
            if active_ctx and active_ctx.language_locked:
                detected_lang = active_ctx.language
                current_call_lang = active_ctx.language
                logger.info(
                    f"[VoiceLinkWS] Caller said (language LOCKED to {detected_lang}): "
                    f"'{mask_pii_text(caller_text)}'"
                )
            else:
                # Dynamically detect caller's language combining transcript text + safe STT acoustic language + session history
                safe_stt_lang = sarvam_stt_lang if sarvam_stt_lang in ("mr-IN", "hi-IN", "en-IN") else current_call_lang
                det_result = language_detector.detect(
                    text=caller_text,
                    stt_language=safe_stt_lang,
                    context_language=current_call_lang
                )
                detected_lang = det_result.language
                # Eliminate any non-supported language leaks
                if detected_lang not in ("mr-IN", "hi-IN", "en-IN"):
                    detected_lang = "mr-IN"
                current_call_lang = detected_lang
                logger.info(
                    f"[VoiceLinkWS] Caller said ({detected_lang}, conf={det_result.confidence:.2f}): "
                    f"'{mask_pii_text(caller_text)}'"
                )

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
                logger.info(
                    f"[VoiceLinkWS] Silently ignoring ambient chatter: '{mask_pii_text(caller_text)}'"
                )
                if was_interrupted:
                    was_interrupted = False
                    prompt_text = "मी ऐकतो आहे, बोला." if current_call_lang == "mr-IN" else ("मैं सुन रहा हूँ, बोलिए।" if current_call_lang == "hi-IN" else "I'm listening, please speak.")
                    await _play_text_to_caller(prompt_text, lang=current_call_lang)
                return

            resp_source = "gtfs_transit_engine"
            final_intent = ctx_turn.get("intent")
            was_llm_orchestrated = False
            if ctx_turn.get("handled_deterministically", True):
                reply = ctx_turn.get("response_text", "")
                speech_text = ctx_turn.get("speech_text") or format_text_for_speech(reply, lang=detected_lang)
                resp_source = "gtfs_transit_engine" if "route_search" in ctx_turn.get("intent", "") else "policy_template"
            else:
                was_llm_orchestrated = True
                from backend.app.services.response_orchestrator import response_orchestrator
                sid = session_context_id or call_id
                llm_messages = context_engine.build_llm_history(sid, max_turns=3)

                orch_res = await response_orchestrator.orchestrate(
                    user_query=caller_text,
                    session_id=sid,
                    language=detected_lang,
                    conversation_history=llm_messages
                )
                reply = orch_res.text
                speech_text = orch_res.speech_text
                resp_source = orch_res.response_source
                if orch_res.intent:
                    final_intent = orch_res.intent

            cmp_res = maybe_create_voice_complaint(
                call_id=call_id,
                intent=final_intent,
                user_text=caller_text,
                caller_phone=caller_phone,
                language=detected_lang,
                channel="telephony_exotel",
                ctx_session=context_engine.get_context(session_context_id or call_id),
            )
            reply, speech_text = apply_voice_complaint_result(
                reply, speech_text, cmp_res, detected_lang, format_text_for_speech
            )

            booking_res = maybe_commit_voice_booking(
                call_id=call_id,
                ctx_session=context_engine.get_context(session_context_id or call_id),
                caller_phone=caller_phone,
                language=detected_lang,
                channel="telephony_exotel",
            )
            reply, speech_text = apply_voice_booking_result(
                reply, speech_text, booking_res, detected_lang, format_text_for_speech
            )

            if was_llm_orchestrated and resp_source != "degraded_recovery" and reply and str(reply).strip():
                try:
                    context_engine.record_assistant_response(
                        session_id=session_context_id or call_id,
                        response_text=reply,
                        expected_turn_id=ctx_turn.get("turn_id"),
                        intent=final_intent,
                        response_source=resp_source,
                    )
                except SessionLockAcquisitionError as lock_err:
                    logger.warning(f"[VoiceLinkWS] Skipped final LLM context persistence for {call_id}: {lock_err}")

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
                    intent=final_intent,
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
        except SessionLockAcquisitionError as lock_err:
            logger.error(f"[VoiceLinkWS] Session lock acquisition failed for call_id={call_id}: {lock_err}")
            await _play_degraded_technical_recovery(current_call_lang)
        except Exception as e:
            logger.error(f"[VoiceLinkWS] Error handling utterance: {e}", exc_info=True)
            await _play_degraded_technical_recovery(current_call_lang)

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
                start_event_received = True
                start_data = event.get("start", {})
                stream_sid = (
                    event.get("stream_sid") or
                    event.get("streamSid") or
                    start_data.get("stream_sid") or
                    start_data.get("streamSid") or
                    stream_sid or
                    f"stream_{int(time.time()*1000)}"
                )
                start_call_sid = (
                    start_data.get("call_sid")
                    or start_data.get("call_id")
                    or start_data.get("CallSid")
                    or event.get("call_sid")
                )
                if ticket_call_sid:
                    if start_call_sid and start_call_sid.strip() != ticket_call_sid:
                        logger.warning(
                            "[VoiceLinkWS] CallSid mismatch between authenticated ticket (%s) and start event (%s). Closing.",
                            ticket_call_sid,
                            start_call_sid,
                        )
                        await websocket.close(code=1008, reason="CallSid mismatch")
                        return
                    call_id = ticket_call_sid
                else:
                    if _is_auth_required() and not (start_call_sid or call_id):
                        logger.warning("[VoiceLinkWS] Missing authenticated CallSid on start event. Closing.")
                        await websocket.close(code=1008, reason="Missing CallSid")
                        return
                    call_id = start_call_sid or call_id or stream_sid

                caller_phone = (
                    start_data.get("from") or
                    start_data.get("From") or
                    start_data.get("caller") or
                    caller_phone
                )
                if not caller_phone and call_id:
                    try:
                        prewarmed_sess = conversation_manager.get_session(call_id)
                        if prewarmed_sess and getattr(prewarmed_sess, "caller_phone", None):
                            caller_phone = prewarmed_sess.caller_phone
                    except Exception:
                        pass

                # Detect carrier audio format from start parameters
                media_format = start_data.get("media_format") or {}
                carrier_encoding = str(media_format.get("encoding") or "audio/x-raw").lower()
                carrier_sample_rate = int(media_format.get("sample_rate") or 8000)

                set_correlation_id(call_id or stream_sid)
                logger.info(
                    f"[VoiceLinkWS] Stream START: call_id={call_id} | stream_sid={stream_sid} | "
                    f"caller={mask_phone_number(caller_phone)} | encoding={carrier_encoding} | rate={carrier_sample_rate}"
                )

                # Pre-connection check against 3-call daily limit
                check = call_restriction_service.check_daily_call_limit(caller_phone)
                if not check.allowed:
                    logger.warning(f"[VoiceLinkWS] Caller {mask_phone_number(caller_phone)} exceeded 3-call daily limit!")
                    if call_id:
                        rej_reason = "daily_limit_exceeded" if check.status == "rejected_daily_limit" else (check.status or "invalid_caller")
                        call_restriction_service.storage.record_call_termination(
                            provider_call_id=call_id,
                            termination_reason=rej_reason,
                        )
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
                    if call_id:
                        rej_reason = reg.status if reg.status in ("daily_limit_exceeded", "invalid_caller", "service_unavailable") else "daily_limit_exceeded"
                        call_restriction_service.storage.record_call_termination(
                            provider_call_id=call_id,
                            termination_reason=rej_reason,
                        )
                    await websocket.send_json({"event": "stop", "stream_sid": stream_sid, "streamSid": stream_sid})
                    await websocket.close(code=4003, reason="Daily limit exceeded")
                    return

                call_registered = True
                try:
                    session = conversation_manager.get_or_create_session(
                        call_id,
                        language="mr-IN",
                        caller_phone=caller_phone,
                    )
                    if caller_phone and not session.caller_phone:
                        def _attach_caller(s):
                            if not s.caller_phone:
                                s.caller_phone = caller_phone
                                s.metadata["caller_phone"] = caller_phone
                        session, _ = conversation_manager.mutate_and_save(session, _attach_caller)
                    session_context_id = session.session_id
                except (SessionStoreUnavailableError, SessionConflictError):
                    logger.warning(
                        f"[VoiceLinkWS] Session store unavailable during stream start for call_id={call_id}; "
                        "continuing call with ContextEngine."
                    )
                    session_context_id = call_id

                # Cross-call returning caller memory (rolling 30-min window)
                returning_ctx = None
                if caller_phone:
                    returning_ctx = context_engine.attach_returning_context(caller_phone, session_context_id)

                active_ctx = context_engine.get_or_create_context(session_context_id, language="mr-IN")
                if caller_phone:
                    active_ctx.caller_phone = caller_phone

                # Phase H1/H2: Verify cluster replication health
                is_replicated = context_engine.is_session_cluster_replicated(session_context_id)
                if not is_replicated and getattr(context_engine, "is_redis_degraded", False):
                    logger.warning(
                        f"[VoiceLinkWS] Session {session_context_id} running in local degraded mode "
                        f"(worker PID={os.getpid()}). Multi-worker context may not replicate."
                    )
                    active_ctx.metadata["storage_mode"] = "local_unreplicated"
                    active_ctx.metadata["is_degraded"] = True
                else:
                    active_ctx.metadata["storage_mode"] = "cluster_replicated"
                    active_ctx.metadata["is_degraded"] = False

                if returning_ctx:
                    current_call_lang = returning_ctx.language or "mr-IN"
                    greeting_text = context_engine.generate_reconnection_greeting(returning_ctx, lang=current_call_lang)
                    greeting_intent = "reconnection_greeting"
                    logger.info(
                        f"[VoiceLinkWS] Returning caller recognized ({mask_phone_number(caller_phone)}): "
                        f"resuming journey context '{returning_ctx.origin}' -> '{returning_ctx.destination}'"
                    )
                else:
                    current_call_lang = "mr-IN"
                    greeting_text = "नमस्कार! CityLinc नाशिक बस सेवेत आपले स्वागत आहे. तुम्हाला मराठी, इंग्रजी किंवा हिंदी, कोणत्या भाषेत बोलायचे आहे?"
                    greeting_intent = "language_selection_greeting"

                # Drain pre-start buffer to avoid connection click false-triggers
                pre_start_pcm16k_buffer.clear()
                inbound_pcm16k_buffer.clear()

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

                # Phase H2: Extract stream_sid or call_id if missing from media event
                if not stream_sid:
                    stream_sid = (
                        event.get("stream_sid") or
                        event.get("streamSid") or
                        media_data.get("stream_sid") or
                        media_data.get("streamSid")
                    )
                if not call_id:
                    call_id = (
                        event.get("call_sid") or
                        event.get("call_id") or
                        media_data.get("call_sid")
                    )

                # Hardened ingress: reject oversized payloads (>64KB base64 chunk)
                if len(b64_payload) > 65536:
                    logger.warning(f"[VoiceLinkWS] Oversized media payload ({len(b64_payload)} chars) rejected.")
                    continue

                try:
                    raw_bytes = base64.b64decode(b64_payload)
                except Exception as b64_err:
                    logger.warning(f"[VoiceLinkWS] Base64 decode failed for media chunk: {b64_err}")
                    continue

                if not raw_bytes:
                    continue

                # Decode inbound carrier audio to 16kHz 16-bit linear PCM for Sarvam STT
                try:
                    if "alaw" in carrier_encoding:
                        pcm8k = alaw_to_linear(raw_bytes)
                        pcm16k = resample_8k_to_16k(pcm8k)
                    else:
                        # Exotel audio/x-raw: raw_bytes is already 16-bit Linear PCM
                        if carrier_sample_rate == 8000:
                            pcm16k = resample_8k_to_16k(raw_bytes)
                        else:
                            pcm16k = raw_bytes
                except Exception as pcm_err:
                    logger.warning(f"[VoiceLinkWS] Audio decode/resample error on ingress: {pcm_err}")
                    continue

                # Phase H2: Handle out-of-order media arriving before 'start' control event
                if not start_event_received:
                    if len(pre_start_pcm16k_buffer) < 32000:
                        pre_start_pcm16k_buffer.extend(pcm16k)
                    continue

                # Hardened ingress: protect against memory exhaustion from buffer unbounded growth
                if len(inbound_pcm16k_buffer) > 320000:
                    logger.warning("[VoiceLinkWS] Inbound PCM buffer exceeded 320KB; trimming oldest frames.")
                    inbound_pcm16k_buffer = inbound_pcm16k_buffer[-160000:]

                # Telephony Energy VAD with Hysteresis & Adaptive Noise Floor
                rms = calculate_pcm16_rms(pcm16k)
                bot_is_speaking = (active_playback_task is not None and not active_playback_task.done()) or (active_chime_task is not None and not active_chime_task.done())

                # Slowly adapt baseline ambient noise floor when neither party is speaking loudly
                if not speech_active and not bot_is_speaking:
                    ambient_noise_rms = 0.95 * ambient_noise_rms + 0.05 * min(rms, 600.0)

                # Dynamic voice threshold: adapts to room/street noise (min 620, or 1.9x ambient)
                effective_voice_threshold = max(620.0, ambient_noise_rms * 1.9)

                # --------------------------------------------------------------
                # CASE 1: BOT IS CURRENTLY SPEAKING (Barge-in Protection)
                # --------------------------------------------------------------
                if bot_is_speaking:
                    playback_duration = time.time() - playback_started_at
                    # GRACE PERIOD: 1.2s grace period stops mobile speaker echo from interrupting bot!
                    if playback_duration > _BARGE_IN_GRACE_SECONDS:
                        # Require high sustained human speech (RMS > 1200 or 2.8x ambient)
                        barge_in_threshold = max(1200.0, ambient_noise_rms * 2.8)
                        if rms > barge_in_threshold:
                            barge_in_consecutive_frames += 1
                            # Must sustain loud speech for at least 7 consecutive frames
                            if barge_in_consecutive_frames >= 7:
                                logger.info(
                                    f"[VoiceLinkWS] Genuine human barge-in confirmed: "
                                    f"RMS={rms:.1f} > {barge_in_threshold:.1f} ({barge_in_consecutive_frames} frames)."
                                )
                                was_interrupted = True
                                playback_ended_at = 0.0
                                barge_in_consecutive_frames = 0
                                if active_chime_task and not active_chime_task.done():
                                    active_chime_task.cancel()
                                if active_playback_task and not active_playback_task.done():
                                    active_playback_task.cancel()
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
                    # Suppress trailing speaker/line echo within 0.65s after normal playback completes
                    in_echo_cooldown = (playback_ended_at > 0.0) and ((time.time() - playback_ended_at) < _POST_PLAYBACK_ECHO_COOLDOWN_SECONDS) and (not was_interrupted)
                    intake_threshold = max(1100.0, ambient_noise_rms * 2.6) if (in_echo_cooldown and not speech_active) else effective_voice_threshold
                    is_voice = rms > intake_threshold

                    if is_voice:
                        consecutive_voice_frames += 1
                        # Require 4 consecutive voice frames (~80-160ms) to confirm genuine speech onset
                        if consecutive_voice_frames >= 4:
                            if not speech_active:
                                speech_active = True
                                utterance_start_time = time.time()
                                silence_frames = 0
                                voiced_pcm_bytes = 0
                            inbound_pcm16k_buffer.extend(pcm16k)
                            voiced_pcm_bytes += len(pcm16k)
                            silence_frames = 0
                    else:
                        consecutive_voice_frames = 0
                        if speech_active:
                            inbound_pcm16k_buffer.extend(pcm16k)
                            silence_frames += 1

                            # Utterance duration cap (8.0 seconds) to prevent getting stuck in constant noise
                            time_speaking = time.time() - utterance_start_time
                            is_max_duration = time_speaking >= 8.0

                            # Dynamic adaptive silence threshold (acoustic_tuner): fluent speech (>1.2s) uses ~600ms (15 frames)
                            adaptive_silence_ms = calculate_adaptive_silence_threshold(time_speaking * 1000.0, base_threshold_ms=720.0, min_threshold_ms=600.0)
                            required_silence_frames = max(15, int(adaptive_silence_ms / 40.0))

                            # End of utterance: adaptive silence threshold OR 8s max duration
                            if silence_frames >= required_silence_frames or is_max_duration:
                                speech_active = False
                                silence_frames = 0
                                consecutive_voice_frames = 0

                                # Require >= 160ms of ACTUAL voiced audio (5,120 bytes @ 16kHz 16-bit mono),
                                # NOT counting trailing silence frames
                                if voiced_pcm_bytes >= 5120 and len(inbound_pcm16k_buffer) >= 5120:
                                    # Keep at most 200ms (6,400 bytes) trailing silence so STT isn't fed 700ms of dead air
                                    silence_tail_bytes = max(0, len(inbound_pcm16k_buffer) - voiced_pcm_bytes)
                                    keep_end = len(inbound_pcm16k_buffer) - max(0, silence_tail_bytes - 6400)
                                    utterance_pcm = bytes(inbound_pcm16k_buffer[:keep_end])
                                    inbound_pcm16k_buffer.clear()
                                    voiced_pcm_bytes = 0
                                    # Send instant acoustic thinking chime (<50ms) to kill dead silence anxiety
                                    active_chime_task = asyncio.create_task(_send_instant_thinking_chime())
                                    active_playback_task = asyncio.create_task(
                                        _handle_complete_utterance(utterance_pcm, current_call_lang, echo_suspect=in_echo_cooldown)
                                    )
                                else:
                                    inbound_pcm16k_buffer.clear()
                                    voiced_pcm_bytes = 0

            # ------------------------------------------------------------------
            # EVENT: CLEAR / DTMF / BARGE-IN
            # ------------------------------------------------------------------
            elif event_type == "clear":
                logger.info(f"[VoiceLinkWS] Barge-in clear received for stream {stream_sid}")
                if active_chime_task and not active_chime_task.done():
                    active_chime_task.cancel()
                if active_playback_task and not active_playback_task.done():
                    active_playback_task.cancel()
                inbound_pcm16k_buffer.clear()
                speech_active = False
                silence_frames = 0
                voiced_pcm_bytes = 0

            # ------------------------------------------------------------------
            # EVENT: STOP (Call terminated by carrier)
            # ------------------------------------------------------------------
            elif event_type == "stop":
                logger.info(f"[VoiceLinkWS] Call STOP received from carrier: id={call_id}")
                if active_chime_task and not active_chime_task.done():
                    active_chime_task.cancel()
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
        elif call_id and not call_registered:
            try:
                call_restriction_service.register_call_disconnect(
                    provider_call_id=call_id,
                    termination_reason="pre_start_disconnect"
                )
            except Exception as e:
                logger.debug(f"[VoiceLinkWS] Pre-start disconnect cleanup error: {e}")

        cleanup_sid = session_context_id or call_id
        if cleanup_sid:
            context_engine.clear_booking_draft(cleanup_sid)
            try:
                conversation_manager.remove_session(cleanup_sid)
            except SessionStoreUnavailableError:
                logger.warning(
                    f"[VoiceLinkWS] Cleanup delete skipped for session={cleanup_sid}: session store unavailable."
                )
            except Exception as rem_err:
                logger.debug(f"[VoiceLinkWS] Session removal error for {cleanup_sid}: {rem_err}")
            if caller_phone:
                context_engine.save_caller_memory(caller_phone, cleanup_sid)
            context_engine.clear_context(cleanup_sid)
        clear_correlation_id()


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
# 6. SUPERVISOR CONTINUOUS LEARNING & HUMAN-IN-THE-LOOP (HITL) API (RBAC + AUDIT)
# ==============================================================================

_QI_READ_ROLES = ("SUPER_ADMIN", "OPERATIONS_MANAGER", "CALL_REVIEWER", "AUDITOR_READ_ONLY")
_QI_WRITE_ROLES = ("SUPER_ADMIN", "OPERATIONS_MANAGER", "CALL_REVIEWER")


def _sanitize_evaluation_record(item: Dict[str, Any]) -> Dict[str, Any]:
    row = dict(item)
    if row.get("caller_masked") is not None:
        row["caller_masked"] = mask_caller_identifier(str(row["caller_masked"]))
    if row.get("summary"):
        row["summary"] = mask_pii_text(str(row["summary"]))
    return row


def _sanitize_correction_record(item: Dict[str, Any]) -> Dict[str, Any]:
    row = dict(item)
    if row.get("user_utterance"):
        row["user_utterance"] = mask_pii_text(str(row["user_utterance"]))
    return row


@router.get("/evaluations")
async def get_call_evaluations(
    limit: int = Query(default=50, ge=1, le=500),
    current_user: Dict[str, Any] = Depends(require_roles(*_QI_READ_ROLES)),
):
    """
    Supervisor Audit: Retrieves recent autonomous post-call evaluations.
    Requires Admin JWT and `query_intelligence:read` permission.
    """
    evals = [_sanitize_evaluation_record(ev) for ev in call_storage.get_recent_evaluations(limit=limit)]
    return {
        "status": "success",
        "count": len(evals),
        "evaluations": evals,
    }


@router.get("/evaluations/{call_id}")
async def get_call_evaluation_detail(
    call_id: str,
    request: Request,
    current_user: Dict[str, Any] = Depends(require_roles(*_QI_READ_ROLES)),
):
    """
    Supervisor Audit: Retrieves detailed evaluation report and breakdowns for a specific call.
    Requires Admin JWT and `query_intelligence:read` permission.
    """
    ev = call_storage.get_call_evaluation(call_id)
    if not ev:
        raise HTTPException(status_code=404, detail=f"No evaluation report found for call {call_id}")
    sanitized_ev = _sanitize_evaluation_record(ev)
    record_admin_audit_log(
        action="CALL_EVALUATION_VIEWED",
        resource_type="query_intelligence",
        status_code=http_status.HTTP_200_OK,
        request=request,
        actor=current_user,
        resource_id=call_id,
        details={
            "endpoint_surface": "legacy_voicelink",
            "overall_rating": sanitized_ev.get("overall_rating"),
        },
    )
    return {
        "status": "success",
        "evaluation": sanitized_ev,
    }


@router.get("/corrections")
async def get_learned_corrections(
    status: Optional[str] = None,
    current_user: Dict[str, Any] = Depends(require_roles(*_QI_READ_ROLES)),
):
    """
    Supervisor Audit: Returns learned semantic corrections, optionally filtered by status
    ('pending_approval', 'approved', 'rejected').
    Requires Admin JWT and `query_intelligence:read` permission.
    """
    corrections = [
        _sanitize_correction_record(c)
        for c in call_storage.get_all_semantic_corrections(status=status)
    ]
    return {
        "status": "success",
        "filter_status": status or "all",
        "count": len(corrections),
        "corrections": corrections,
    }


@router.get("/corrections/pending")
async def get_pending_corrections(
    current_user: Dict[str, Any] = Depends(require_roles(*_QI_READ_ROLES)),
):
    """
    Human-in-the-Loop Gate:
    Returns all candidate corrections mined by AI waiting for supervisor review and 1-click approval.
    Requires Admin JWT and `query_intelligence:read` permission.
    """
    pending = [
        _sanitize_correction_record(c)
        for c in call_storage.get_all_semantic_corrections(status="pending_approval")
    ]
    return {
        "status": "success",
        "pending_count": len(pending),
        "pending_corrections": pending,
    }


@router.post("/corrections/{correction_id}/approve")
async def approve_candidate_correction(
    correction_id: str,
    request: Request,
    current_user: Dict[str, Any] = Depends(require_roles(*_QI_WRITE_ROLES)),
):
    """
    Human-in-the-Loop Gate:
    1-Click Supervisor Approval: Activates a candidate correction for live production use
    and immediately hot-reloads it into ContextEngine memory at 0ms latency.
    Requires Admin JWT and `query_intelligence:write` permission.
    """
    ok = call_storage.approve_semantic_correction(correction_id)
    if not ok:
        raise HTTPException(status_code=404, detail=f"Correction with id or utterance '{correction_id}' not found")

    # Hot-reload into live in-memory cache
    loaded = context_engine.reload_semantic_corrections()
    record_admin_audit_log(
        action="QI_APPROVE",
        resource_type="query_intelligence",
        status_code=http_status.HTTP_200_OK,
        request=request,
        actor=current_user,
        resource_id=correction_id,
        details={
            "action": "APPROVE",
            "status": "approved",
            "active_approved_count": loaded,
            "endpoint_surface": "legacy_voicelink",
        },
    )
    return {
        "status": "success",
        "message": f"Correction '{correction_id}' approved and hot-reloaded into live production memory.",
        "active_approved_count": loaded,
    }


@router.post("/corrections/{correction_id}/reject")
async def reject_candidate_correction(
    correction_id: str,
    request: Request,
    current_user: Dict[str, Any] = Depends(require_roles(*_QI_WRITE_ROLES)),
):
    """
    Human-in-the-Loop Gate:
    1-Click Supervisor Rejection: Discards an invalid/inappropriate AI-suggested correction.
    Requires Admin JWT and `query_intelligence:write` permission.
    """
    ok = call_storage.reject_semantic_correction(correction_id)
    if not ok:
        raise HTTPException(status_code=404, detail=f"Correction with id or utterance '{correction_id}' not found")

    record_admin_audit_log(
        action="QI_REJECT",
        resource_type="query_intelligence",
        status_code=http_status.HTTP_200_OK,
        request=request,
        actor=current_user,
        resource_id=correction_id,
        details={
            "action": "REJECT",
            "status": "rejected",
            "endpoint_surface": "legacy_voicelink",
        },
    )
    return {
        "status": "success",
        "message": f"Candidate correction '{correction_id}' successfully rejected and discarded.",
    }


@router.post("/corrections/reload")
async def reload_learned_corrections(
    request: Request,
    current_user: Dict[str, Any] = Depends(require_roles(*_QI_WRITE_ROLES)),
):
    """
    Forces ContextEngine to reload all supervisor-approved semantic corrections into memory.
    Requires Admin JWT and `query_intelligence:write` permission.
    """
    count = context_engine.reload_semantic_corrections()
    record_admin_audit_log(
        action="QI_CACHE_RELOADED",
        resource_type="query_intelligence",
        status_code=http_status.HTTP_200_OK,
        request=request,
        actor=current_user,
        details={
            "reloaded_corrections_count": count,
            "endpoint_surface": "legacy_voicelink",
        },
    )
    return {
        "status": "success",
        "message": f"Reloaded {count} approved corrections into memory",
        "loaded_count": count,
    }



