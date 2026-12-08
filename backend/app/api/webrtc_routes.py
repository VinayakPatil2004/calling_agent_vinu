from __future__ import annotations
"""
WebRTC Signaling & Lifecycle Router for CityLinc Voice Agent.
Implements WHEP gathered SDP exchange, RTCDataChannel for map/transcript,
instant barge-in queue purging, and multi-worker session integration.
"""
import asyncio
import base64
import json
import logging
import time
import uuid
from typing import Any, Callable, Dict, Optional
from weakref import WeakKeyDictionary
from fastapi import APIRouter, Request, HTTPException, status
from pydantic import BaseModel
try:
    from aiortc import RTCPeerConnection, RTCSessionDescription, RTCConfiguration, RTCIceServer, MediaStreamTrack
    from aiortc.contrib.media import MediaRelay
    HAS_AIORTC = True
except ImportError:
    HAS_AIORTC = False
    class RTCPeerConnection:
        def __init__(self, *args, **kwargs):
            pass
    class RTCSessionDescription:
        def __init__(self, *args, **kwargs):
            pass
    class RTCConfiguration:
        def __init__(self, *args, **kwargs):
            pass
    class RTCIceServer:
        def __init__(self, *args, **kwargs):
            pass
    class MediaStreamTrack:
        kind = "audio"
    class MediaRelay:
        def __init__(self, *args, **kwargs):
            pass

from backend.app.core.config import settings
from backend.app.integrations.sarvam.stt import stt_client
from backend.app.integrations.sarvam.tts import tts_client
from backend.app.integrations.llm.client import llm_client
from backend.app.services.webrtc_media import CityLincAudioTrack, InboundAudioReceiver
from backend.app.services.conversation_context import SessionLockAcquisitionError, context_engine
from backend.app.services.number_formatter import format_text_for_speech
from backend.app.services.transit_tools import clean_text_for_voice
from backend.app.services.session_store import (
    SessionConflictError,
    SessionStoreUnavailableError,
    UnifiedSession,
    session_store,
)
from backend.app.services.call_restriction_service import WEB_DAILY_LIMIT_EXCEEDED_MESSAGE_MR
from backend.app.services.voice_complaints import apply_voice_complaint_result, maybe_create_voice_complaint
from backend.app.services.voice_bookings import apply_voice_booking_result, maybe_commit_voice_booking
from backend.app.services.live_debug_recorder import live_inspector
from backend.app.database.call_storage import call_storage

logger = logging.getLogger("citylinc.webrtc.router")

router = APIRouter(prefix="/api/webrtc", tags=["WebRTC"])

# Active WebRTC PeerConnections registry: session_id -> metadata
_active_peer_connections: Dict[str, Dict[str, Any]] = {}

# Per-event-loop registry of per-session asyncio locks to serialize session mutations safely
_session_locks: WeakKeyDictionary[asyncio.AbstractEventLoop, Dict[str, asyncio.Lock]] = WeakKeyDictionary()

# Per-event-loop registry of in-flight cleanup tasks so rapid reconnects await prior teardown
_inflight_cleanups: WeakKeyDictionary[asyncio.AbstractEventLoop, Dict[str, asyncio.Task]] = WeakKeyDictionary()

# Simple in-memory IP daily session counter to enforce Phase 4 rate limits
_daily_ip_sessions: Dict[str, list] = {}

_SESSION_STORE_UNAVAILABLE_DC_PAYLOAD = {
    "type": "error",
    "code": "SESSION_STORE_UNAVAILABLE",
    "message": "Session temporarily unavailable",
}

_SESSION_CONFLICT_DC_PAYLOAD = {
    "type": "error",
    "code": "SESSION_CONFLICT",
    "message": "Session state conflict; please retry.",
}

_SESSION_LOCK_UNAVAILABLE_DC_PAYLOAD = {
    "type": "error",
    "code": "SESSION_LOCK_UNAVAILABLE",
    "message": "Session busy or temporarily unavailable; please retry.",
}


def _get_session_lock(session_id: str) -> asyncio.Lock:
    """Returns the asyncio.Lock for session_id bound to the currently running event loop."""
    loop = asyncio.get_running_loop()
    loop_locks = _session_locks.setdefault(loop, {})
    lock = loop_locks.get(session_id)
    if lock is None:
        lock = asyncio.Lock()
        loop_locks[session_id] = lock
    return lock


def _get_inflight_cleanup(session_id: str) -> Optional[asyncio.Task]:
    """Returns any non-finished cleanup task for session_id on the running event loop."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return None
    task = _inflight_cleanups.get(loop, {}).get(session_id)
    if task is not None and not task.done():
        return task
    return None


def _track_task(meta: Optional[Dict[str, Any]], task: asyncio.Task) -> asyncio.Task:
    """Tracks a background asyncio task on connection_meta and logs unhandled exceptions."""
    if meta is not None:
        tasks = meta.setdefault("tasks", set())
        tasks.add(task)

        def _on_done(done_task: asyncio.Task):
            tasks.discard(done_task)
            if not done_task.cancelled():
                try:
                    exc = done_task.exception()
                except Exception:
                    exc = None
                if exc is not None:
                    logger.error(f"Unhandled WebRTC background task error: {exc}")

        task.add_done_callback(_on_done)
    return task


def _schedule_meta_coro(meta: Dict[str, Any], coro) -> Optional[asyncio.Task]:
    """Safely schedules a coroutine onto the session's event loop from sync or worker callbacks."""
    if meta.get("closed"):
        coro.close()
        return None

    try:
        running_loop = asyncio.get_running_loop()
    except RuntimeError:
        running_loop = None

    target_loop = meta.get("loop")
    if target_loop is not None and target_loop.is_running():
        if running_loop is target_loop:
            task = running_loop.create_task(coro)
            return _track_task(meta, task)

        def _spawn():
            if meta.get("closed"):
                coro.close()
                return
            task = target_loop.create_task(coro)
            _track_task(meta, task)

        target_loop.call_soon_threadsafe(_spawn)
        return None

    if running_loop is not None:
        meta["loop"] = running_loop
        task = running_loop.create_task(coro)
        return _track_task(meta, task)

    coro.close()
    return None


def _send_dc_message_safe(meta: Dict[str, Any], data: Dict[str, Any]) -> None:
    """Best-effort DataChannel JSON send that never propagates transport failures."""
    dc = meta.get("data_channel")
    if dc and getattr(dc, "readyState", None) == "open":
        try:
            dc.send(json.dumps(data))
        except Exception as exc:
            logger.debug(f"DataChannel send failed: {exc}")


def _emit_session_store_unavailable(meta: Dict[str, Any], recover_status: Optional[str] = "listening") -> None:
    """Emits structured session-store error without leaking internals and clears pending UI status."""
    _send_dc_message_safe(meta, dict(_SESSION_STORE_UNAVAILABLE_DC_PAYLOAD))
    if recover_status:
        _send_dc_message_safe(meta, {"type": "status", "status": recover_status})


def _emit_session_conflict(meta: Dict[str, Any], recover_status: Optional[str] = "listening") -> None:
    """Emits structured CAS conflict error and clears pending UI status."""
    _send_dc_message_safe(meta, dict(_SESSION_CONFLICT_DC_PAYLOAD))
    if recover_status:
        _send_dc_message_safe(meta, {"type": "status", "status": recover_status})


def _emit_session_lock_unavailable(meta: Dict[str, Any], recover_status: Optional[str] = "listening") -> None:
    """Emits structured lock-unavailability error and restores listening UI status."""
    _send_dc_message_safe(meta, dict(_SESSION_LOCK_UNAVAILABLE_DC_PAYLOAD))
    if recover_status:
        _send_dc_message_safe(meta, {"type": "status", "status": recover_status})


def _load_latest_session(session_id: str, meta: Dict[str, Any]) -> UnifiedSession:
    """Reloads latest persisted session from session_store (raising on store failure)."""
    stored = session_store.get(session_id)
    if stored is not None:
        meta["session"] = stored
        return stored
    return meta["session"]


class WebRTCOfferRequest(BaseModel):
    sdp: str
    type: str = "offer"
    session_id: Optional[str] = None
    language: Optional[str] = "mr-IN"


class WebRTCAnswerResponse(BaseModel):
    sdp: str
    type: str = "answer"
    session_id: str
    status: str = "connected"


def _check_ip_rate_limit(client_ip: str) -> bool:
    """Checks if client IP has exceeded daily web session limit (default: 5 sessions/day)."""
    if client_ip in ("127.0.0.1", "localhost", "::1", "testclient"):
        return True

    now = time.time()
    day_ago = now - 86400

    timestamps = _daily_ip_sessions.setdefault(client_ip, [])
    # Filter timestamps from the last 24 hours
    _daily_ip_sessions[client_ip] = [t for t in timestamps if t > day_ago]

    max_sessions = getattr(settings, "RATE_LIMIT_WEB_SESSIONS_PER_DAY", 5)
    if len(_daily_ip_sessions[client_ip]) >= max_sessions:
        return False

    _daily_ip_sessions[client_ip].append(now)
    return True


@router.post("/offer", response_model=WebRTCAnswerResponse)
async def handle_webrtc_offer(offer_req: WebRTCOfferRequest, request: Request):
    """
    Accepts client SDP offer, negotiates audio tracks & DataChannel,
    attaches VAD and transit intelligence, and returns gathered SDP answer.
    """
    # 0. Graceful 503 guard if optional WebRTC dependencies are absent
    if not HAS_AIORTC:
        logger.warning("WebRTC offer rejected: aiortc / PyAV dependencies are not installed on this environment.")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="WebRTC telephony service is currently unavailable on this node (aiortc/PyAV dependency not installed)."
        )

    client_ip = request.client.host if request.client else "127.0.0.1"

    # 1. Enforce Web Rate Limiting
    if not _check_ip_rate_limit(client_ip):
        logger.warning(f"WebRTC offer rejected: IP {client_ip} exceeded daily session limit.")
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=WEB_DAILY_LIMIT_EXCEEDED_MESSAGE_MR
        )

    session_id = offer_req.session_id or str(uuid.uuid4())
    raw_req_lang = offer_req.language or "auto"
    req_language = raw_req_lang if raw_req_lang in ("mr-IN", "hi-IN", "en-IN", "auto") else "auto"

    # Wait for any in-flight teardown or clean up prior active PeerConnection before rebinding
    while True:
        inflight = _get_inflight_cleanup(session_id)
        if inflight is not None and inflight is not asyncio.current_task():
            await asyncio.wait({inflight})
            continue
        if session_id in _active_peer_connections:
            await _cleanup_webrtc_session(session_id)
            continue
        break

    conn_id = uuid.uuid4().hex
    session_generation = ""

    # 2. Initialize or fetch UnifiedSession under per-session lock with atomic CAS ownership
    try:
        async with _get_session_lock(session_id):
            session = None
            for attempt in range(4):
                existing_sess = session_store.get(session_id)
                if existing_sess is None:
                    default_lang = req_language if req_language in settings.SUPPORTED_LANGUAGES else "mr-IN"
                    candidate = UnifiedSession(
                        session_id=session_id,
                        default_language=default_lang,
                        client_ip=client_ip,
                    )
                    exp_ver = 0
                    exp_gen = candidate.generation_id
                else:
                    candidate = UnifiedSession.from_dict(existing_sess.to_dict())
                    candidate.last_active = time.time()
                    exp_ver = int(getattr(existing_sess, "state_version", 0) or 0)
                    exp_gen = str(getattr(existing_sess, "generation_id", "") or "")

                candidate.requested_language = req_language
                candidate.extra_state["active_connection_id"] = conn_id
                try:
                    session_store.save_cas(
                        candidate,
                        expected_version=exp_ver,
                        expected_generation=exp_gen,
                    )
                    session = candidate
                    session_generation = candidate.generation_id
                    break
                except SessionConflictError:
                    if attempt >= 3:
                        raise
    except SessionConflictError:
        logger.warning(f"WebRTC offer rejected for session {session_id}: session concurrency conflict.")
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Session state conflict; please retry.",
        )
    except SessionStoreUnavailableError:
        logger.error(f"WebRTC offer rejected for session {session_id}: session store unavailable.")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Session temporarily unavailable."
        )

    # 3. Configure PeerConnection with public STUN
    config = RTCConfiguration(
        iceServers=[
            RTCIceServer(urls=["stun:stun.l.google.com:19302"])
        ]
    )
    pc = RTCPeerConnection(configuration=config)

    # 4. Outbound Audio Track for Voice Agent
    outbound_audio_track = CityLincAudioTrack(sample_rate=48000)
    pc.addTrack(outbound_audio_track)

    connection_meta: Dict[str, Any] = {
        "pc": pc,
        "outbound_track": outbound_audio_track,
        "inbound_receiver": None,
        "data_channel": None,
        "session": session,
        "connection_id": conn_id,
        "session_generation": session_generation,
        "start_time": time.time(),
        "turn_count": 0,
        "client_ip": client_ip,
        "loop": asyncio.get_running_loop(),
        "tasks": set(),
        "epoch": 0,
        "closed": False,
        "cleanup_started": False,
    }
    _active_peer_connections[session_id] = connection_meta

    # 5. DataChannel for Map, Transcript and Status
    def _send_dc_message(data: dict):
        _send_dc_message_safe(connection_meta, data)

    async def _mutate_webrtc_cas(
        mutator: Callable[[UnifiedSession], tuple[Any, bool]],
        expected_epoch: Optional[int] = None,
        max_attempts: int = 4,
    ) -> tuple[Optional[UnifiedSession], Any, bool]:
        """Executes a guarded WebRTC session mutation via bounded CAS retry."""
        async with _get_session_lock(session_id):
            for attempt in range(max_attempts):
                if connection_meta.get("closed"):
                    return None, None, False
                if expected_epoch is not None and connection_meta.get("epoch", 0) != expected_epoch:
                    return None, None, False

                latest = session_store.get(session_id)
                if latest is None:
                    logger.info(f"WebRTC skipping mutation for {session_id}: session missing or deleted.")
                    return None, None, False

                if session_generation and str(getattr(latest, "generation_id", "") or "") != session_generation:
                    logger.info(f"WebRTC skipping stale-generation mutation for {session_id}.")
                    return None, None, False

                owner_id = (latest.extra_state or {}).get("active_connection_id")
                if owner_id and owner_id != conn_id:
                    logger.info(
                        f"WebRTC skipping superseded mutation for {session_id} (owned by newer connection)."
                    )
                    return None, None, False

                working = UnifiedSession.from_dict(latest.to_dict())
                working.last_active = time.time()
                res, should_save = mutator(working)
                if not should_save:
                    connection_meta["session"] = latest
                    return latest, res, False

                exp_ver = int(getattr(latest, "state_version", 0) or 0)
                exp_gen = str(getattr(latest, "generation_id", "") or "")
                try:
                    session_store.save_cas(
                        working,
                        expected_version=exp_ver,
                        expected_generation=exp_gen,
                    )
                    connection_meta["session"] = working
                    return working, res, True
                except SessionConflictError:
                    if attempt >= max_attempts - 1:
                        raise
        return None, None, False

    async def _handle_interrupt(expected_epoch: int):
        try:
            _, _, committed = await _mutate_webrtc_cas(
                lambda s: (s.interrupt(), True),
                expected_epoch=expected_epoch,
            )
            if not committed:
                return
            _send_dc_message({"type": "interrupted", "status": "listening"})
        except SessionStoreUnavailableError:
            logger.error(f"WebRTC interrupt persistence failed for session {session_id}: session store unavailable.")
            _emit_session_store_unavailable(connection_meta, recover_status="listening")
        except SessionConflictError:
            logger.warning(f"WebRTC interrupt persistence conflict for session {session_id}.")
            _emit_session_conflict(connection_meta, recover_status="listening")
        except Exception as ex:
            logger.error(f"WebRTC interrupt handler error for session {session_id}: {ex}")

    async def _handle_reset():
        current_task = asyncio.current_task()
        tasks_to_await = []
        try:
            async with _get_session_lock(session_id):
                if connection_meta.get("closed"):
                    return
                connection_meta["epoch"] = connection_meta.get("epoch", 0) + 1
                for task in list(connection_meta.get("tasks", ())):
                    if task is not current_task and not task.done():
                        task.cancel()
                        tasks_to_await.append(task)

                outbound_audio_track.flush(force=True)
                committed = False
                for attempt in range(4):
                    latest = session_store.get(session_id)
                    if latest is None:
                        return
                    if session_generation and str(getattr(latest, "generation_id", "") or "") != session_generation:
                        return
                    owner_id = (latest.extra_state or {}).get("active_connection_id")
                    if owner_id and owner_id != conn_id:
                        return

                    working = UnifiedSession.from_dict(latest.to_dict())
                    working.reset()
                    exp_ver = int(getattr(latest, "state_version", 0) or 0)
                    exp_gen = str(getattr(latest, "generation_id", "") or "")
                    try:
                        session_store.save_cas(
                            working,
                            expected_version=exp_ver,
                            expected_generation=exp_gen,
                        )
                        connection_meta["session"] = working
                        committed = True
                        break
                    except SessionConflictError:
                        if attempt >= 3:
                            raise

                if not committed:
                    return
                context_engine.clear_context(session_id)
            _send_dc_message({"type": "status", "status": "idle", "message": "Conversation reset."})
        except SessionStoreUnavailableError:
            logger.error(f"WebRTC reset persistence failed for session {session_id}: session store unavailable.")
            _emit_session_store_unavailable(connection_meta, recover_status="listening")
        except SessionConflictError:
            logger.warning(f"WebRTC reset persistence conflict for session {session_id}.")
            _emit_session_conflict(connection_meta, recover_status="listening")
        except Exception as ex:
            logger.error(f"WebRTC reset handler error for session {session_id}: {ex}")
        finally:
            if tasks_to_await:
                await asyncio.gather(*tasks_to_await, return_exceptions=True)

    @pc.on("datachannel")
    def on_datachannel(channel):
        logger.info(f"WebRTC DataChannel received: {channel.label} for session {session_id}")
        connection_meta["data_channel"] = channel

        @channel.on("open")
        def on_open():
            _send_dc_message({
                "type": "status",
                "status": "listening",
                "message": "WebRTC voice channel ready"
            })

        @channel.on("message")
        def on_message(message):
            try:
                data = json.loads(message) if isinstance(message, str) else {}
                mtype = data.get("type")
                if mtype in ("interrupt", "user_speaking"):
                    outbound_audio_track.flush(force=True)
                    captured_epoch = connection_meta.get("epoch", 0)
                    _schedule_meta_coro(connection_meta, _handle_interrupt(captured_epoch))
                elif mtype == "reset":
                    _schedule_meta_coro(connection_meta, _handle_reset())
                elif mtype == "ping":
                    _send_dc_message({"type": "pong"})
                elif mtype == "text":
                    query_text = (data.get("text") or "").strip()
                    if query_text:
                        _schedule_meta_coro(connection_meta, _process_query_and_reply(query_text))
            except Exception as ex:
                logger.debug(f"DataChannel message parse error: {ex}")

    # Helper function for unified processing of voice transcripts and text queries
    async def _process_query_and_reply(
        query_text: str,
        user_audio_bytes: Optional[bytes] = None,
        stt_latency_ms: float = 0.0,
        expected_epoch: Optional[int] = None,
    ):
        normalized_query = (query_text or "").strip()
        if not normalized_query:
            _send_dc_message({"type": "status", "status": "listening"})
            return

        turn_epoch = connection_meta.get("epoch", 0) if expected_epoch is None else expected_epoch
        if connection_meta.get("closed") or connection_meta.get("epoch", 0) != turn_epoch:
            return

        # Step A: Ambient-noise / ignore-playback filtering BEFORE mutating or persisting session
        _send_dc_message({
            "type": "status",
            "status": "thinking",
            "stage": "nlu"
        })
        nlu_start = time.perf_counter()
        active_lang = connection_meta["session"].current_language
        try:
            ctx_response = context_engine.process_turn(session_id, normalized_query, language=active_lang)
        except SessionLockAcquisitionError:
            logger.error(f"WebRTC turn aborted for session {session_id}: session lock unavailable.")
            _emit_session_lock_unavailable(connection_meta, recover_status="listening")
            return
        if ctx_response.get("intent") == "ambient_noise" or ctx_response.get("ignore_playback"):
            logger.info(f"WebRTC: Silently ignoring ambient chatter: '{normalized_query}'")
            _send_dc_message({
                "type": "status",
                "status": "listening"
            })
            return

        if connection_meta.get("closed") or connection_meta.get("epoch", 0) != turn_epoch:
            return

        # Step B: Persist accepted user turn under per-session lock with CAS before proceeding to response/LLM
        try:
            committed_session, curr_turn, committed = await _mutate_webrtc_cas(
                lambda s: (s.add_user_message(normalized_query), True),
                expected_epoch=turn_epoch,
            )
            if not committed or committed_session is None:
                return
            connection_meta["turn_count"] = connection_meta.get("turn_count", 0) + 1
            active_lang = committed_session.current_language
            history_snapshot = [dict(msg) for msg in committed_session.history]
        except SessionStoreUnavailableError:
            logger.error(f"WebRTC user turn persistence failed for session {session_id}: session store unavailable.")
            _emit_session_store_unavailable(connection_meta, recover_status="listening")
            return
        except SessionConflictError:
            logger.warning(f"WebRTC user turn persistence conflict for session {session_id}.")
            _emit_session_conflict(connection_meta, recover_status="listening")
            return

        _send_dc_message({
            "type": "transcript",
            "role": "user",
            "text": normalized_query,
            "language": active_lang
        })

        response_text = ctx_response.get("chat_text") or ctx_response.get("speech_text") or ctx_response.get("text", "")
        spoken_text = ctx_response.get("speech_text") or format_text_for_speech(response_text, lang=active_lang)
        map_action = ctx_response.get("map_action")
        handled_deterministically = ctx_response.get("handled_deterministically", True)

        # Step C: Tier 2 Hybrid LLM with Transit Tools if required (lock released across network I/O)
        llm_reply_ok = False
        if not handled_deterministically:
            _send_dc_message({
                "type": "status",
                "status": "thinking",
                "stage": "llm"
            })
            try:
                llm_out = await llm_client.generate_response(
                    messages=history_snapshot,
                    language_code=active_lang
                )
                if llm_out and llm_out.strip():
                    response_text = clean_text_for_voice(llm_out)
                    spoken_text = format_text_for_speech(response_text, lang=active_lang)
                    llm_reply_ok = True
            except Exception as e:
                logger.error(f"WebRTC LLM tool calling failed: {e}")

        if connection_meta.get("closed") or connection_meta.get("epoch", 0) != turn_epoch:
            return

        if not response_text:
            response_text = "मला समजले नाही. कृपया पुन्हा सांगा."
            spoken_text = response_text

        cmp_res = maybe_create_voice_complaint(
            call_id=session_id,
            intent=ctx_response.get("intent"),
            user_text=normalized_query,
            language=active_lang,
            channel="webrtc_voice",
            ctx_session=context_engine.get_context(session_id),
        )
        response_text, spoken_text = apply_voice_complaint_result(
            response_text, spoken_text, cmp_res, active_lang, format_text_for_speech
        )
        booking_res = maybe_commit_voice_booking(
            call_id=session_id,
            ctx_session=context_engine.get_context(session_id),
            caller_phone=None,
            language=active_lang,
            channel="webrtc_voice",
        )
        response_text, spoken_text = apply_voice_booking_result(
            response_text, spoken_text, booking_res, active_lang, format_text_for_speech
        )

        if not handled_deterministically and llm_reply_ok and response_text and str(response_text).strip():
            try:
                context_engine.record_assistant_response(
                    session_id=session_id,
                    response_text=response_text,
                    expected_turn_id=ctx_response.get("turn_id"),
                    intent=ctx_response.get("intent"),
                    response_source="llm_client",
                )
            except SessionLockAcquisitionError as lock_err:
                logger.warning(f"WebRTC skipped final LLM context persistence for {session_id}: {lock_err}")

        nlu_latency_ms = (time.perf_counter() - nlu_start) * 1000

        # Step D: Re-validate turn & connection ownership, and persist assistant message with CAS
        def _apply_assistant_turn(s: UnifiedSession):
            ok = s.add_assistant_message(response_text, curr_turn)
            return ok, ok

        try:
            committed_session, appended, committed = await _mutate_webrtc_cas(
                _apply_assistant_turn,
                expected_epoch=turn_epoch,
            )
            if not committed or not appended or committed_session is None:
                logger.info(
                    f"WebRTC skipped stale/interrupted/superseded assistant turn {curr_turn} for session {session_id}."
                )
                return
            active_lang = committed_session.current_language
        except SessionStoreUnavailableError:
            logger.error(f"WebRTC assistant turn persistence failed for session {session_id}: session store unavailable.")
            _emit_session_store_unavailable(connection_meta, recover_status="listening")
            return
        except SessionConflictError:
            logger.warning(f"WebRTC assistant turn persistence conflict for session {session_id}.")
            _emit_session_conflict(connection_meta, recover_status="listening")
            return

        _send_dc_message({
            "type": "transcript",
            "role": "assistant",
            "text": response_text,
            "language": active_lang
        })

        if map_action:
            _send_dc_message({
                "type": "map_action",
                "action": map_action.get("action"),
                "data": map_action.get("data")
            })

        # Step E: Synthesize & Stream Speech
        _send_dc_message({
            "type": "status",
            "status": "speaking"
        })

        tts_start = time.perf_counter()
        audio_bytes = None
        try:
            tts_res = await tts_client.synthesize(
                text=spoken_text,
                language_code=active_lang,
                include_raw_bytes=True
            )
            audio_bytes = tts_res.get("audio_bytes")
            audio_base64 = tts_res.get("audio_base64")
            if not audio_bytes and audio_base64:
                try:
                    audio_bytes = base64.b64decode(audio_base64)
                except Exception:
                    pass
            elif not audio_base64 and audio_bytes:
                try:
                    audio_base64 = base64.b64encode(audio_bytes).decode("ascii")
                except Exception:
                    pass

            is_tts_cached = tts_res.get("cached", False)
            if is_tts_cached:
                logger.info(f"⚡ [WebRTC] Dynamic TTS cache hit for turn {curr_turn} (0ms, 0 credits used).")
                _send_dc_message({
                    "type": "tts_cache_hit",
                    "saved_characters": len(response_text)
                })

            # Send full-fidelity audio over DataChannel for instant, foolproof browser playback
            if audio_base64:
                _send_dc_message({
                    "type": "audio",
                    "audio": audio_base64,
                    "format": tts_res.get("format", "audio/mp3"),
                    "turn_id": curr_turn
                })

            if audio_bytes:
                await outbound_audio_track.enqueue_audio_bytes(
                    audio_bytes=audio_bytes,
                    utterance_id=str(curr_turn)
                )
        except Exception as tts_err:
            logger.error(f"WebRTC TTS generation error: {tts_err}")

        tts_latency_ms = (time.perf_counter() - tts_start) * 1000
        total_latency_ms = stt_latency_ms + nlu_latency_ms + tts_latency_ms

        # Live telemetry & audio debug capture
        live_inspector.save_turn(
            session_id=session_id,
            turn_id=curr_turn,
            channel="webrtc",
            user_audio_bytes=user_audio_bytes,
            user_transcript=normalized_query,
            assistant_response_text=response_text,
            assistant_audio_bytes=audio_bytes,
            stt_latency_ms=stt_latency_ms,
            nlu_latency_ms=nlu_latency_ms,
            tts_latency_ms=tts_latency_ms,
            total_latency_ms=total_latency_ms,
            handled_deterministically=handled_deterministically
        )

        queued_duration = outbound_audio_track.queued_duration_seconds
        if queued_duration > 0:
            async def _switch_to_listening_after_playback(duration: float, turn: int, expected: int):
                await asyncio.sleep(duration)
                if connection_meta.get("closed") or connection_meta.get("epoch", 0) != expected:
                    return
                if outbound_audio_track.active_utterance_id == str(turn) or outbound_audio_track.is_queue_empty():
                    _send_dc_message({
                        "type": "status",
                        "status": "listening"
                    })
            _schedule_meta_coro(
                connection_meta,
                _switch_to_listening_after_playback(queued_duration, curr_turn, turn_epoch)
            )
        else:
            _send_dc_message({
                "type": "status",
                "status": "listening"
            })

    connection_meta["process_query"] = _process_query_and_reply

    # 6. Inbound Media Track Consumption & AI Intelligence Pipeline
    @pc.on("track")
    def on_track(track: MediaStreamTrack):
        logger.info(f"WebRTC inbound track received: {track.kind} for session {session_id}")
        if track.kind == "audio":
            async def on_speech_started():
                """Instant Barge-In: Flushes outbound queue and drops pending TTS."""
                if outbound_audio_track.is_playing:
                    if outbound_audio_track.in_grace_period(1.2):
                        logger.info("Ignoring VAD barge-in during assistant playback grace period (1.2s).")
                        return

                discarded = outbound_audio_track.flush(force=True)
                if discarded > 0:
                    captured_epoch = connection_meta.get("epoch", 0)
                    await _handle_interrupt(captured_epoch)

            async def on_utterance_complete(wav_bytes: bytes):
                """Processes complete speech utterance through CityLinc 3-Tier AI."""
                if not wav_bytes or len(wav_bytes) < 640:
                    return
                if connection_meta.get("closed"):
                    return

                turn_epoch = connection_meta.get("epoch", 0)

                _send_dc_message({
                    "type": "status",
                    "status": "thinking",
                    "stage": "stt"
                })

                # Sarvam STT Transcription:
                # If requested_language is "auto", pass "unknown" so Saaras v4's multilingual decoder
                # recognizes Marathi, Hindi, and English natively without forced phonetic distortion.
                active_session = connection_meta["session"]
                req_lang = getattr(active_session, "requested_language", "auto")
                stt_lang = "unknown" if req_lang in ("auto", "unknown") else active_session.current_language

                stt_start = time.perf_counter()
                try:
                    stt_res = await stt_client.transcribe(
                        audio_bytes=wav_bytes,
                        language_code=stt_lang,
                        mime_type="audio/wav"
                    )
                    transcript = (stt_res.get("transcript") or "").strip()
                    detected_lang = stt_res.get("language_code")
                except Exception as ex:
                    logger.error(f"WebRTC STT Error: {ex}")
                    transcript = ""
                    detected_lang = None

                stt_latency_ms = (time.perf_counter() - stt_start) * 1000

                if connection_meta.get("closed") or connection_meta.get("epoch", 0) != turn_epoch:
                    return

                if detected_lang and detected_lang in settings.SUPPORTED_LANGUAGES:
                    def _apply_lang_switch(s: UnifiedSession):
                        if detected_lang == s.current_language:
                            return None, False
                        prev = s.current_language
                        s.current_language = detected_lang
                        return prev, True

                    try:
                        lang_session, prev_lang, lang_switched = await _mutate_webrtc_cas(
                            _apply_lang_switch,
                            expected_epoch=turn_epoch,
                        )
                        if lang_session is None:
                            return
                        if lang_switched:
                            logger.info(f"WebRTC language switched: {prev_lang} -> {detected_lang}")
                            _send_dc_message({
                                "type": "language_switched",
                                "language": detected_lang,
                                "previous_language": prev_lang,
                                "reason": "speech_detection"
                            })
                    except SessionStoreUnavailableError:
                        logger.error(
                            f"WebRTC language switch persistence failed for session {session_id}: "
                            "session store unavailable."
                        )
                        _emit_session_store_unavailable(connection_meta, recover_status="listening")
                        return
                    except SessionConflictError:
                        logger.warning(f"WebRTC language switch conflict for session {session_id}.")
                        _emit_session_conflict(connection_meta, recover_status="listening")
                        return

                if not transcript:
                    _send_dc_message({"type": "status", "status": "listening"})
                    return

                await _process_query_and_reply(
                    query_text=transcript,
                    user_audio_bytes=wav_bytes,
                    stt_latency_ms=stt_latency_ms,
                    expected_epoch=turn_epoch,
                )

            receiver = InboundAudioReceiver(
                track=track,
                on_speech_started=on_speech_started,
                on_utterance_complete=on_utterance_complete,
                speech_energy_threshold=240.0,
                silence_duration_ms=750,
                min_speech_duration_ms=80,
                preroll_duration_ms=350
            )
            connection_meta["inbound_receiver"] = receiver
            receiver.start()

    # 7. Connection State & Cleanup Handler
    @pc.on("connectionstatechange")
    async def on_connectionstatechange():
        logger.info(f"WebRTC connection state for {session_id}: {pc.connectionState}")
        if pc.connectionState in ("failed", "closed"):
            await _cleanup_webrtc_session(session_id, expected_meta=connection_meta)

    try:
        # 8. Set Remote Description (Client SDP Offer)
        offer = RTCSessionDescription(sdp=offer_req.sdp, type=offer_req.type)
        await pc.setRemoteDescription(offer)

        # 9. Create Answer & Gather Candidates (WHEP Gathered SDP)
        answer = await pc.createAnswer()
        await pc.setLocalDescription(answer)

        # Wait for ICE gathering with safety timeout (up to 1.5 seconds)
        gathering_start = time.time()
        while pc.iceGatheringState != "complete" and (time.time() - gathering_start) < 1.5:
            await asyncio.sleep(0.05)

        return WebRTCAnswerResponse(
            sdp=pc.localDescription.sdp,
            type=pc.localDescription.type,
            session_id=session_id,
            status="connected"
        )
    except Exception:
        await _cleanup_webrtc_session(session_id, expected_meta=connection_meta)
        raise


async def _cleanup_webrtc_session(session_id: str, expected_meta: Optional[Dict[str, Any]] = None):
    """Safely closes PeerConnection, cleans media tracks, cancels tasks, and logs call metrics."""
    existing = _active_peer_connections.get(session_id)
    if existing is None:
        if expected_meta is None:
            inflight = _get_inflight_cleanup(session_id)
            if inflight is not None and inflight is not asyncio.current_task():
                await asyncio.wait({inflight})
        return
    if expected_meta is not None and existing is not expected_meta:
        return

    meta = _active_peer_connections.pop(session_id, None)
    if not meta or meta.get("cleanup_started"):
        return

    meta["cleanup_started"] = True
    meta["closed"] = True
    meta["epoch"] = meta.get("epoch", 0) + 1

    current_task = asyncio.current_task()
    cleanup_loop = None
    try:
        cleanup_loop = asyncio.get_running_loop()
    except RuntimeError:
        cleanup_loop = None

    if cleanup_loop is not None and current_task is not None:
        _inflight_cleanups.setdefault(cleanup_loop, {})[session_id] = current_task

    try:
        logger.info(f"Cleaning up WebRTC session {session_id}")

        tracked_tasks = [
            task for task in list(meta.get("tasks") or ())
            if task is not current_task and not task.done()
        ]
        for task in tracked_tasks:
            task.cancel()
        if tracked_tasks:
            try:
                await asyncio.gather(*tracked_tasks, return_exceptions=True)
            except Exception as exc:
                logger.debug(f"Error awaiting cancelled WebRTC tasks for {session_id}: {exc}")

        try:
            if meta.get("inbound_receiver"):
                await meta["inbound_receiver"].stop()
        except Exception as e:
            logger.debug(f"Error during WebRTC inbound receiver stop: {e}")

        try:
            if meta.get("outbound_track"):
                meta["outbound_track"].close()
        except Exception as e:
            logger.debug(f"Error during WebRTC outbound track close: {e}")

        try:
            if meta.get("pc"):
                await meta["pc"].close()
        except Exception as e:
            logger.debug(f"Error during WebRTC peer connection close: {e}")

        session_obj = meta.get("session")
        if session_obj is not None:
            try:
                async with _get_session_lock(session_id):
                    latest = session_store.get(session_id)
                    expected_gen = meta.get("session_generation")
                    expected_conn = meta.get("connection_id")
                    if latest is not None:
                        gen_ok = (not expected_gen) or (str(getattr(latest, "generation_id", "") or "") == expected_gen)
                        conn_ok = (not expected_conn) or ((latest.extra_state or {}).get("active_connection_id") == expected_conn)
                        if gen_ok and conn_ok:
                            working = UnifiedSession.from_dict(latest.to_dict())
                            working.last_active = time.time()
                            session_store.save_cas(
                                working,
                                expected_version=int(getattr(latest, "state_version", 0) or 0),
                                expected_generation=str(getattr(latest, "generation_id", "") or ""),
                            )
                        else:
                            logger.info(
                                f"WebRTC cleanup skipped obsolete storage touch for {session_id}: superseded by newer connection/generation."
                            )
            except (SessionStoreUnavailableError, SessionConflictError):
                logger.warning(f"WebRTC cleanup persistence skipped for {session_id}: store unavailable or conflicted.")
            except Exception as ex:
                logger.debug(f"WebRTC cleanup storage touch failed for {session_id}: {ex}")

        # Record completed call metrics into SQLite
        try:
            duration_sec = int(time.time() - meta.get("start_time", time.time()))
            turns = meta.get("turn_count", 0)
            call_storage.record_call(
                call_id=f"webrtc-{session_id[:8]}",
                provider="webrtc",
                from_number="web_caller",
                to_number="citylinc_webrtc",
                status="completed",
                duration_seconds=duration_sec,
                transcription=f"WebRTC Voice Session ({turns} turns)"
            )
        except Exception as ex:
            logger.error(f"Error recording WebRTC call metrics: {ex}")
    finally:
        if cleanup_loop is not None and current_task is not None:
            loop_cleanups = _inflight_cleanups.get(cleanup_loop)
            if loop_cleanups and loop_cleanups.get(session_id) is current_task:
                loop_cleanups.pop(session_id, None)


@router.post("/close/{session_id}")
async def close_webrtc_session(session_id: str):
    """Explicitly closes and tears down an active WebRTC session."""
    if session_id in _active_peer_connections:
        await _cleanup_webrtc_session(session_id)
        return {"status": "closed", "session_id": session_id}
    return {"status": "not_found", "session_id": session_id}


@router.get("/status")
async def get_webrtc_status():
    """Returns real-time status of WebRTC gateway and active sessions."""
    return {
        "status": "ready" if HAS_AIORTC else "unavailable",
        "has_aiortc": HAS_AIORTC,
        "active_webrtc_sessions": len(_active_peer_connections),
        "protocol": "WHEP (Gathered SDP)",
        "hardware_aec": True,
        "codec": "Opus 48kHz"
    }
